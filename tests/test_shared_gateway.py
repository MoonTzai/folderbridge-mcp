"""Local-only contract tests: real FastMCP HTTP stack and real RSA JWT checks."""
import concurrent.futures
import hashlib
import http.client
import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from urllib.parse import urlsplit

import importlib.util

if importlib.util.find_spec("fastmcp") is None:
    raise unittest.SkipTest("Optional gateway dependencies are absent; install requirements-gateway.txt for OAuth integration tests")

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, PrivateFormat, NoEncryption
import jwt
from starlette.testclient import TestClient

from folderbridge_mcp import gateway
from folderbridge_mcp.config import load_config
from folderbridge_mcp.shared_host import SharedRuntimeHost
from folderbridge_mcp.tools import ToolRuntime


PUBLIC_URL = "https://folderbridge.example.ts.net/mcp/v1"
ISSUER = "https://identity.example.com"
BACKEND_TOKEN = "internal-test-only-" + "a" * 48


class ConfigTests(unittest.TestCase):
    def config(self, **changes):
        values = dict(public_url=PUBLIC_URL, issuer=ISSUER, jwks_uri=ISSUER + "/jwks", owner_subjects=("owner-1",))
        values.update(changes)
        return gateway.GatewayConfig(**values)

    def test_reads_only_gateway_ingress_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.json"
            path.write_text(json.dumps({"schema": 1, "endpoints": {
                "openai": {"url": "http://127.0.0.1:9001/mcp", "bearer_token": "o" * 64},
                "gateway": {"url": "http://127.0.0.1:9002/mcp", "bearer_token": BACKEND_TOKEN}}}))
            config, token = gateway.resolve_host_credentials(self.config(), path, environ={})
        self.assertEqual(config.backend_url, "http://127.0.0.1:9002/mcp")
        self.assertEqual(token, BACKEND_TOKEN)

    def test_credentials_url_cannot_redirect_to_remote_host(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.json"
            path.write_text(json.dumps({"schema": 1, "endpoints": {"gateway": {
                "url": "https://evil.example/mcp", "bearer_token": BACKEND_TOKEN}}}))
            with self.assertRaises(ValueError):
                gateway.resolve_host_credentials(self.config(), path, environ={})

    def test_explicit_environment_override_requires_url_and_valid_secret(self):
        values = {"FOLDERBRIDGE_GATEWAY_BACKEND_TOKEN": BACKEND_TOKEN}
        with self.assertRaises(ValueError):
            gateway.resolve_host_credentials(self.config(), environ=values)
        config, token = gateway.resolve_host_credentials(self.config(backend_url="http://127.0.0.1:9002/mcp"), environ=values)
        self.assertEqual(token, BACKEND_TOKEN)
        self.assertEqual(config.backend_url, "http://127.0.0.1:9002/mcp")
        values["FOLDERBRIDGE_GATEWAY_BACKEND_TOKEN"] = "x" * 513
        with self.assertRaises(ValueError):
            gateway.resolve_host_credentials(config, environ=values)

    def test_unknown_credentials_schema_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.json"
            for schema in (None, 2, True):
                path.write_text(json.dumps({"schema": schema, "endpoints": {"gateway": {
                    "url": "http://127.0.0.1:9002/mcp", "bearer_token": BACKEND_TOKEN}}}))
                with self.subTest(schema=schema), self.assertRaises(ValueError):
                    gateway.resolve_host_credentials(self.config(), path, environ={})


class Backend(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    records = []
    records_lock = threading.Lock()
    slow_started = threading.Event()
    slow_release = threading.Event()
    persistent_jobs = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.reply(405)

    def do_DELETE(self):
        self.reply(405)

    def reply(self, status, result=None):
        body = b"" if result is None else json.dumps(result, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        try:
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # The real SDK can close a notification-only HTTP exchange when
            # the per-request backend session exits. No execution is retried.
            pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.records_lock:
            self.records.append((data, dict(self.headers)))
        if self.headers.get("Authorization") != f"Bearer {BACKEND_TOKEN}":
            self.reply(401)
            return
        method = data.get("method")
        if "id" not in data:
            self.reply(202)
            return
        if method == "initialize":
            result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "FakePersistentHost", "version": "test"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "extension", "description": "Test fixture",
                                "inputSchema": {"type": "object", "additionalProperties": True}}]}
        elif method == "tools/call":
            args = data["params"].get("arguments", {})
            action = args.get("action")
            if action == "rpc_error":
                self.reply(200, {"jsonrpc": "2.0", "id": data["id"], "error": {
                    "code": -32026, "message": "Response wait expired; execution outcome is not yet confirmed",
                    "data": {"outcome": "unknown", "retry_safe": False, "trace_id": "trace-fixture"}}})
                return
            if action == "disconnect_after_effect":
                self.persistent_jobs["effect-count"] = self.persistent_jobs.get("effect-count", 0) + 1
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            if action == "slow":
                self.slow_started.set()
                self.slow_release.wait(5)
            if action == "start":
                self.persistent_jobs["job-fixture"] = "running"
                payload = {"ok": True, "job_id": "job-fixture", "status": "running"}
            elif action == "status":
                payload = {"ok": True, "job_id": "job-fixture", "status": self.persistent_jobs["job-fixture"]}
            else:
                payload = {"ok": action != "error", "echo": args, "data": "汉字" * 10000}
            text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            result = {"content": [{"type": "text", "text": text}],
                      "structuredContent": payload, "isError": action == "error"}
        elif method == "ping":
            result = {}
        else:
            self.reply(200, {"jsonrpc": "2.0", "id": data["id"], "error": {"code": -32601, "message": "unsupported"}})
            return
        self.reply(200, {"jsonrpc": "2.0", "id": data["id"], "result": result})


class GatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.public_key = cls.key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        cls.private_key = cls.key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        cls.backend = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
        cls.backend.daemon_threads = True
        cls.thread = threading.Thread(target=cls.backend.serve_forever, daemon=True)
        cls.thread.start()
        cls.config = gateway.GatewayConfig(
            public_url=PUBLIC_URL, issuer=ISSUER, jwks_uri=ISSUER + "/jwks",
            owner_subjects=("owner-1",), backend_url=f"http://127.0.0.1:{cls.backend.server_port}/mcp",
        )

    @classmethod
    def tearDownClass(cls):
        Backend.slow_release.set()
        cls.backend.shutdown()
        cls.backend.server_close()
        cls.thread.join(2)

    def setUp(self):
        verifier = gateway.OwnerJWTVerifier(
            owner_subjects=("owner-1",), public_key=self.public_key,
            issuer=ISSUER, audience=PUBLIC_URL, algorithm="RS256",
            required_scopes=["folderbridge:access"],
        )
        with patch.object(gateway, "OwnerJWTVerifier", return_value=verifier):
            app, _ = gateway.build_gateway(self.config, BACKEND_TOKEN)
        self.client_context = TestClient(app, base_url=self.config.public_origin)
        self.client = self.client_context.__enter__()

    def tearDown(self):
        Backend.slow_release.set()
        self.client_context.__exit__(None, None, None)

    def token(self, **changes):
        claims = {"iss": ISSUER, "aud": PUBLIC_URL, "sub": "owner-1",
                  "client_id": "gemini-fixture", "scope": "folderbridge:access", "exp": int(time.time()) + 300}
        claims.update(changes)
        return jwt.encode(claims, self.private_key, algorithm="RS256")

    def call(self, arguments, *, token=None, request_id=1, extra_headers=None):
        headers = {"Authorization": "Bearer " + (token or self.token()),
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
        headers.update(extra_headers or {})
        return self.client.post("/mcp/v1", headers=headers, json={
            "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
            "params": {"name": "extension", "arguments": arguments},
        })

    def test_public_metadata_exact_resource_and_required_scope(self):
        result = self.client.get("/.well-known/oauth-protected-resource/mcp/v1")
        self.assertEqual(result.status_code, 200, result.text)
        body = result.json()
        self.assertEqual(body["resource"], PUBLIC_URL)
        self.assertEqual(body["authorization_servers"], [ISSUER + "/"])
        self.assertEqual(body["scopes_supported"], ["folderbridge:access"])
        response = self.client.post("/mcp/v1", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(response.status_code, 401)
        self.assertIn("resource_metadata=", response.headers["www-authenticate"])
        response = self.client.post("/mcp/v1", headers={"Content-Length": str(gateway.MAX_REQUEST_BYTES + 1)}, content=b"{}")
        self.assertEqual(response.status_code, 401)

    def test_auth_rejects_wrong_subject_scope_issuer_audience_and_expiry(self):
        for changes in ({"sub": "other"}, {"scope": "openid"}, {"iss": ISSUER + "/wrong"},
                        {"aud": "other-api"}, {"exp": int(time.time()) - 1}, {"exp": None}):
            with self.subTest(changes=changes):
                result = self.call({}, token=self.token(**changes))
                self.assertEqual(result.status_code, 401, result.text)

    def test_bad_signature_is_rejected_before_any_backend_call(self):
        with Backend.records_lock:
            before = len(Backend.records)
        token = self.token()
        signature = token.rsplit(".", 1)[1]
        bad = token.rsplit(".", 1)[0] + "." + ("A" if signature[0] != "A" else "B") + signature[1:]
        self.assertEqual(self.call({}, token=bad).status_code, 401)
        with Backend.records_lock:
            self.assertEqual(len(Backend.records), before)

    def test_legacy_initialize_and_no_get_stream(self):
        response = self.client.post("/mcp/v1", headers={"Authorization": "Bearer " + self.token(),
            "Accept": "application/json, text/event-stream"}, json={"jsonrpc": "2.0", "id": 7,
            "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "Gemini-test", "version": "1"}}})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(self.client.get("/mcp/v1").status_code, 405)
        self.assertEqual(self.call({}, extra_headers={"MCP-Protocol-Version": "2026-07-28"}).status_code, 400)

    def test_full_json_and_error_details_survive_with_no_auth_passthrough(self):
        for action in ("echo", "error"):
            response = self.call({"action": action}, extra_headers={"X-Should-Not-Forward": "external"})
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()["result"]
            self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
            self.assertEqual(len(result["structuredContent"]["data"]), 20000)
            self.assertEqual(result.get("isError", False), action == "error")
        with Backend.records_lock:
            calls = [(msg, headers) for msg, headers in Backend.records if msg.get("method") == "tools/call"]
        self.assertTrue(calls)
        for _, headers in calls:
            lowered = {k.lower(): v for k, v in headers.items()}
            self.assertEqual(lowered["authorization"], "Bearer " + BACKEND_TOKEN)
            self.assertNotIn("x-should-not-forward", lowered)

    def test_jobs_survive_request_session_close(self):
        response = self.call({"action": "start"})
        self.assertEqual(response.json()["result"]["structuredContent"]["job_id"], "job-fixture")
        response = self.call({"action": "status"})
        self.assertEqual(response.json()["result"]["structuredContent"]["status"], "running")

    def test_upstream_unknown_outcome_rpc_error_preserves_do_not_retry_data(self):
        response = self.call({"action": "rpc_error"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        result = body["result"]
        self.assertTrue(result["isError"])
        error = result["structuredContent"]["error"]
        self.assertEqual(error["code"], -32026, body)
        self.assertEqual(error["details"], {"outcome": "unknown", "retry_safe": False, "trace_id": "trace-fixture"})
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])

    def test_disconnect_after_effect_is_unknown_and_is_not_retried(self):
        Backend.persistent_jobs["effect-count"] = 0
        response = self.call({"action": "disconnect_after_effect"})
        result = response.json()["result"]
        self.assertTrue(result["isError"])
        self.assertFalse(result["structuredContent"]["error"]["details"]["retry_safe"])
        self.assertEqual(Backend.persistent_jobs["effect-count"], 1)

    def test_slow_call_does_not_serialize_another_call_with_same_rpc_id(self):
        Backend.slow_started.clear()
        Backend.slow_release.clear()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            slow = pool.submit(self.call, {"action": "slow", "marker": "A"}, request_id=99)
            self.assertTrue(Backend.slow_started.wait(2))
            fast = pool.submit(self.call, {"action": "echo", "marker": "B"}, request_id=99)
            fast_result = fast.result(timeout=2).json()
            self.assertEqual(fast_result["result"]["structuredContent"]["echo"]["marker"], "B")
            self.assertFalse(slow.done())
            Backend.slow_release.set()
            self.assertEqual(slow.result(timeout=2).json()["result"]["structuredContent"]["echo"]["marker"], "A")

    def test_rejects_untrusted_origin_and_oversize_upload(self):
        self.assertEqual(self.call({}, extra_headers={"Origin": "https://evil.example"}).status_code, 403)
        response = self.client.post("/mcp/v1", headers={"Authorization": "Bearer " + self.token(),
            "Content-Length": str(gateway.MAX_REQUEST_BYTES + 1)}, content=b"{}")
        self.assertEqual(response.status_code, 413)


class RealHostGatewayTests(unittest.TestCase):
    def test_real_host_preserves_instructions_catalog_and_cross_ingress_write_with_separate_credentials(self):
        """Exercise the real proxy and core together, with no external plugin execution."""
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_key = key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        private_key = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        verifier = gateway.OwnerJWTVerifier(
            owner_subjects=("owner-1",), public_key=public_key,
            issuer=ISSUER, audience=PUBLIC_URL, algorithm="RS256",
            required_scopes=["folderbridge:access"],
        )
        oauth_token = jwt.encode({
            "iss": ISSUER, "aud": PUBLIC_URL, "sub": "owner-1",
            "scope": "folderbridge:access", "exp": int(time.time()) + 300,
        }, private_key, algorithm="RS256")
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            # Enable each catalog family, but only exercise local file operations.
            runtime = ToolRuntime(workspace, load_config(workspace), allow_tasks=True, capabilities=("test",))
            host = SharedRuntimeHost(runtime)
            host.start()
            try:
                credentials = host.write_credentials(workspace / "runtime-state" / "credentials.json")
                config = gateway.GatewayConfig(
                    public_url=PUBLIC_URL, issuer=ISSUER, jwks_uri=ISSUER + "/jwks",
                    owner_subjects=("owner-1",),
                )
                config, internal_token = gateway.resolve_host_credentials(config, credentials, environ={})
                openai, private_gateway = host.endpoints["openai"], host.endpoints["gateway"]
                self.assertIs(openai.host.runtime, runtime)
                self.assertIs(private_gateway.host.runtime, runtime)
                self.assertEqual(config.backend_url, private_gateway.url)
                self.assertNotEqual(internal_token, openai.credentials()["bearer_token"])

                def private_request(endpoint, method, params=None, *, token=None):
                    target = urlsplit(endpoint.url)
                    connection = http.client.HTTPConnection(target.hostname, target.port, timeout=3)
                    try:
                        connection.request("POST", "/mcp", json.dumps({
                            "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
                        }), {"Content-Type": "application/json", "MCP-Protocol-Version": "2025-11-25",
                            "Authorization": "Bearer " + (token if token is not None else endpoint.credentials()["bearer_token"])})
                        response = connection.getresponse()
                        return response.status, json.loads(response.read())
                    finally:
                        connection.close()

                # The real host refuses both public OAuth and the other ingress's
                # token. Successful proxy calls below therefore require its own secret.
                for wrong_token in (oauth_token, openai.credentials()["bearer_token"]):
                    self.assertEqual(private_request(private_gateway, "ping", token=wrong_token)[0], 401)

                # Guard against an accidental second runtime, including from_roots().
                with patch.object(ToolRuntime, "_configure", side_effect=AssertionError("Gateway must reuse the existing runtime")), \
                        patch.object(gateway, "OwnerJWTVerifier", return_value=verifier):
                    app, _ = gateway.build_gateway(config, internal_token)
                    with TestClient(app, base_url=config.public_origin) as client:
                        def remote_request(method, params=None):
                            response = client.post("/mcp/v1", json={
                                "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
                            }, headers={"Authorization": "Bearer " + oauth_token,
                                "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"})
                            self.assertEqual(response.status_code, 200, response.text)
                            return response.json()

                        def catalog(tools):
                            return {tool["name"]: tool["inputSchema"] for tool in tools}

                        initialize = {
                            "protocolVersion": "2025-11-25", "capabilities": {},
                            "clientInfo": {"name": "Gateway-instructions-regression", "version": "1"},
                        }
                        status, host_initialize = private_request(private_gateway, "initialize", initialize)
                        self.assertEqual(status, 200)
                        host_instructions = host_initialize["result"]["instructions"]
                        self.assertEqual(host_instructions, runtime.instructions)
                        self.assertIn("skill-engine", host_instructions)
                        self.assertIn("action 'match'", host_instructions)
                        self.assertIn("action 'get'", host_instructions)
                        self.assertIn("Local Skill Engine:", host_instructions)
                        self.assertIn(runtime.skills.routing_index(max_chars=None), host_instructions)
                        self.assertEqual(
                            remote_request("initialize", initialize)["result"]["instructions"],
                            host_instructions,
                        )

                        expected = catalog(runtime.list_tools())
                        status, original = private_request(openai, "tools/list")
                        self.assertEqual(status, 200)
                        self.assertEqual(catalog(original["result"]["tools"]), expected)
                        self.assertEqual(catalog(remote_request("tools/list")["result"]["tools"]), expected)

                        _, started = private_request(openai, "tools/call", {"name": "write_file", "arguments": {
                            "action": "begin", "path": "shared.txt", "mode": "create"}})
                        transaction = started["result"]["structuredContent"]["transaction_id"]
                        payload = "GPT 与 Gemini 共享一个运行时".encode("utf-8")
                        appended = remote_request("tools/call", {"name": "write_file", "arguments": {
                            "action": "append", "transaction_id": transaction, "offset": 0, "chunk": payload.decode("utf-8")}})["result"]
                        self.assertFalse(appended.get("isError", False), appended)
                        digest = hashlib.sha256(payload).hexdigest()
                        committed = remote_request("tools/call", {"name": "write_file", "arguments": {
                            "action": "commit", "transaction_id": transaction,
                            "expected_size": len(payload), "expected_sha256": digest}})["result"]
                        self.assertFalse(committed.get("isError", False), committed)
                        self.assertEqual(json.loads(committed["content"][0]["text"]), committed["structuredContent"])
                        self.assertEqual(committed["structuredContent"]["sha256"], digest)
                        _, read = private_request(openai, "tools/call", {"name": "workspace", "arguments": {
                            "action": "read", "path": "shared.txt"}})
                        self.assertEqual(read["result"]["structuredContent"]["text"], payload.decode("utf-8"))
                        _, metadata = private_request(openai, "tools/call", {"name": "file_info", "arguments": {"path": "shared.txt"}})
                        self.assertEqual(metadata["result"]["structuredContent"]["sha256"], digest)
                        self.assertEqual((workspace / "shared.txt").read_bytes(), payload)
            finally:
                host.close()


if __name__ == "__main__":
    unittest.main()
