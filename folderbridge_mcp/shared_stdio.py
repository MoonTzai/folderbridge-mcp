"""A stdio-only adapter for the separately owned shared FolderBridge host.

The relay owns its pipes and HTTP connections, never the host or its jobs. Each
RPC uses a fresh loopback connection and freshly read per-user credentials, so
host restarts/token rotation do not require putting secrets into a client
profile. No proxy, redirect, reconnect, or request replay is performed.
"""
from __future__ import annotations

import http.client
import json
import math
from pathlib import Path
import re
import socket
import threading
import time
from typing import Any

from . import __version__
from .flight_recorder import FlightRecorder
from .mcp import McpRequestScheduler, McpServer, _rpc_error
from .shared_protocol import (
    MAX_SHARED_REQUEST_BYTES,
    MAX_SHARED_RESPONSE_BYTES,
    SHARED_CREDENTIALS_SCHEMA,
)
from .user_paths import user_config_root


MAX_RELAY_CREDENTIALS_BYTES = 16 * 1024
SHARED_RELAY_TIMEOUT_SECONDS = 65.0
SHARED_RELAY_ERROR_CODE = -32025
_LOOPBACK_MCP_URL = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/mcp\Z")
_BEARER_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*\Z")


class RelayConfigurationError(ValueError):
    """A pre-submission error; messages never contain credential contents."""


class _ExchangeError(RuntimeError):
    pass


class _RelayRuntime:
    identity = {"name": "folderbridge-stdio-relay", "version": __version__}
    instructions = ""

    def begin_shutdown(self) -> None:
        pass

    def close(self) -> None:
        pass


def _reject_constant(value: str) -> None:
    raise ValueError("non-standard JSON constant")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _strict_json(data: bytes) -> Any:
    return json.loads(data.decode("utf-8"), parse_constant=_reject_constant, object_pairs_hook=_unique_object)


class SharedStdioRelay(McpServer):
    """Forward standard MCP envelopes without creating a second ToolRuntime."""

    def __init__(
        self,
        *,
        state_root: Path | None = None,
        endpoint: str = "openai",
        timeout_seconds: float = SHARED_RELAY_TIMEOUT_SECONDS,
        flight_recorder: FlightRecorder | None = None,
    ) -> None:
        if endpoint not in {"openai", "gateway"}:
            raise ValueError("relay endpoint must be openai or gateway")
        if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("relay timeout must be finite and positive")
        self._state_root = user_config_root() if state_root is None else user_config_root(test_root=Path(state_root))
        self._endpoint = endpoint
        self._timeout_seconds = float(timeout_seconds)
        recorder = flight_recorder if flight_recorder is not None else FlightRecorder("mcp", root=self._state_root)
        super().__init__(_RelayRuntime(), flight_recorder=recorder)

    def _create_scheduler(self) -> McpRequestScheduler:
        # The shared host owns execution capacity. Do not add a second queue of
        # 65-second network waits in this transport adapter. Capacity exhaustion
        # is rejected before forwarding, with separate control headroom.
        return McpRequestScheduler(
            self.dispatch,
            control_workers=2,
            control_max_inflight=2,
            data_workers=3,
            data_max_inflight=3,
        )

    def _load_endpoint(self) -> tuple[int, str]:
        path = self._state_root / "shared-host" / "credentials.json"
        try:
            with path.open("rb") as handle:
                encoded = handle.read(MAX_RELAY_CREDENTIALS_BYTES + 1)
            if len(encoded) > MAX_RELAY_CREDENTIALS_BYTES:
                raise ValueError("credentials exceed size limit")
            value = _strict_json(encoded)
            if not isinstance(value, dict) or type(value.get("schema")) is not int or value["schema"] != SHARED_CREDENTIALS_SCHEMA:
                raise ValueError("unsupported credentials schema")
            endpoints = value.get("endpoints")
            selected = endpoints.get(self._endpoint) if isinstance(endpoints, dict) else None
            if not isinstance(selected, dict):
                raise ValueError("configured endpoint is missing")
            url = selected.get("url")
            token = selected.get("bearer_token")
            match = _LOOPBACK_MCP_URL.fullmatch(url) if isinstance(url, str) else None
            if match is None:
                raise ValueError("endpoint must be an exact loopback MCP URL")
            port = int(match.group(1))
            if not 1 <= port <= 65535:
                raise ValueError("endpoint port is outside range")
            if not isinstance(token, str) or not 32 <= len(token) <= 512 or _BEARER_TOKEN.fullmatch(token) is None:
                raise ValueError("invalid endpoint bearer token")
            return port, token
        except (OSError, UnicodeError, ValueError, TypeError, RecursionError) as exc:
            raise RelayConfigurationError("Shared host credentials are missing or invalid") from exc

    def _failure(self, request: dict[str, Any], *, reason: str, submitted: bool) -> dict[str, Any] | None:
        status = "unconfirmed" if submitted else "not_submitted"
        self._record(
            "mcp.relay_failed",
            severity="error",
            request_id=request.get("id"),
            method=request.get("method"),
            endpoint=self._endpoint,
            reason=reason,
            execution_status=status,
            automatic_retry=False,
        )
        if "id" not in request:
            return None
        message = "Shared host request outcome could not be confirmed" if submitted else "Shared host request was not submitted"
        next_action = (
            "Inspect extension job_list/job_status, run_task list/status, or file_info/workspace before repeating a mutation."
            if submitted else "Check that the shared host is running and its local credentials are current."
        )
        return _rpc_error(request.get("id"), SHARED_RELAY_ERROR_CODE, message, {
            "code": "SHARED_HOST_RESULT_UNCONFIRMED" if submitted else "SHARED_HOST_NOT_SUBMITTED",
            "reason": reason,
            "execution_status": status,
            "automatic_retry": False,
            "next_action": next_action,
        })

    def dispatch(self, request: Any) -> dict[str, Any] | None:
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return _rpc_error(None, -32600, "Invalid Request")
        request_id = request.get("id")
        notification = "id" not in request
        if not notification and not (
            request_id is None or isinstance(request_id, str) or (isinstance(request_id, int) and not isinstance(request_id, bool))
        ):
            return _rpc_error(None, -32600, "Invalid Request: id must be string, integer, or null")
        method = request.get("method")
        if not isinstance(method, str) or not isinstance(request.get("params", {}), dict):
            return None if notification else _rpc_error(request_id, -32600, "Invalid Request")
        if notification and method not in {"notifications/initialized", "notifications/cancelled"}:
            return None
        if not notification and method == "tools/call" and request_id is None:
            return _rpc_error(None, -32600, "tools/call requires a non-null request id")
        try:
            encoded = json.dumps(request, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return self._failure(request, reason="invalid_request_json", submitted=False)
        if len(encoded) > MAX_SHARED_REQUEST_BYTES:
            return self._failure(request, reason="request_exceeds_limit", submitted=False)
        try:
            port, token = self._load_endpoint()
        except RelayConfigurationError:
            return self._failure(request, reason="credentials_unavailable", submitted=False)

        try:
            status, content_type, body = self._post(port, token, encoded)
            if notification:
                if status in {202, 204} and not body:
                    return None
                raise _ExchangeError("invalid_notification_response")
            if status != 200:
                raise _ExchangeError("unexpected_http_status")
            if content_type != "application/json":
                raise _ExchangeError("invalid_response_content_type")
            response = _strict_json(body)
            if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
                raise _ExchangeError("invalid_rpc_response")
            if "id" not in response or type(response["id"]) is not type(request_id) or response["id"] != request_id:
                raise _ExchangeError("response_id_mismatch")
            if ("result" in response) == ("error" in response):
                raise _ExchangeError("invalid_rpc_response")
            if "error" in response:
                error = response["error"]
                if not isinstance(error, dict) or type(error.get("code")) is not int or not isinstance(error.get("message"), str):
                    raise _ExchangeError("invalid_rpc_response")
            return response
        except _ExchangeError as exc:
            return self._failure(request, reason=str(exc), submitted=True)
        except (OSError, http.client.HTTPException, UnicodeError, ValueError, TypeError, RecursionError):
            # Even a timeout or malformed reply can occur after a mutation was
            # accepted. Do not turn transport uncertainty into an implicit retry.
            return self._failure(request, reason="transport_or_response_unconfirmed", submitted=True)

    def _post(self, port: int, token: str, body: bytes) -> tuple[int, str, bytes]:
        deadline = time.monotonic() + self._timeout_seconds
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=self._timeout_seconds)
        response: http.client.HTTPResponse | None = None
        watchdog: threading.Timer | None = None
        expired = threading.Event()
        try:
            connection.connect()
            connected_socket = connection.sock
            if connected_socket is None:
                raise _ExchangeError("connection_unavailable")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _ExchangeError("network_deadline_exceeded")

            def expire() -> None:
                expired.set()
                try:
                    # shutdown interrupts socket I/O without acquiring a
                    # BufferedReader/Writer lock from this watchdog thread.
                    connected_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            watchdog = threading.Timer(remaining, expire)
            watchdog.daemon = True
            watchdog.start()
            connection.request("POST", "/mcp", body=body, headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
                "Connection": "close",
            })
            response = connection.getresponse()
            lengths = response.headers.get_all("Content-Length", [])
            if len(lengths) > 1:
                raise _ExchangeError("invalid_response_length")
            if lengths:
                try:
                    declared = int(lengths[0], 10)
                except ValueError as exc:
                    raise _ExchangeError("invalid_response_length") from exc
                if declared < 0 or declared > MAX_SHARED_RESPONSE_BYTES:
                    raise _ExchangeError("response_exceeds_limit")
            content_encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
            if content_encoding != "identity":
                raise _ExchangeError("unsupported_response_encoding")
            encoded = response.read(MAX_SHARED_RESPONSE_BYTES + 1)
            if expired.is_set() or time.monotonic() > deadline:
                raise _ExchangeError("network_deadline_exceeded")
            if len(encoded) > MAX_SHARED_RESPONSE_BYTES:
                raise _ExchangeError("response_exceeds_limit")
            if lengths and len(encoded) != declared:
                raise _ExchangeError("incomplete_response")
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            return response.status, content_type, encoded
        except (OSError, http.client.HTTPException) as exc:
            if expired.is_set():
                raise _ExchangeError("network_deadline_exceeded") from exc
            raise
        finally:
            if watchdog is not None:
                watchdog.cancel()
            if response is not None:
                response.close()
            connection.close()
