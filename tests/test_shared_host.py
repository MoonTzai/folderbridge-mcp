from __future__ import annotations

import http.client
import hashlib
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from folderbridge_mcp.config import Task, load_config
import folderbridge_mcp.task_runner as task_runner_module
import folderbridge_mcp.tools as tools_module
from folderbridge_mcp.shared_host import SharedRuntimeHost
from folderbridge_mcp.tools import ToolRuntime, success_result


def rpc(method="ping", params=None, request_id=1):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}


def post(endpoint, request, *, token=None, extra_headers=None):
    target = urlsplit(endpoint.url)
    connection = http.client.HTTPConnection(target.hostname, target.port, timeout=3)
    headers = {
        "Authorization": "Bearer " + (token if token is not None else endpoint.credentials()["bearer_token"]),
        "Content-Type": "application/json", "MCP-Protocol-Version": "2025-11-25",
    }
    headers.update(extra_headers or {})
    try:
        connection.request("POST", "/mcp", json.dumps(request).encode(), headers)
        response = connection.getresponse()
        data = response.read()
        return response.status, json.loads(data) if data else None
    finally:
        connection.close()


class FakeRuntime:
    identity = {"name": "test", "version": "1"}
    instructions = "test"
    flight_recorder = None

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.completed = threading.Event()
        self.closed = False
        self.calls = []

    def call(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "edit_file":
            self.started.set()
            self.release.wait(3)
            self.completed.set()
        return success_result({"name": name, "value": arguments.get("value", "好" * 20000)})

    def list_tools(self):
        return []

    def begin_shutdown(self):
        self.release.set()

    def close(self):
        self.closed = True


class SharedHostTests(unittest.TestCase):
    def setUp(self):
        self.runtime = FakeRuntime()
        self.host = SharedRuntimeHost(self.runtime, data_workers=1, dispatch_seconds=2, read_seconds=0.3)
        self.host.start()
        self.openai = self.host.endpoints["openai"]
        self.gateway = self.host.endpoints["gateway"]

    def tearDown(self):
        self.runtime.release.set()
        self.host.close()

    def test_saturated_ingress_does_not_take_other_ingress_slots_or_mix_ids(self):
        responses = []
        caller = threading.Thread(target=lambda: responses.append(post(self.openai, rpc("tools/call", {"name": "edit_file", "arguments": {"value": "openai"}}, 7))))
        caller.start()
        try:
            self.assertTrue(self.runtime.started.wait(1))
            _, busy = post(self.openai, rpc("tools/call", {"name": "workspace"}, 8))
            self.assertEqual(busy["error"]["data"]["executed"], False)
            _, other = post(self.gateway, rpc("tools/call", {"name": "workspace", "arguments": {"value": "gemini"}}, 7))
            self.assertEqual(other["id"], 7)
            self.assertEqual(other["result"]["structuredContent"]["value"], "gemini")
            self.assertFalse(self.runtime.completed.is_set())
        finally:
            self.runtime.release.set()
            caller.join(2)
        self.assertEqual(responses[0][1]["result"]["structuredContent"]["value"], "openai")
        self.assertEqual(len(self.runtime.calls), 2)

    def test_gateway_projects_full_json_while_openai_contract_remains(self):
        request = rpc("tools/call", {"name": "workspace"})
        _, original = post(self.openai, request)
        _, projected = post(self.gateway, request)
        self.assertEqual(original["result"]["structuredContent"], projected["result"]["structuredContent"])
        self.assertEqual(json.loads(projected["result"]["content"][0]["text"])["value"], "好" * 20000)
        self.assertIn("preview truncated", original["result"]["content"][0]["text"])

    def test_auth_is_rejected_before_waiting_for_declared_body(self):
        target = urlsplit(self.openai.url)
        client = socket.create_connection((target.hostname, target.port), timeout=1)
        try:
            client.sendall((f"POST /mcp HTTP/1.1\r\nHost: {self.openai.authority}\r\nAuthorization: Bearer wrong\r\nContent-Type: application/json\r\nContent-Length: 1000000\r\n\r\n").encode())
            self.assertIn(b"401 Unauthorized", client.recv(4096))
            self.assertEqual(self.runtime.calls, [])
        finally:
            client.close()

    def test_origin_and_version_are_rejected_and_notifications_are_202(self):
        status, _ = post(self.openai, rpc(), extra_headers={"Origin": "https://example.com"})
        self.assertEqual(status, 403)
        status, _ = post(self.gateway, rpc(), extra_headers={"MCP-Protocol-Version": "2026-07-28"})
        self.assertEqual(status, 400)
        status, payload = post(self.gateway, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual((status, payload), (202, None))
        connection = http.client.HTTPConnection("127.0.0.1", urlsplit(self.gateway.url).port, timeout=1)
        try:
            connection.request("GET", "/mcp", headers={"Authorization": "Bearer " + self.gateway.credentials()["bearer_token"]})
            self.assertEqual(connection.getresponse().status, 405)
        finally:
            connection.close()

    def test_saturated_control_lane_rejects_notifications_without_rpc_reply(self):
        both_started = threading.Barrier(3)
        release = threading.Event()
        original = self.host.mcp.dispatch

        def delayed(request):
            if request.get("method") == "ping":
                both_started.wait(timeout=2)
                release.wait(2)
            return original(request)

        with mock.patch.object(self.host.mcp, "dispatch", side_effect=delayed):
            callers = [threading.Thread(target=lambda: post(self.openai, rpc()), daemon=True) for _ in range(2)]
            for caller in callers:
                caller.start()
            try:
                both_started.wait(timeout=2)
                status, response = post(self.openai, {"jsonrpc": "2.0", "method": "notifications/initialized"})
                self.assertEqual(status, 503)
                self.assertNotIn("jsonrpc", response)
                self.assertNotIn("id", response)
            finally:
                release.set()
                for caller in callers:
                    caller.join(2)

    def test_wait_timeout_is_unknown_outcome_and_never_replays(self):
        self.openai.dispatch_seconds = 0.05
        _, response = post(self.openai, rpc("tools/call", {"name": "edit_file"}))
        self.assertEqual(response["error"]["data"]["outcome"], "unknown")
        self.assertFalse(response["error"]["data"]["retry_safe"])
        self.assertFalse(self.runtime.completed.is_set())
        self.assertFalse(self.runtime.closed)
        self.runtime.release.set()
        self.assertTrue(self.runtime.completed.wait(1))
        self.assertEqual(len(self.runtime.calls), 1)
        self.assertEqual(post(self.gateway, rpc())[0], 200)

    def test_client_disconnect_does_not_cancel_host_work(self):
        target = urlsplit(self.openai.url)
        client = socket.create_connection((target.hostname, target.port), timeout=1)
        data = json.dumps(rpc("tools/call", {"name": "edit_file"})).encode()
        client.sendall((f"POST /mcp HTTP/1.1\r\nHost: {self.openai.authority}\r\nAuthorization: Bearer {self.openai.credentials()['bearer_token']}\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n").encode() + data)
        self.assertTrue(self.runtime.started.wait(1))
        client.close()
        self.assertEqual(post(self.gateway, rpc())[0], 200)
        self.assertFalse(self.runtime.closed)
        self.runtime.release.set()
        self.assertTrue(self.runtime.completed.wait(1))
        self.assertEqual(len(self.runtime.calls), 1)

    def test_slow_header_is_bounded_without_consuming_other_ingress(self):
        client = socket.create_connection(("127.0.0.1", urlsplit(self.openai.url).port), timeout=2)
        try:
            client.sendall(b"POST /mcp HTTP/1.1\r\n")
            self.assertEqual(post(self.gateway, rpc())[0], 200)
            self.assertIn(b"408 Request Timeout", client.recv(4096))
        finally:
            client.close()

    def test_credentials_rotate_and_diagnostics_never_include_bearers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.host.write_credentials(Path(directory) / "credentials.json")
            data = json.loads(path.read_text())
            self.assertEqual(data["schema"], 1)
            self.assertNotEqual(data["endpoints"]["openai"]["bearer_token"], data["endpoints"]["gateway"]["bearer_token"])
            self.assertNotIn(data["endpoints"]["openai"]["bearer_token"], json.dumps(self.host.describe()))


class SharedHostRealRuntimeTests(unittest.TestCase):
    def test_real_promoted_job_is_shared_and_its_lock_does_not_block_other_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            first_root, other_root = Path(directory) / "first", Path(directory) / "other"
            first_root.mkdir()
            other_root.mkdir()
            release = first_root / "release.txt"
            code = "import pathlib,time; p=pathlib.Path(" + repr(str(release)) + "); end=time.monotonic()+5\nwhile not p.exists() and time.monotonic()<end: time.sleep(0.01)\nprint('finished')"
            task = Task("shared-job", (sys.executable, "-c", code), 10)
            runtime = ToolRuntime.from_roots([first_root, other_root], capabilities=("test",))
            host = SharedRuntimeHost(runtime)
            host.start()
            first_id, other_id = (target.workspace_id for target in runtime._targets)

            def run_capability(root, name, *, task_runner=None):
                return task_runner(root, task)

            try:
                with mock.patch.object(tools_module, "run_capability", side_effect=run_capability), mock.patch.object(task_runner_module, "TRANSPORT_RESPONSE_BUDGET_SECONDS", 0.03), mock.patch.object(tools_module, "WORKSPACE_MUTATION_WAIT_SECONDS", 0.03):
                    first, second = host.endpoints["openai"], host.endpoints["gateway"]
                    _, start = post(first, rpc("tools/call", {"name": "run_capability", "arguments": {"workspace_id": first_id, "name": "test"}}))
                    job = start["result"]["structuredContent"]["job_id"]
                    _, status = post(second, rpc("tools/call", {"name": "run_capability", "arguments": {"workspace_id": first_id, "action": "status", "job_id": job}}))
                    self.assertEqual(status["result"]["structuredContent"]["job_id"], job)
                    self.assertEqual(status["result"]["structuredContent"]["status"], "running")
                    _, conflict = post(second, rpc("tools/call", {"name": "edit_file", "arguments": {"workspace_id": first_id, "path": "conflict.txt", "create_content": "blocked"}}))
                    self.assertEqual(conflict["result"]["structuredContent"]["error"]["code"], "WORKSPACE_BUSY")
                    _, independent = post(second, rpc("tools/call", {"name": "edit_file", "arguments": {"workspace_id": other_id, "path": "independent.txt", "create_content": "works"}}))
                    self.assertFalse(independent["result"]["isError"], independent)
                    self.assertEqual((other_root / "independent.txt").read_text(), "works")
                    release.write_text("done")
            finally:
                release.write_text("done")
                host.close()

    def test_two_ingresses_share_files_write_transactions_and_mutation_coordinator(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = ToolRuntime(root, load_config(root))
            host = SharedRuntimeHost(runtime)
            host.start()
            try:
                first, second = host.endpoints["openai"], host.endpoints["gateway"]
                _, begin = post(first, rpc("tools/call", {"name": "write_file", "arguments": {"action": "begin", "path": "shared.txt", "mode": "create"}}))
                transaction = begin["result"]["structuredContent"]["transaction_id"]
                _, append = post(second, rpc("tools/call", {"name": "write_file", "arguments": {"action": "append", "transaction_id": transaction, "offset": 0, "chunk": "shared owner"}}))
                self.assertFalse(append["result"]["isError"])
                _, commit = post(second, rpc("tools/call", {"name": "write_file", "arguments": {"action": "commit", "transaction_id": transaction, "expected_size": len(b"shared owner"), "expected_sha256": hashlib.sha256(b"shared owner").hexdigest()}}))
                self.assertFalse(commit["result"]["isError"], commit)
                _, read = post(first, rpc("tools/call", {"name": "workspace", "arguments": {"action": "read", "path": "shared.txt"}}))
                self.assertEqual(read["result"]["structuredContent"]["text"], "shared owner")
                self.assertIs(first.host.runtime._workspace_mutations, second.host.runtime._workspace_mutations)
            finally:
                host.close()


if __name__ == "__main__":
    unittest.main()
