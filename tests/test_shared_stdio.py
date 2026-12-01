from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import folderbridge_mcp.shared_stdio as relay_module
from folderbridge_mcp.shared_stdio import SharedStdioRelay


TOKEN_A = "test-a-" + "a" * 40
TOKEN_B = "test-b-" + "b" * 40


def _request(label="test", request_id=0):
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": "workspace", "arguments": {"label": label}}}


def _response(handler, value, *, status=200, content_type="application/json"):
    body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode() if value is not None else b""
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Content-Type", content_type)
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(body)


@contextmanager
def _host(action):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def do_POST(self):
            value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                action(self, value)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(1)


class _Recorder:
    def __init__(self):
        self.events = []

    def record(self, event, **fields):
        self.events.append((event, fields))


class SharedStdioTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.credentials = self.root / "shared-host" / "credentials.json"
        self.credentials.parent.mkdir()
        self.recorder = _Recorder()

    def _write_credentials(self, port, token=TOKEN_A, **overrides):
        endpoint = {"url": f"http://127.0.0.1:{port}/mcp", "bearer_token": token}
        endpoint.update(overrides)
        self.credentials.write_text(json.dumps({"schema": 1, "endpoints": {"openai": endpoint}}), encoding="utf-8")

    def _relay(self, **kwargs):
        return SharedStdioRelay(state_root=self.root, flight_recorder=self.recorder, **kwargs)

    def test_raw_mcp_envelope_and_structured_content_are_preserved(self):
        received = []
        expected_result = {"content": [{"type": "text", "text": "中文"}], "structuredContent": {"ok": True, "job_id": "unchanged", "values": [1, 2]}, "isError": False}

        def action(handler, value):
            received.append((value, handler.path, handler.headers["Authorization"]))
            _response(handler, {"jsonrpc": "2.0", "id": value["id"], "result": expected_result})

        request = _request(request_id="same-id")
        request["params"]["_meta"] = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
        with _host(action) as port:
            self._write_credentials(port)
            with patch.dict("os.environ", {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
                result = self._relay().dispatch(request)
        self.assertEqual(received, [(request, "/mcp", "Bearer " + TOKEN_A)])
        self.assertEqual(result, {"jsonrpc": "2.0", "id": "same-id", "result": expected_result})

    def test_each_request_rereads_rotated_endpoint_and_credentials(self):
        calls = []

        def action(handler, value):
            calls.append(handler.headers["Authorization"])
            _response(handler, {"jsonrpc": "2.0", "id": value["id"], "result": {}})

        with _host(action) as first_port, _host(action) as second_port:
            self._write_credentials(first_port)
            relay = self._relay()
            self.assertIn("result", relay.dispatch(_request()))
            self._write_credentials(second_port, TOKEN_B)
            self.assertIn("result", relay.dispatch(_request()))
        self.assertEqual(calls, ["Bearer " + TOKEN_A, "Bearer " + TOKEN_B])

    def test_same_rpc_id_on_parallel_requests_does_not_mix_replies(self):
        barrier = threading.Barrier(2)

        def action(handler, value):
            label = value["params"]["arguments"]["label"]
            barrier.wait(timeout=2)
            _response(handler, {"jsonrpc": "2.0", "id": value["id"], "result": {"label": label}})

        with _host(action) as port:
            self._write_credentials(port)
            relay = self._relay()
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(relay.dispatch, _request("first", 0))
                second = pool.submit(relay.dispatch, _request("second", 0))
                self.assertEqual(first.result(timeout=3)["result"], {"label": "first"})
                self.assertEqual(second.result(timeout=3)["result"], {"label": "second"})

    def test_relay_rejects_excess_inflight_without_a_second_network_wait(self):
        active = []
        active_lock = threading.Lock()
        first_three_started = threading.Event()
        release = threading.Event()
        busy_written = threading.Event()

        def action(handler, value):
            with active_lock:
                active.append(value["id"])
                if len(active) == 3:
                    first_three_started.set()
            if not release.wait(4):
                return
            _response(handler, {"jsonrpc": "2.0", "id": value["id"], "result": {}})

        class Source:
            number = 0

            def readline(self, limit):
                if self.number == 3 and not first_three_started.wait(2):
                    raise TimeoutError("fixture host calls did not start")
                if self.number >= 4:
                    return b""
                self.number += 1
                return json.dumps(_request(request_id=self.number)).encode() + b"\n"

        class Sink(io.BytesIO):
            def write(self, value):
                result = super().write(value)
                if json.loads(value).get("error", {}).get("code") == -32001:
                    busy_written.set()
                return result

        with _host(action) as port:
            self._write_credentials(port)
            relay = self._relay()
            sink = Sink()
            thread = threading.Thread(target=relay.serve, args=(Source(), sink), daemon=True)
            thread.start()
            try:
                self.assertTrue(first_three_started.wait(1))
                self.assertTrue(busy_written.wait(1), "relay saturation must reject immediately, not add another queued network deadline")
            finally:
                release.set()
                thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sorted(active), [1, 2, 3])
        responses = [json.loads(line) for line in sink.getvalue().splitlines()]
        rejected = [value["id"] for value in responses if value.get("error", {}).get("code") == -32001]
        self.assertEqual(rejected, [4])

    def test_notifications_and_stdio_eof_do_not_stop_shared_host(self):
        seen = []

        def action(handler, value):
            seen.append(value)
            if "id" not in value:
                _response(handler, None, status=202)
            else:
                _response(handler, {"jsonrpc": "2.0", "id": value["id"], "result": {}})

        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        first = _request(request_id=1)
        with _host(action) as port:
            self._write_credentials(port)
            relay = self._relay()
            source = io.BytesIO((json.dumps(notification) + "\n" + json.dumps(first) + "\n").encode())
            destination = io.BytesIO()
            relay.serve(source, destination)
            self.assertEqual(json.loads(destination.getvalue())["id"], 1)
            self.assertIn("result", relay.dispatch(_request(request_id=2)))
        self.assertEqual(len(seen), 3)

    def test_credentials_are_bounded_and_require_exact_loopback_destination(self):
        cases = [
            {"url": "https://127.0.0.1:1234/mcp"},
            {"url": "http://localhost:1234/mcp"},
            {"url": "http://127.0.0.1:0/mcp"},
            {"url": "http://127.0.0.1:65536/mcp"},
            {"url": "http://127.0.0.1:1234/mcp?secret=x"},
            {"url": "http://127.0.0.1:1234/mcp#fragment"},
            {"url": "http://user@127.0.0.1:1234/mcp"},
            {"url": "http://127.0.0.1:1234/other"},
            {"bearer_token": "a" * 31},
            {"bearer_token": "a" * 513},
            {"bearer_token": "a" * 40 + "\r\nInjected: x"},
        ]
        relay = self._relay()
        with patch.object(relay_module.http.client, "HTTPConnection") as connect:
            for value in cases:
                with self.subTest(value=value):
                    self._write_credentials(1234, **value)
                    result = relay.dispatch(_request())
                    self.assertEqual(result["error"]["data"]["execution_status"], "not_submitted")
            self.credentials.write_bytes(b" " * (16 * 1024 + 1))
            self.assertEqual(relay.dispatch(_request())["error"]["data"]["reason"], "credentials_unavailable")
            self.credentials.write_text('{"schema":1,"schema":1,"endpoints":{}}', encoding="utf-8")
            self.assertEqual(relay.dispatch(_request())["error"]["data"]["reason"], "credentials_unavailable")
            connect.assert_not_called()

    def test_disconnect_after_acceptance_is_unconfirmed_without_replay(self):
        accepted = []

        def action(handler, value):
            accepted.append(value)
            handler.connection.shutdown(socket.SHUT_RDWR)

        with _host(action) as port:
            self._write_credentials(port)
            result = self._relay().dispatch(_request())
        self.assertEqual(len(accepted), 1)
        self.assertEqual(result["error"]["data"]["execution_status"], "unconfirmed")
        self.assertIs(result["error"]["data"]["automatic_retry"], False)
        self.assertIn("file_info", result["error"]["data"]["next_action"])
        self.assertNotIn(TOKEN_A, repr(result) + repr(self.recorder.events))

    def test_redirect_is_not_followed(self):
        calls = []

        def action(handler, value):
            calls.append(value)
            handler.send_response(307)
            handler.send_header("Location", "/mcp")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        with _host(action) as port:
            self._write_credentials(port)
            result = self._relay().dispatch(_request())
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["error"]["data"]["reason"], "unexpected_http_status")
        self.assertEqual(result["error"]["data"]["execution_status"], "unconfirmed")

    def test_malformed_or_mismatched_reply_is_unconfirmed(self):
        values = [
            {"jsonrpc": "2.0", "id": 99, "result": {}},
            {"jsonrpc": "2.0", "id": False, "result": {}},
            {"jsonrpc": "2.0", "id": 0, "result": {}, "error": {"code": -1, "message": "x"}},
            {"jsonrpc": "2.0", "id": 0, "error": {"code": True, "message": "x"}},
            [],
        ]
        for value in values:
            with self.subTest(value=value), _host(lambda handler, request: _response(handler, value)) as port:
                self._write_credentials(port)
                result = self._relay().dispatch(_request())
                self.assertEqual(result["error"]["data"]["execution_status"], "unconfirmed")

    def test_request_and_response_limits_fail_without_retry(self):
        with patch.object(relay_module, "MAX_SHARED_REQUEST_BYTES", 64):
            result = self._relay().dispatch(_request("a" * 100))
        self.assertEqual(result["error"]["data"]["reason"], "request_exceeds_limit")
        self.assertEqual(result["error"]["data"]["execution_status"], "not_submitted")
        calls = []

        def action(handler, value):
            calls.append(value)
            _response(handler, {"jsonrpc": "2.0", "id": 0, "result": "x" * 256})

        with _host(action) as port:
            self._write_credentials(port)
            with patch.object(relay_module, "MAX_SHARED_RESPONSE_BYTES", 128):
                result = self._relay().dispatch(_request())
        self.assertEqual(result["error"]["data"]["reason"], "response_exceeds_limit")
        self.assertEqual(result["error"]["data"]["execution_status"], "unconfirmed")
        self.assertEqual(len(calls), 1)

    def test_existing_image_sized_payload_above_eight_mib_is_not_narrowed(self):
        payload = "x" * (9 * 1024 * 1024)

        def action(handler, value):
            _response(handler, {"jsonrpc": "2.0", "id": 0, "result": {"content": [{"type": "image", "mimeType": "image/png", "data": payload}]}})

        with _host(action) as port:
            self._write_credentials(port)
            result = self._relay().dispatch(_request())
        self.assertEqual(result["result"]["content"][0]["data"], payload)

    def test_absolute_deadline_stops_trickled_headers_and_body(self):
        for phase in ("headers", "body"):
            stop = threading.Event()

            def action(handler, value):
                payload = b'{"jsonrpc":"2.0","id":0,"result":{}}'
                headers = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " + str(len(payload)).encode() + b"\r\nConnection: close\r\n\r\n"
                if phase == "body":
                    handler.wfile.write(headers)
                    handler.wfile.flush()
                    stream = payload
                else:
                    stream = headers
                for value in stream:
                    handler.wfile.write(bytes([value]))
                    handler.wfile.flush()
                    if stop.wait(0.02):
                        return

            with self.subTest(phase=phase), _host(action) as port:
                self._write_credentials(port)
                started = time.monotonic()
                try:
                    result = self._relay(timeout_seconds=0.12).dispatch(_request())
                finally:
                    stop.set()
                self.assertLess(time.monotonic() - started, 0.8)
                self.assertEqual(result["error"]["data"]["reason"], "network_deadline_exceeded")
                self.assertEqual(result["error"]["data"]["execution_status"], "unconfirmed")


if __name__ == "__main__":
    unittest.main()
