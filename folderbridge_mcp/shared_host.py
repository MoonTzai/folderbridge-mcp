"""Opt-in persistent, single-owner runtime behind two private HTTP adapters.

This is not a public listener or an OAuth implementation. The public gateway
authenticates the owner and uses its own local credential. Adapter disconnects
never close the runtime. Jobs/leases survive adapter restarts, not host crashes.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
import socketserver
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .mcp import (
    LEGACY_VERSIONS, MODERN_VERSION, McpRequestScheduler, McpServer,
    _reject_json_constant, _request_lane, _rpc_error,
)
from .remote_result import text_compatible_tool_result
from .shared_protocol import (
    MAX_SHARED_REQUEST_BYTES, MAX_SHARED_RESPONSE_BYTES, SHARED_CREDENTIALS_SCHEMA,
)
from .tools import ToolRuntime, success_result
from .user_paths import user_config_root


HTTP_HEADER_BYTES = 16 * 1024
HTTP_CONNECTIONS_PER_INGRESS = 8
HTTP_READ_SECONDS = 5.0
HTTP_WRITE_SECONDS = 5.0
HTTP_DISPATCH_SECONDS = 60.0
INGRESS_CONTROL_WORKERS = 2
INGRESS_DATA_WORKERS = 3


class _HttpReject(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message


class _PrivateServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = False

    def __init__(self, owner: "SharedIngress", port: int, max_connections: int):
        self.owner = owner
        self._slots = threading.BoundedSemaphore(max_connections)
        self.request_queue_size = max_connections
        super().__init__(("127.0.0.1", port), _RequestHandler)

    def process_request(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        if not self._slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        # No request bodies, bearer credentials or tracebacks in client logs.
        self.owner.record("shared.http_error", severity="warning")


class SharedIngress:
    """One trusted ingress with independent connection and execution budgets."""

    def __init__(
        self, host: "SharedRuntimeHost", name: str, *, port: int = 0,
        bearer_token: str | None = None,
        max_connections: int = HTTP_CONNECTIONS_PER_INGRESS,
        control_workers: int = INGRESS_CONTROL_WORKERS,
        data_workers: int = INGRESS_DATA_WORKERS,
        read_seconds: float = HTTP_READ_SECONDS,
        write_seconds: float = HTTP_WRITE_SECONDS,
        dispatch_seconds: float = HTTP_DISPATCH_SECONDS,
    ):
        if name not in {"openai", "gateway"}:
            raise ValueError("Unknown shared-host ingress")
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError("Invalid loopback port")
        if max_connections < 1 or min(read_seconds, write_seconds, dispatch_seconds) <= 0:
            raise ValueError("Connection and time budgets must be positive")
        token = bearer_token or secrets.token_urlsafe(32)
        if not isinstance(token, str) or not 32 <= len(token) <= 512 or not token.isascii() or any(c.isspace() for c in token):
            raise ValueError("Internal bearer credential must be 32..512 ASCII characters")
        self.host = host
        self.name = name
        self._token = token
        self.read_seconds = read_seconds
        self.write_seconds = write_seconds
        self.dispatch_seconds = dispatch_seconds
        self.control_workers = control_workers
        self.data_workers = data_workers
        self.max_connections = max_connections
        self._closed = threading.Event()
        # No deferred execution queue: one client cannot accumulate work that
        # starts after it has stopped waiting. Each ingress reserves its slots.
        self._scheduler = McpRequestScheduler(
            self.host.mcp.dispatch,
            control_workers=control_workers, control_max_inflight=control_workers,
            data_workers=data_workers, data_max_inflight=data_workers,
        )
        try:
            self._server = _PrivateServer(self, port, max_connections)
        except BaseException:
            self._scheduler.close()
            raise
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/mcp"

    @property
    def authority(self) -> str:
        return f"127.0.0.1:{self._server.server_address[1]}"

    def credentials(self) -> dict[str, str]:
        return {"url": self.url, "bearer_token": self._token}

    def record(self, event: str, **fields: Any) -> None:
        self.host.mcp._record(event, ingress=self.name, **fields)

    def start(self) -> None:
        if self._closed.is_set():
            raise RuntimeError("Shared ingress is closed")
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
                name=f"folderbridge-http-{self.name}", daemon=True,
            )
            self._thread.start()

    def stop_admission(self) -> None:
        self._closed.set()

    def close(self) -> None:
        self.stop_admission()
        if self._thread is not None:
            self._server.shutdown()
            self._thread.join(timeout=2)
            self._thread = None
        self._server.server_close()
        self._scheduler.close()

    def dispatch(self, request: Any, trace_id: str) -> dict[str, Any] | None:
        request_id = request.get("id") if isinstance(request, dict) else None
        if self._closed.is_set():
            return _rpc_error(request_id, -32001, "Shared host is stopping")
        complete = threading.Event()
        result: dict[str, Any] = {}
        admitted_at = time.monotonic()
        dispatch_deadline = admitted_at + self.dispatch_seconds

        def run() -> None:
            started = time.monotonic()
            # Shutdown can race admission, but adapter disconnection is not
            # cancellation. Once started, the host remains the execution owner.
            if self._closed.is_set() or started >= dispatch_deadline:
                result["response"] = _rpc_error(request_id, -32001, "Request expired before execution or host is stopping", {"executed": False})
                complete.set()
                return
            try:
                response = self.host.mcp.dispatch(request)
                response = self.host.decorate(response, request, self.name)
                result["response"] = response
            except Exception:
                result["response"] = _rpc_error(request_id, -32603, "Internal error")
            finally:
                self.record(
                    "shared.execution_complete", trace_id=trace_id,
                    request_id=request_id, lane=_request_lane(request),
                    queue_ms=round((started - admitted_at) * 1000, 3),
                    dispatch_ms=round((time.monotonic() - started) * 1000, 3),
                )
                complete.set()

        if not self._scheduler.submit(request, run):
            self.record("shared.busy", trace_id=trace_id, lane=_request_lane(request))
            return _rpc_error(request_id, -32001, "Ingress busy; request was not executed", {"executed": False})
        if not complete.wait(self.dispatch_seconds):
            self.record("shared.wait_expired", severity="warning", trace_id=trace_id, request_id=request_id)
            return _rpc_error(request_id, -32026, "Response wait expired; execution outcome is not yet confirmed", {
                "trace_id": trace_id, "outcome": "unknown", "retry_safe": False,
                "next_step": "Inspect job_list/status or file_info/workspace before issuing another mutation. No request was replayed.",
            })
        return result.get("response")


class _RequestHandler(socketserver.BaseRequestHandler):
    server: _PrivateServer

    @property
    def owner(self) -> SharedIngress:
        return self.server.owner

    def handle(self) -> None:
        trace_id = uuid.uuid4().hex
        try:
            request = self._read()
            response = self.owner.dispatch(request, trace_id)
            if response is None:
                self._send(202, None, trace_id)
            elif isinstance(request, dict) and "id" not in request:
                # A rejected notification gets an HTTP error, never a JSON-RPC
                # response with id:null (notifications have no response IDs).
                self._send(503, {"error": "Notification was not accepted"}, trace_id)
            else:
                self._send(200, response, trace_id)
        except _HttpReject as exc:
            self._send(exc.status, {"error": exc.message}, trace_id)
        except (TimeoutError, socket.timeout):
            self._send(408, {"error": "Request read deadline exceeded"}, trace_id)
        except (OSError, ValueError):
            self.owner.record("shared.connection_lost", severity="warning", trace_id=trace_id)

    def _recv(self, deadline: float, size: int) -> bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.request.settimeout(remaining)
        data = self.request.recv(size)
        if not data:
            raise _HttpReject(400, "Incomplete HTTP request")
        return data

    def _read(self) -> Any:
        deadline = time.monotonic() + self.owner.read_seconds
        header = bytearray()
        while b"\r\n\r\n" not in header:
            header.extend(self._recv(deadline, min(4096, HTTP_HEADER_BYTES + 1 - len(header))))
            separator = header.find(b"\r\n\r\n")
            if ((separator < 0 and len(header) > HTTP_HEADER_BYTES) or
                    (separator >= 0 and separator + 4 > HTTP_HEADER_BYTES)):
                raise _HttpReject(431, "HTTP headers exceed limit")
        raw, body = bytes(header).split(b"\r\n\r\n", 1)
        try:
            lines = raw.decode("ascii").split("\r\n")
            method, path, version = lines[0].split(" ")
            headers: dict[str, str] = {}
            for line in lines[1:]:
                name, value = line.split(":", 1)
                if not name or name.strip() != name or any(c.isspace() for c in name):
                    raise ValueError
                name = name.lower()
                if name in headers:
                    raise ValueError
                headers[name] = value.strip()
        except (UnicodeDecodeError, ValueError):
            raise _HttpReject(400, "Malformed HTTP headers") from None
        if version not in {"HTTP/1.0", "HTTP/1.1"}:
            raise _HttpReject(400, "Unsupported HTTP version")
        if headers.get("host") != self.owner.authority or "origin" in headers:
            raise _HttpReject(403, "Invalid local host or origin")
        if "transfer-encoding" in headers:
            raise _HttpReject(400, "Transfer encoding is not accepted")
        # Authenticate before reading/allocating the declared body, not after.
        auth = headers.get("authorization", "")
        if not hmac.compare_digest(auth, "Bearer " + self.owner._token):
            raise _HttpReject(401, "Invalid private-host credential")
        if path != "/mcp":
            raise _HttpReject(404, "Unknown endpoint")
        if method != "POST":
            raise _HttpReject(405, "Stateless endpoint accepts POST only")
        if headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise _HttpReject(415, "Expected application/json")
        protocol = headers.get("mcp-protocol-version")
        supported = set(LEGACY_VERSIONS) - {"2024-11-05"}
        if self.owner.name == "openai":
            supported.add(MODERN_VERSION)
        if protocol is not None and protocol not in supported:
            raise _HttpReject(400, "Unsupported MCP protocol version")
        raw_length = headers.get("content-length", "")
        if not raw_length.isascii() or not raw_length.isdigit():
            raise _HttpReject(400, "One non-negative Content-Length is required")
        length = int(raw_length)
        if length > MAX_SHARED_REQUEST_BYTES:
            raise _HttpReject(413, "MCP request exceeds private-host limit")
        if len(body) > length:
            raise _HttpReject(400, "Pipelined requests are not accepted")
        payload = bytearray(body)
        while len(payload) < length:
            payload.extend(self._recv(deadline, min(65536, length - len(payload))))
        try:
            request = json.loads(payload.decode("utf-8", errors="strict"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError):
            raise _HttpReject(400, "Invalid JSON") from None
        if self.owner.name == "gateway" and isinstance(request, dict):
            params = request.get("params", {})
            meta = params.get("_meta", {}) if isinstance(params, dict) else {}
            if isinstance(meta, dict) and "io.modelcontextprotocol/protocolVersion" in meta:
                raise _HttpReject(400, "Gateway ingress uses the 2025 MCP profile")
        return request

    def _send(self, status: int, payload: dict[str, Any] | None, trace_id: str) -> None:
        started = time.monotonic()
        try:
            data = b"" if payload is None else json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
            if len(data) > MAX_SHARED_RESPONSE_BYTES:
                request_id = payload.get("id") if isinstance(payload, dict) else None
                result = payload.get("result", {}) if isinstance(payload, dict) else {}
                structured = result.get("structuredContent", {}) if isinstance(result, dict) else {}
                hints = {k: structured[k] for k in ("job_id", "transaction_id", "path", "sha256") if isinstance(structured, dict) and isinstance(structured.get(k), str) and len(structured[k]) < 2048}
                payload = _rpc_error(request_id, -32027, "Execution returned a result larger than the private transport budget", {
                    "trace_id": trace_id, "execution_completed": True, "retry_safe": False,
                    "result_bytes": len(data), "recovery": hints,
                    "next_step": "Inspect existing jobs/files and use paginated retrieval. Do not repeat the mutation.",
                })
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            serialized = time.monotonic()
            reasons = {200: "OK", 202: "Accepted", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 408: "Request Timeout", 413: "Payload Too Large", 415: "Unsupported Media Type", 431: "Request Header Fields Too Large", 503: "Service Unavailable"}
            headers = [f"HTTP/1.1 {status} {reasons.get(status, 'Error')}", "Connection: close", "Cache-Control: no-store", f"Content-Length: {len(data)}", f"X-FolderBridge-Trace: {trace_id}"]
            if data:
                headers.append("Content-Type: application/json")
            if status == 405:
                headers.append("Allow: POST")
            self.request.settimeout(self.owner.write_seconds)
            self.request.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + data)
            self.owner.record("shared.response_written", trace_id=trace_id, http_status=status, response_bytes=len(data), serialize_ms=round((serialized - started) * 1000, 3), write_ms=round((time.monotonic() - serialized) * 1000, 3))
        except (OSError, ValueError, TypeError):
            self.owner.record("shared.response_lost", severity="warning", trace_id=trace_id)


class SharedRuntimeHost:
    """Own exactly one ToolRuntime; closing an ingress never owns that runtime."""

    def __init__(self, runtime: ToolRuntime, *, openai_port: int = 0, gateway_port: int = 0, **ingress_options: Any):
        self.runtime = runtime
        self.mcp = McpServer(runtime)
        self._closed = False
        self._close_lock = threading.Lock()
        self.endpoints: dict[str, SharedIngress] = {}
        try:
            self.endpoints["openai"] = SharedIngress(self, "openai", port=openai_port, **ingress_options)
            self.endpoints["gateway"] = SharedIngress(self, "gateway", port=gateway_port, **ingress_options)
        except BaseException:
            for endpoint in self.endpoints.values():
                endpoint.close()
            raise

    def start(self) -> None:
        for endpoint in self.endpoints.values():
            endpoint.start()

    def describe(self) -> dict[str, Any]:
        return {
            "runtime_owner": "one persistent process",
            "job_persistence": "memory only; survives adapter reconnect, not host restart",
            "network_scope": "loopback-only; public OAuth belongs to the separate gateway",
            "global_job_limits_shared": True,
            "ingresses": {name: {
                "url": endpoint.url, "control_workers": endpoint.control_workers,
                "data_workers": endpoint.data_workers, "execution_queue_slots": 0,
                "max_connections": endpoint.max_connections,
            } for name, endpoint in self.endpoints.items()},
        }

    def decorate(self, response: dict[str, Any] | None, request: Any, ingress: str) -> dict[str, Any] | None:
        if not isinstance(response, dict) or not isinstance(request, dict) or request.get("method") != "tools/call":
            return response
        result = response.get("result")
        if not isinstance(result, dict):
            return response
        if request.get("params", {}).get("name") == "server_info" and isinstance(result.get("structuredContent"), dict):
            structured = dict(result["structuredContent"])
            structured["network_listener"] = True
            structured["shared_host"] = self.describe()
            structured["mcp_concurrency"] = {
                **structured.get("mcp_concurrency", {}),
                "control_workers": sum(e.control_workers for e in self.endpoints.values()),
                "data_workers": sum(e.data_workers for e in self.endpoints.values()),
                "control_max_inflight": sum(e.control_workers for e in self.endpoints.values()),
                "data_max_inflight": sum(e.data_workers for e in self.endpoints.values()),
                "stdout_serialized": False,
                "request_scheduling": "separate ingress pools; no execution backlog",
            }
            result = {**result, **success_result(structured)}
        if ingress == "gateway":
            result = text_compatible_tool_result(result)
        return {**response, "result": result}

    def write_credentials(self, path: Path | None = None) -> Path:
        """Write only under local user control; never log the credential payload.

        chmod restricts POSIX permissions. Windows relies on the user's profile
        directory ACL; chmod is not represented as a Windows ACL hardening step.
        """
        destination = path or user_config_root() / "shared-host" / "credentials.json"
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = {
            "schema": SHARED_CREDENTIALS_SCHEMA, "pid": os.getpid(),
            "endpoints": {name: endpoint.credentials() for name, endpoint in self.endpoints.items()},
        }
        fd, temporary = tempfile.mkstemp(prefix=".credentials-", dir=destination.parent)
        try:
            os.chmod(temporary, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(payload, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return destination

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        for endpoint in self.endpoints.values():
            endpoint.stop_admission()
        try:
            self.runtime.begin_shutdown()
        finally:
            try:
                for endpoint in self.endpoints.values():
                    endpoint.close()
            finally:
                self.runtime.close()
