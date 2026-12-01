"""Optional authenticated Gemini/HTTP sidecar for a persistent FolderBridge host.

This process owns no workspaces, plugin workers, Jobs, or write leases. Its only
backend is an already-running, separately authenticated loopback HTTP ingress.
It never launches FolderBridge or retries a tool call. Not deployed by import.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from dataclasses import dataclass, replace
from pathlib import Path
import time
import tomllib
from urllib.parse import urlsplit

import httpx2
import uvicorn
from fastmcp.server import create_proxy
from fastmcp.server.auth import RemoteAuthProvider
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.providers.proxy import ProxyClient
from fastmcp.server.middleware import Middleware as MCPMiddleware
from fastmcp.tools import ToolResult
from mcp.shared.exceptions import MCPError
from mcp.types import TextContent
from pydantic import AnyHttpUrl
from starlette.middleware import Middleware
from starlette.responses import JSONResponse


SUPPORTED_PROTOCOLS = frozenset({"2025-03-26", "2025-06-18", "2025-11-25"})
MAX_REQUEST_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class GatewayConfig:
    public_url: str
    issuer: str
    jwks_uri: str
    owner_subjects: tuple[str, ...]
    backend_url: str | None = None
    backend_token_env: str = "FOLDERBRIDGE_GATEWAY_BACKEND_TOKEN"
    required_scope: str = "folderbridge:access"
    algorithm: str = "RS256"
    port: int = 8766

    def __post_init__(self):
        for name in ("public_url", "issuer", "jwks_uri"):
            value = getattr(self, name)
            parts = urlsplit(value)
            if (parts.scheme != "https" or not parts.hostname or parts.username
                    or parts.password or parts.query or parts.fragment):
                raise ValueError(f"{name} must be an absolute HTTPS URL without credentials, query or fragment")
        public = urlsplit(self.public_url)
        if public.path != "/mcp/v1" or public.port not in (None, 443):
            raise ValueError("public_url must use HTTPS port 443 and /mcp/v1")
        if self.backend_url is not None:
            backend = urlsplit(self.backend_url)
            if (backend.scheme != "http" or backend.hostname != "127.0.0.1"
                    or not backend.port or backend.path != "/mcp" or backend.username
                    or backend.password or backend.query or backend.fragment):
                raise ValueError("backend_url must be http://127.0.0.1:<port>/mcp")
        if (not self.owner_subjects or any(not isinstance(x, str) or not x.strip() for x in self.owner_subjects)
                or any(x == "*" for x in self.owner_subjects)):
            raise ValueError("owner_subjects must contain explicit nonempty subject IDs")
        if not self.required_scope or any(x.isspace() for x in self.required_scope):
            raise ValueError("required_scope must be one nonempty OAuth scope")
        if self.algorithm not in ("RS256", "ES256", "Ed25519"):
            raise ValueError("use an explicitly selected asymmetric signing algorithm")
        if not self.backend_token_env.isidentifier() or not 1024 <= self.port <= 65535:
            raise ValueError("invalid backend_token_env or local port")

    @property
    def public_origin(self) -> str:
        parts = urlsplit(self.public_url)
        return f"{parts.scheme}://{parts.netloc}"

    @classmethod
    def load(cls, path: Path):
        with path.open("rb") as stream:
            data = tomllib.load(stream)["gateway"]
        data["owner_subjects"] = tuple(data.get("owner_subjects", ()))
        return cls(**data)


def _valid_backend_token(token):
    return (isinstance(token, str) and 32 <= len(token) <= 512 and token.isascii()
            and not any(x.isspace() for x in token))


def resolve_host_credentials(config: GatewayConfig, path: Path | None = None, *, environ=None):
    """Read the host-owned endpoint without printing or copying its secret."""
    values = os.environ if environ is None else environ
    override = values.get(config.backend_token_env)
    if override is not None:
        if config.backend_url is None or not _valid_backend_token(override):
            raise ValueError("backend token override requires an explicit backend_url and a valid 32..512 character token")
        return config, override
    if path is None:
        # Use the core's canonical per-user directory when installed alongside
        # FolderBridge. Never fall back to a workspace-relative secret file.
        from folderbridge_mcp.user_paths import user_config_root
        path = user_config_root() / "shared-host" / "credentials.json"
    with path.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("host credentials file exceeds 64 KiB")
    try:
        document = json.loads(raw)
        if not isinstance(document, dict) or type(document.get("schema")) is not int or document["schema"] != 1:
            raise ValueError("unsupported host credentials schema")
        endpoint = document["endpoints"]["gateway"]
        url = endpoint["url"]
        token = endpoint["bearer_token"]
    except (KeyError, TypeError, json.JSONDecodeError):
        raise ValueError("host credentials must contain endpoints.gateway.url and bearer_token") from None
    if not isinstance(url, str) or not _valid_backend_token(token):
        raise ValueError("host gateway credentials are invalid")
    return replace(config, backend_url=url), token


class OwnerJWTVerifier(JWTVerifier):
    """Library signature/iss/aud/scope checks, followed by local owner policy."""

    def __init__(self, *, owner_subjects: tuple[str, ...], **kwargs):
        if not owner_subjects:
            raise ValueError("owner subject allowlist is required")
        self.owner_subjects = frozenset(owner_subjects)
        super().__init__(**kwargs)

    async def verify_token(self, token):
        verified = await super().verify_token(token)
        if verified is None or verified.subject not in self.owner_subjects:
            return None
        # JWTVerifier permits an absent exp for generic JWT use. Public access
        # tokens for this filesystem gateway must have an explicit expiry.
        expiry = verified.claims.get("exp")
        if (isinstance(expiry, bool) or not isinstance(expiry, (int, float))
                or not math.isfinite(expiry) or expiry <= time.time()):
            return None
        return verified


class HostOutcomeMiddleware(MCPMiddleware):
    """Keep host receipt/retry semantics through FastMCP's ToolError wrapping."""

    async def on_call_tool(self, context, call_next):
        try:
            return await call_next(context)
        except Exception as exc:
            # FastMCP wraps upstream MCPErrors as ToolErrors, retaining their
            # cause but dropping error.data on the wire. Preserve that data.
            cause = exc
            seen = set()
            original = None
            while cause is not None and id(cause) not in seen:
                seen.add(id(cause))
                if isinstance(cause, MCPError):
                    original = cause.error
                    break
                cause = cause.__cause__
            if original is not None and original.code in (-32001, -32026, -32027):
                error = {"code": original.code, "message": original.message,
                         "details": original.data}
            else:
                # A lost HTTP response cannot prove whether a mutation ran.
                # In particular, suppress the framework's generic 'please retry'.
                error = {"code": "HOST_OUTCOME_UNKNOWN",
                         "message": "The host response was not confirmed. Inspect existing jobs/files before repeating a mutation.",
                         "details": {"outcome": "unknown", "retry_safe": False}}
            payload = {"ok": False, "error": error}
            return ToolResult(
                content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")))],
                structured_content=payload, is_error=True,
            )


class LegacyProfileLimits:
    """Bound request upload and restrict this endpoint to the Gemini profile."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") != "/mcp/v1":
            return await self.app(scope, receive, send)
        # FastMCP's auth middleware runs before this middleware. Let its
        # protected route reject anonymous/invalid credentials before any
        # body is consumed, preserving the SDK's RFC 9728 challenge.
        user = scope.get("user")
        if user is None or not user.is_authenticated:
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", ()))
        version = headers.get(b"mcp-protocol-version")
        if version and version.decode("ascii", "replace") not in SUPPORTED_PROTOCOLS:
            return await JSONResponse({"error": "Unsupported MCP protocol version"}, status_code=400)(scope, receive, send)
        if scope.get("method") != "POST":
            return await self.app(scope, receive, send)
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                size = int(content_length)
            except ValueError:
                size = -1
            if size < 0 or size > MAX_REQUEST_BYTES:
                return await JSONResponse({"error": "Invalid or oversized request body"}, status_code=413)(scope, receive, send)
        chunks = []
        size = 0
        try:
            async with asyncio.timeout(5):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    size += len(chunk)
                    if size > MAX_REQUEST_BYTES:
                        return await JSONResponse({"error": "Request body too large"}, status_code=413)(scope, receive, send)
                    chunks.append(chunk)
                    if not message.get("more_body", False):
                        break
        except TimeoutError:
            return await JSONResponse({"error": "Request upload timed out"}, status_code=408)(scope, receive, send)
        body = b"".join(chunks)
        sent = False

        async def replay_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return await self.app(scope, replay_receive, send)


def _loopback_http_client(*, headers=None, auth=None, **_):
    # Do not inherit desktop HTTP_PROXY/HTTPS_PROXY for an internal credential.
    # No redirect can move the backend bearer to another service.
    return httpx2.AsyncClient(
        headers=headers, auth=auth, trust_env=False, follow_redirects=False,
        timeout=httpx2.Timeout(connect=2, read=75, write=5, pool=2),
        limits=httpx2.Limits(max_connections=8, max_keepalive_connections=4),
    )


def build_gateway(config: GatewayConfig, backend_token: str):
    if config.backend_url is None or not _valid_backend_token(backend_token):
        raise ValueError("resolved loopback host endpoint and a separate 32..512 character backend bearer are required")
    verifier = OwnerJWTVerifier(
        owner_subjects=config.owner_subjects,
        jwks_uri=config.jwks_uri,
        issuer=config.issuer,
        audience=config.public_url,
        algorithm=config.algorithm,
        required_scopes=[config.required_scope],
        ssrf_safe=True,
    )
    auth = RemoteAuthProvider(
        token_verifier=verifier,
        authorization_servers=[AnyHttpUrl(config.issuer)],
        base_url=config.public_origin,
        required_scopes=[config.required_scope],
        scopes_supported=[config.required_scope],
        resource_name="FolderBridge",
    )
    backend = ProxyClient(
        StreamableHttpTransport(
            config.backend_url,
            headers={"Authorization": f"Bearer {backend_token}"},
            httpx_client_factory=_loopback_http_client,
        ),
        mode="legacy", forward_incoming_headers=False, timeout=70, init_timeout=5,
    )
    # These are fresh *HTTP sessions*, never new FolderBridge processes. Host
    # Jobs/leases persist across their closure. Do not switch this to a Path or
    # stdio command. Use explicit backend errors, not an empty fallback catalog.
    # Leave instructions unset so FastMCP forwards the complete host guidance,
    # including workspace permissions and the Skill Engine routing index.
    proxy = create_proxy(
        backend, name="FolderBridge", auth=auth,
        provider_error_strategy="raise", tasks=False,
        middleware=[HostOutcomeMiddleware()],
    )
    app = proxy.http_app(
        path="/mcp/v1", json_response=True, stateless_http=True,
        middleware=[Middleware(LegacyProfileLimits)],
        host_origin_protection=True,
        allowed_hosts=[urlsplit(config.public_url).hostname],
        allowed_origins=[config.public_origin],
    )
    return app, verifier


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--host-credentials", type=Path,
                        help="host-created credentials file; defaults to the canonical FolderBridge user config directory")
    args = parser.parse_args()
    config = GatewayConfig.load(args.config)
    from folderbridge_mcp.user_paths import clear_internal_config_root_environment
    clear_internal_config_root_environment()
    config, token = resolve_host_credentials(config, args.host_credentials)
    app, _ = build_gateway(config, token)
    uvicorn.run(
        app, host="127.0.0.1", port=config.port,
        proxy_headers=False, access_log=False, limit_concurrency=24,
        timeout_keep_alive=5, timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
