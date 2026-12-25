"""Pure-Python stdlib Streamable HTTP MCP transport server for jlceda."""

from __future__ import annotations

import ipaddress
import json
import secrets
import ssl
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jlceda.core.errors import ValidationError
from jlceda.mcp_auth import (
    ApiKeyStore,
    AuditLogger,
    JlcEdaAuthUser,
    SlidingWindowRateLimiter,
    enforce_workspace_sandbox,
    is_tool_visible_for_user,
    matches_host_pattern,
    normalize_host_pattern,
    normalize_origin,
    required_scope_for_tool,
)
from jlceda.mcp_server import SUPPORTED_PROTOCOL_VERSIONS, JlcEdaMcpServer

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8766
_DEFAULT_PATH = "/mcp"
_MAX_BODY_BYTES = 50 * 1024 * 1024
_MAX_TERMINATED_SESSIONS = 10_000


def _is_loopback_host(host: str) -> bool:
    clean = host.strip()
    if not clean:
        return False
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    clean = clean.split("%", 1)[0]
    if clean.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def _is_loopback_origin(origin: str) -> bool:
    parsed = urlsplit(origin.strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    hostname = parsed.hostname
    if not hostname:
        return False
    return _is_loopback_host(hostname)


def _normalize_path(path: str) -> str:
    if not isinstance(path, str) or not path.strip():
        raise ValidationError("path must be a non-empty string")
    clean = path.strip()
    if any(ch in clean for ch in ("?", "#")) or any(ch.isspace() for ch in clean):
        raise ValidationError(f"path must not contain whitespace, query, or fragment: {path!r}")
    if not clean.startswith("/"):
        clean = f"/{clean}"
    if len(clean) > 1:
        clean = clean.rstrip("/")
    if clean == "/health":
        raise ValidationError("path cannot be '/health' as it is reserved for health checks")
    return clean


def _format_url_host(host: str) -> str:
    clean = host.strip()
    if ":" in clean and not (clean.startswith("[") and clean.endswith("]")):
        return f"[{clean}]"
    return clean


def _parse_media_type(header_value: str | None) -> str:
    if not header_value:
        return ""
    return header_value.split(";", 1)[0].strip().lower()


def _parse_accept(header_value: str | None) -> set[str]:
    if not header_value:
        return set()
    items: set[str] = set()
    for part in header_value.split(","):
        media = part.split(";", 1)[0].strip().lower()
        if media:
            items.add(media)
    return items


class _McpThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError)):
            return None
        super().handle_error(request, client_address)


class JlcEdaHttpMcpServer:
    """Thread-safe pure-Python Streamable HTTP MCP transport wrapping ``JlcEdaMcpServer``.

    Endpoints:
        - ``GET /health``: unauthenticated liveness & capability probe (never exposes tokens).
        - ``OPTIONS <path>``: CORS preflight returning ``204 No Content``.
        - ``POST <path>``: JSON-RPC 2.0 request/batch/notification handler with optional
          ``Mcp-Session-Id`` session tracking and SSE or JSON response formatting.
        - ``GET <path>``: Server-Sent Events (SSE) stream when ``Accept: text/event-stream``.
        - ``DELETE <path>``: Terminates an active ``Mcp-Session-Id`` session (``204 No Content``).
    """

    def __init__(
        self,
        mcp_server: JlcEdaMcpServer,
        host: str = _DEFAULT_HOST,
        port: int = _DEFAULT_PORT,
        *,
        path: str = _DEFAULT_PATH,
        auth_token: str | None = None,
        require_auth: bool = True,
        allow_remote: bool = False,
        max_body_bytes: int = _MAX_BODY_BYTES,
        auth_store: ApiKeyStore | None = None,
        allowed_origins: Sequence[str] | None = None,
        allowed_hosts: Sequence[str] | None = None,
        rate_limit_rpm: int | None = None,
        audit_log_path: Path | str | None = None,
        audit_sink: Callable[[dict[str, Any]], None] | None = None,
        tls_certfile: Path | str | None = None,
        tls_keyfile: Path | str | None = None,
        trust_proxy_headers: bool = False,
    ) -> None:
        if mcp_server is None or not callable(getattr(mcp_server, "handle_message", None)):
            raise ValidationError("mcp_server must be a JlcEdaMcpServer instance")
        if not isinstance(host, str) or not host.strip():
            raise ValidationError("host must be a non-empty string")
        if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
            raise ValidationError(f"port must be an integer in [0, 65535], got {port!r}")
        if (
            isinstance(max_body_bytes, bool)
            or not isinstance(max_body_bytes, int)
            or max_body_bytes <= 0
        ):
            raise ValidationError(
                f"max_body_bytes must be a positive integer, got {max_body_bytes!r}"
            )
        if not isinstance(require_auth, bool):
            raise ValidationError("require_auth must be a bool")
        if not isinstance(allow_remote, bool):
            raise ValidationError("allow_remote must be a bool")
        if not isinstance(trust_proxy_headers, bool):
            raise ValidationError("trust_proxy_headers must be a bool")
        if auth_store is not None and not require_auth:
            raise ValidationError("Cannot disable require_auth when auth_store is configured")
        if auth_store is not None and auth_token is not None:
            raise ValidationError("Specify either auth_store or auth_token, not both")
        if allow_remote and not require_auth:
            raise ValidationError("Refusing to disable authentication when allow_remote=True")
        clean_host = host.strip()
        if not allow_remote and not _is_loopback_host(clean_host):
            raise ValidationError(
                f"Refusing to bind non-loopback host {host!r} without allow_remote=True"
            )
        if auth_token is not None:
            if not isinstance(auth_token, str) or not auth_token.strip():
                raise ValidationError("auth_token must not be empty or whitespace")
        if rate_limit_rpm is not None:
            if (
                isinstance(rate_limit_rpm, bool)
                or not isinstance(rate_limit_rpm, int)
                or rate_limit_rpm <= 0
            ):
                raise ValidationError(
                    f"rate_limit_rpm must be a positive integer, got {rate_limit_rpm!r}"
                )
        if (tls_certfile is None) != (tls_keyfile is None):
            raise ValidationError("tls_certfile and tls_keyfile must be provided together")
        self._tls_certfile: Path | None = None
        self._tls_keyfile: Path | None = None
        if tls_certfile is not None and tls_keyfile is not None:
            cert_path = Path(tls_certfile)
            key_path = Path(tls_keyfile)
            if not cert_path.is_file():
                raise ValidationError(f"tls_certfile does not exist: {cert_path}")
            if not key_path.is_file():
                raise ValidationError(f"tls_keyfile does not exist: {key_path}")
            self._tls_certfile = cert_path
            self._tls_keyfile = key_path

        self._allowed_origins: frozenset[str] | None = None
        if allowed_origins is not None:
            self._allowed_origins = frozenset(normalize_origin(o) for o in allowed_origins)

        self._allowed_hosts: frozenset[str] | None = None
        if allowed_hosts is not None:
            if not allowed_hosts:
                raise ValidationError("allowed_hosts must not be empty when specified")
            self._allowed_hosts = frozenset(normalize_host_pattern(h) for h in allowed_hosts)

        self._mcp_server = mcp_server
        self._host = clean_host
        self._requested_port = port
        self._path = _normalize_path(path)
        self._require_auth = require_auth
        self._allow_remote = allow_remote
        self._max_body_bytes = max_body_bytes
        self._rate_limit_rpm = rate_limit_rpm
        self._trust_proxy_headers = trust_proxy_headers
        self._rate_limiter = SlidingWindowRateLimiter()
        self._audit = AuditLogger(log_path=audit_log_path, sink=audit_sink)

        if auth_store is not None:
            self._auth_mode = "multi_user"
            self._auth_token: str | None = None
            self._auth_store: ApiKeyStore | None = auth_store
        elif require_auth:
            self._auth_mode = "single_token"
            self._auth_token = (
                auth_token if auth_token is not None else secrets.token_urlsafe(32)
            )
            self._auth_store = ApiKeyStore.single_token(self._auth_token)
        else:
            self._auth_mode = "none"
            self._auth_token = None
            self._auth_store = None

        self._lifecycle_lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

        self._sessions_lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._terminated_sessions: set[str] = set()
        self._terminated_order: deque[str] = deque()

        self._tenant_servers_lock = threading.Lock()
        self._tenant_servers: dict[str, JlcEdaMcpServer] = {}

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self._requested_port

    @property
    def path(self) -> str:
        return self._path

    @property
    def tls_enabled(self) -> bool:
        return self._tls_certfile is not None and self._tls_keyfile is not None

    @property
    def url(self) -> str:
        scheme = "https" if self.tls_enabled else "http"
        return f"{scheme}://{_format_url_host(self._host)}:{self.port}"

    @property
    def mcp_url(self) -> str:
        return f"{self.url}{self._path}"

    @property
    def auth_token(self) -> str | None:
        return self._auth_token

    @property
    def auth_mode(self) -> str:
        return self._auth_mode

    @property
    def require_auth(self) -> bool:
        return self._require_auth

    @property
    def allow_remote(self) -> bool:
        return self._allow_remote

    @property
    def allowed_origins(self) -> frozenset[str] | None:
        return self._allowed_origins

    @property
    def allowed_hosts(self) -> frozenset[str] | None:
        return self._allowed_hosts

    @property
    def rate_limit_rpm(self) -> int | None:
        return self._rate_limit_rpm

    @property
    def max_body_bytes(self) -> int:
        return self._max_body_bytes

    @property
    def is_running(self) -> bool:
        return self._server is not None and self._thread is not None and self._thread.is_alive()

    def _get_mcp_server_for_user(self, user: JlcEdaAuthUser | None) -> JlcEdaMcpServer:
        if user is None or user.workspace_root is None:
            return self._mcp_server
        with self._tenant_servers_lock:
            existing = self._tenant_servers.get(user.user_id)
            if existing is not None:
                return existing
            bridge_url = getattr(self._mcp_server, "_bridge_url", "http://127.0.0.1:8765")
            bridge_token = getattr(self._mcp_server, "_token", None)
            online_client = getattr(self._mcp_server, "_online_client", None)
            tenant_custom_parts = user.workspace_root / ".jlceda" / "custom_parts.json"
            server = JlcEdaMcpServer(
                bridge_url=bridge_url,
                token=bridge_token,
                custom_parts_path=tenant_custom_parts,
                online_client=online_client,
            )
            self._tenant_servers[user.user_id] = server
            return server

    def _create_session(
        self,
        *,
        protocol_version: str | None = None,
        user: JlcEdaAuthUser | None = None,
    ) -> str:
        sid = str(uuid.uuid4())
        with self._sessions_lock:
            self._sessions[sid] = {
                "created_at": time.time(),
                "protocol_version": protocol_version,
                "user_id": user.user_id if user is not None else None,
                "key_id": user.key_id if user is not None else None,
            }
        return sid

    def _lookup_session(self, sid: str) -> dict[str, Any] | None:
        if not sid:
            return None
        with self._sessions_lock:
            session = self._sessions.get(sid)
            return dict(session) if session is not None else None

    def _terminate_session(self, sid: str) -> bool:
        if not sid:
            return False
        with self._sessions_lock:
            if sid not in self._sessions:
                return False
            del self._sessions[sid]
            if sid not in self._terminated_sessions:
                if len(self._terminated_order) >= _MAX_TERMINATED_SESSIONS:
                    oldest = self._terminated_order.popleft()
                    self._terminated_sessions.discard(oldest)
                self._terminated_sessions.add(sid)
                self._terminated_order.append(sid)
            return True

    def _origin_is_allowed(self, origin: str) -> bool:
        if self._allowed_origins is not None:
            try:
                return normalize_origin(origin) in self._allowed_origins
            except ValidationError:
                return False
        if self._allow_remote:
            return True
        return _is_loopback_origin(origin)

    def _cors_origin_to_echo(self, origin: str | None) -> str | None:
        if not origin:
            if self._allowed_origins is None:
                return "*"
            return None
        if self._allowed_origins is not None:
            try:
                normalized = normalize_origin(origin)
            except ValidationError:
                return None
            return origin.strip() if normalized in self._allowed_origins else None
        # Even in allow_remote mode, never blindly reflect arbitrary browser origins.
        return origin.strip() if _is_loopback_origin(origin) else None

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _ = (format, args)
                return None

            def _client_ip(self) -> str:
                if owner._trust_proxy_headers:
                    forwarded = self.headers.get("X-Forwarded-For", "").strip()
                    if forwarded:
                        first = forwarded.split(",", 1)[0].strip()
                        try:
                            ipaddress.ip_address(first)
                            return first
                        except ValueError:
                            return str(self.client_address[0])
                return str(self.client_address[0])

            def _send_cors_headers(self) -> None:
                origin = self.headers.get("Origin")
                allow_val = owner._cors_origin_to_echo(origin)
                if allow_val is not None:
                    self.send_header("Access-Control-Allow-Origin", allow_val)
                    if allow_val != "*":
                        self.send_header("Vary", "Origin")
                elif origin:
                    self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
                self.send_header(
                    "Access-Control-Allow-Headers",
                    "Content-Type, Authorization, Mcp-Session-Id, MCP-Protocol-Version, Last-Event-ID",
                )
                self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")

            def _send_security_headers(self, *, is_sse: bool = False) -> None:
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                if not is_sse:
                    self.send_header("Cache-Control", "no-store")

            def _write_body(self, data: bytes) -> None:
                if not data:
                    return
                try:
                    self.wfile.write(data)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

            def _send_raw_response(
                self,
                status: int,
                body: bytes,
                *,
                content_type: str | None = None,
                extra_headers: dict[str, str] | None = None,
                close: bool = False,
                is_sse: bool = False,
            ) -> None:
                should_close = close or status >= 400 or bool(getattr(self, "close_connection", False))
                if should_close:
                    self.close_connection = True
                try:
                    self.send_response(status)
                    if content_type is not None:
                        self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    if should_close:
                        self.send_header("Connection", "close")
                    self._send_security_headers(is_sse=is_sse)
                    self._send_cors_headers()
                    if extra_headers:
                        for key, val in extra_headers.items():
                            self.send_header(key, val)
                    self.end_headers()
                    self._write_body(body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

            def _send_json(
                self,
                status: int,
                payload: Any,
                *,
                extra_headers: dict[str, str] | None = None,
                close: bool = False,
            ) -> None:
                encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
                self._send_raw_response(
                    status,
                    encoded,
                    content_type="application/json; charset=utf-8",
                    extra_headers=extra_headers,
                    close=close,
                )

            def _send_sse_message(
                self,
                payload: Any,
                *,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                encoded_json = json.dumps(payload, ensure_ascii=False, allow_nan=False)
                sse_bytes = f"event: message\ndata: {encoded_json}\n\n".encode("utf-8")
                headers = {"Cache-Control": "no-cache"}
                if extra_headers:
                    headers.update(extra_headers)
                self._send_raw_response(
                    200,
                    sse_bytes,
                    content_type="text/event-stream; charset=utf-8",
                    extra_headers=headers,
                    is_sse=True,
                )

            def _send_empty(
                self,
                status: int,
                *,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                self._send_raw_response(status, b"", extra_headers=extra_headers)

            def _drain_unread_body(self) -> None:
                # Closing with unread POST bytes can reset the socket on Windows and
                # hide the HTTP status. Discard bytes without parsing or dispatching them.
                try:
                    raw_len = self.headers.get("Content-Length")
                    if raw_len is None:
                        return
                    remaining = min(max(0, int(raw_len)), owner._max_body_bytes)
                    deadline = time.monotonic() + 0.25
                    while remaining > 0:
                        timeout = deadline - time.monotonic()
                        if timeout <= 0:
                            break
                        self.connection.settimeout(timeout)
                        chunk = self.rfile.read1(min(remaining, 65536))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                except (ValueError, OSError):
                    return

            def _reject_request(
                self,
                status: int,
                code: int,
                message: str,
                *,
                extra_headers: dict[str, str] | None = None,
                drain_body: bool = False,
            ) -> None:
                self._send_json(
                    status,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}},
                    extra_headers=extra_headers,
                    close=True,
                )
                if drain_body:
                    self._drain_unread_body()

            def _check_host(self, *, drain_body: bool = False) -> bool:
                if owner._allowed_hosts is None:
                    return True
                host_header = self.headers.get("Host", "")
                if matches_host_pattern(host_header, owner._allowed_hosts):
                    return True
                owner._audit.record(
                    "host_rejected",
                    status=403,
                    outcome="denied",
                    client_ip=self._client_ip(),
                    error_code=-32003,
                    reason="disallowed_host",
                )
                self._reject_request(
                    403,
                    -32003,
                    "Forbidden: Host header rejected",
                    drain_body=drain_body,
                )
                return False

            def _check_origin(self, *, drain_body: bool = False) -> bool:
                origin = self.headers.get("Origin")
                if origin is None:
                    return True
                if owner._origin_is_allowed(origin):
                    return True
                owner._audit.record(
                    "origin_rejected",
                    status=403,
                    outcome="denied",
                    client_ip=self._client_ip(),
                    error_code=-32003,
                    reason="disallowed_origin",
                )
                msg = (
                    "Forbidden: Origin not in allowed_origins"
                    if owner._allowed_origins is not None
                    else "Forbidden: non-loopback Origin rejected"
                )
                self._reject_request(403, -32003, msg, drain_body=drain_body)
                return False

            def _authenticate(self, *, drain_body: bool = False) -> tuple[bool, JlcEdaAuthUser | None]:
                if owner._auth_store is None:
                    return True, None
                auth_header = self.headers.get("Authorization", "").strip()
                supplied = ""
                parts = auth_header.split(None, 1)
                if len(parts) == 2 and parts[0].lower() == "bearer":
                    supplied = parts[1].strip()
                user, reason = owner._auth_store.authenticate(supplied)
                if user is None:
                    owner._audit.record(
                        "auth_failed",
                        status=401,
                        outcome="denied",
                        client_ip=self._client_ip(),
                        error_code=-32001,
                        reason=reason,
                    )
                    self._reject_request(
                        401,
                        -32001,
                        "Unauthorized",
                        extra_headers={"WWW-Authenticate": 'Bearer realm="jlceda-mcp"'},
                        drain_body=drain_body,
                    )
                    return False, None
                return True, user

            def _check_rate_limit(
                self,
                user: JlcEdaAuthUser | None,
                *,
                drain_body: bool = False,
            ) -> bool:
                effective_limit = (
                    user.rate_limit_rpm
                    if (user is not None and user.rate_limit_rpm is not None)
                    else owner._rate_limit_rpm
                )
                if effective_limit is None:
                    return True
                bucket_key = f"user:{user.user_id}" if user is not None else f"ip:{self._client_ip()}"
                allowed, retry_after = owner._rate_limiter.allow(bucket_key, effective_limit)
                if allowed:
                    return True
                owner._audit.record(
                    "rate_limited",
                    status=429,
                    outcome="denied",
                    client_ip=self._client_ip(),
                    user=user,
                    error_code=-32029,
                    reason=f"limit_rpm={effective_limit}",
                )
                self._reject_request(
                    429,
                    -32029,
                    "Too Many Requests: rate limit exceeded",
                    extra_headers={"Retry-After": str(retry_after)},
                    drain_body=drain_body,
                )
                return False

            def _check_session_access(
                self,
                sid: str,
                user: JlcEdaAuthUser | None,
                *,
                drain_body: bool = False,
            ) -> bool:
                session = owner._lookup_session(sid)
                if session is None:
                    self._reject_request(404, -32004, "Session not found", drain_body=drain_body)
                    return False
                session_owner = session.get("user_id")
                caller_id = user.user_id if user is not None else None
                if session_owner is not None and session_owner != caller_id:
                    owner._audit.record(
                        "session_hijack_denied",
                        status=403,
                        outcome="denied",
                        client_ip=self._client_ip(),
                        user=user,
                        session_id=sid,
                        error_code=-32003,
                        reason="owner_mismatch",
                    )
                    self._reject_request(
                        403,
                        -32003,
                        "Forbidden: session belongs to another user",
                        drain_body=drain_body,
                    )
                    return False
                return True

            def _read_chunked_body(self) -> bytes | None:
                chunks: list[bytes] = []
                total = 0
                while True:
                    size_line = self.rfile.readline(128)
                    if not size_line:
                        self._reject_request(400, -32700, "Malformed chunked body")
                        return None
                    size_str = size_line.split(b";", 1)[0].strip()
                    try:
                        chunk_size = int(size_str, 16)
                    except ValueError:
                        self._reject_request(400, -32700, "Invalid chunk size")
                        return None
                    if chunk_size < 0:
                        self._reject_request(400, -32700, "Negative chunk size")
                        return None
                    if chunk_size == 0:
                        while True:
                            trailer = self.rfile.readline(1024)
                            if trailer in (b"", b"\r\n", b"\n"):
                                break
                        return b"".join(chunks)
                    total += chunk_size
                    if total > owner._max_body_bytes:
                        self._reject_request(413, -32600, "Payload too large")
                        return None
                    data = self.rfile.read(chunk_size)
                    if len(data) != chunk_size:
                        self._reject_request(400, -32700, "Truncated chunked body")
                        return None
                    chunks.append(data)
                    crlf = self.rfile.read(2)
                    if crlf not in (b"\r\n", b"\n"):
                        self._reject_request(400, -32700, "Missing chunk CRLF")
                        return None

            def _read_utf8_body(self) -> str | None:
                transfer_enc = self.headers.get("Transfer-Encoding", "").lower()
                if "chunked" in transfer_enc:
                    raw_bytes = self._read_chunked_body()
                    if raw_bytes is None:
                        return None
                else:
                    raw_len = self.headers.get("Content-Length", "0")
                    try:
                        content_len = int(raw_len)
                    except ValueError:
                        self._reject_request(400, -32700, "Invalid Content-Length")
                        return None
                    if content_len < 0:
                        self._reject_request(400, -32700, "Negative Content-Length")
                        return None
                    if content_len > owner._max_body_bytes:
                        self._reject_request(413, -32600, "Payload too large", drain_body=True)
                        return None
                    raw_bytes = self.rfile.read(content_len) if content_len > 0 else b""
                    if len(raw_bytes) != content_len:
                        self._reject_request(400, -32700, "Truncated request body")
                        return None
                try:
                    return raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    self._reject_request(400, -32700, "Request body must be valid UTF-8")
                    return None

            def _request_path(self) -> str:
                raw = urlsplit(self.path).path
                if len(raw) > 1:
                    raw = raw.rstrip("/")
                return raw or "/"

            def _dispatch_message(
                self,
                msg: Any,
                user: JlcEdaAuthUser | None,
                *,
                session_id: str | None,
            ) -> tuple[dict[str, Any] | None, int]:
                started = time.monotonic()
                client_ip = self._client_ip()
                req_id = msg.get("id") if isinstance(msg, dict) else None
                rpc_method = msg.get("method") if isinstance(msg, dict) else None
                params = msg.get("params") if isinstance(msg, dict) and isinstance(msg.get("params"), dict) else {}

                tool_name: str | None = None
                arg_keys: list[str] | None = None
                dispatch_msg = msg

                if user is not None and isinstance(msg, dict) and "id" in msg:
                    if rpc_method in ("resources/list", "resources/read") and not user.has_scope("read"):
                        owner._audit.record(
                            "rpc_forbidden",
                            status=403,
                            outcome="denied",
                            client_ip=client_ip,
                            user=user,
                            method=str(rpc_method),
                            session_id=session_id,
                            error_code=-32003,
                            reason="missing_scope:read",
                        )
                        return {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32003, "message": "Forbidden: missing scope 'read'"},
                        }, 403

                    if rpc_method == "tools/call":
                        raw_tool = params.get("name")
                        raw_args = params.get("arguments", {})
                        if isinstance(raw_tool, str) and isinstance(raw_args, dict):
                            tool_name = raw_tool
                            arg_keys = list(raw_args.keys())
                            needed = required_scope_for_tool(raw_tool, raw_args)
                            if not user.has_scope(needed):
                                owner._audit.record(
                                    "tool_forbidden",
                                    status=403,
                                    outcome="denied",
                                    client_ip=client_ip,
                                    user=user,
                                    method=rpc_method,
                                    tool=tool_name,
                                    arg_keys=arg_keys,
                                    session_id=session_id,
                                    error_code=-32003,
                                    reason=f"missing_scope:{needed}",
                                )
                                return {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "error": {
                                        "code": -32003,
                                        "message": f"Forbidden: missing scope '{needed}' for tool '{tool_name}'",
                                    },
                                }, 403
                            if user.workspace_root is not None:
                                try:
                                    sandboxed_args = enforce_workspace_sandbox(
                                        user.workspace_root, raw_args
                                    )
                                except ValidationError as exc:
                                    owner._audit.record(
                                        "sandbox_denied",
                                        status=403,
                                        outcome="denied",
                                        client_ip=client_ip,
                                        user=user,
                                        method=rpc_method,
                                        tool=tool_name,
                                        arg_keys=arg_keys,
                                        session_id=session_id,
                                        error_code=-32003,
                                        reason=exc.code,
                                    )
                                    return {
                                        "jsonrpc": "2.0",
                                        "id": req_id,
                                        "error": {"code": -32003, "message": exc.message},
                                    }, 403
                                dispatch_msg = {
                                    **msg,
                                    "params": {**params, "arguments": sandboxed_args},
                                }

                target_server = owner._get_mcp_server_for_user(user)
                try:
                    resp = target_server.handle_message(dispatch_msg)
                except Exception as exc:
                    resp = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32603,
                            "message": f"Internal error: {type(exc).__name__}",
                        },
                    }

                if (
                    resp is not None
                    and user is not None
                    and rpc_method == "tools/list"
                    and isinstance(resp.get("result"), dict)
                    and isinstance(resp["result"].get("tools"), list)
                ):
                    filtered_tools = [
                        t
                        for t in resp["result"]["tools"]
                        if isinstance(t, dict)
                        and isinstance(t.get("name"), str)
                        and is_tool_visible_for_user(t["name"], user)
                    ]
                    resp = {**resp, "result": {**resp["result"], "tools": filtered_tools}}

                duration_ms = (time.monotonic() - started) * 1000.0
                if resp is not None:
                    err_obj = resp.get("error") if isinstance(resp, dict) else None
                    err_code = err_obj.get("code") if isinstance(err_obj, dict) else None
                    is_tool_err = (
                        isinstance(resp.get("result"), dict)
                        and bool(resp["result"].get("isError"))
                    )
                    outcome = "error" if (err_obj is not None or is_tool_err) else "ok"
                    owner._audit.record(
                        "rpc_call",
                        status=200,
                        outcome=outcome,
                        client_ip=client_ip,
                        user=user,
                        method=str(rpc_method) if rpc_method else None,
                        tool=tool_name,
                        arg_keys=arg_keys,
                        session_id=session_id,
                        error_code=err_code,
                        duration_ms=duration_ms,
                    )
                return resp, 200

            def do_OPTIONS(self) -> None:  # noqa: N802
                req_path = self._request_path()
                if req_path not in (owner._path, "/health"):
                    self._send_empty(404)
                    return
                if req_path != "/health" and not self._check_host():
                    return
                if not self._check_origin():
                    return
                self._send_empty(204)

            def do_GET(self) -> None:  # noqa: N802
                req_path = self._request_path()
                if req_path == "/health":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "service": "jlceda-mcp-http",
                            "endpoint": owner._path,
                            "auth_enabled": owner._require_auth,
                            "auth_mode": owner._auth_mode,
                            "tls_enabled": owner.tls_enabled,
                            "supported_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
                        },
                    )
                    return

                if req_path != owner._path:
                    self._reject_request(404, -32601, "Not found")
                    return

                if not self._check_host():
                    return
                if not self._check_origin():
                    return
                authed, user = self._authenticate()
                if not authed:
                    return
                if not self._check_rate_limit(user):
                    return

                has_sid = "Mcp-Session-Id" in self.headers
                sid = self.headers.get("Mcp-Session-Id", "").strip() if has_sid else ""
                if has_sid and not self._check_session_access(sid, user):
                    return

                accept_types = _parse_accept(self.headers.get("Accept"))
                if "text/event-stream" not in accept_types:
                    self._reject_request(
                        405,
                        -32601,
                        "Method Not Allowed: GET requires Accept: text/event-stream",
                        extra_headers={"Allow": "POST, GET, DELETE, OPTIONS"},
                    )
                    return

                self.close_connection = True
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self._send_security_headers(is_sse=True)
                    self._send_cors_headers()
                    if sid:
                        self.send_header("Mcp-Session-Id", sid)
                    self.end_headers()
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while not owner._stop_event.is_set():
                        if owner._stop_event.wait(timeout=15.0):
                            break
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

            def do_DELETE(self) -> None:  # noqa: N802
                req_path = self._request_path()
                if req_path != owner._path:
                    self._reject_request(404, -32601, "Not found")
                    return
                if not self._check_host():
                    return
                if not self._check_origin():
                    return
                authed, user = self._authenticate()
                if not authed:
                    return
                if not self._check_rate_limit(user):
                    return

                sid = self.headers.get("Mcp-Session-Id", "").strip()
                if not sid:
                    self._reject_request(400, -32600, "Missing Mcp-Session-Id header")
                    return
                if not self._check_session_access(sid, user):
                    return
                if not owner._terminate_session(sid):
                    self._reject_request(404, -32004, "Session not found")
                    return
                owner._audit.record(
                    "session_terminated",
                    status=204,
                    outcome="ok",
                    client_ip=self._client_ip(),
                    user=user,
                    session_id=sid,
                )
                self._send_empty(204)

            def do_POST(self) -> None:  # noqa: N802
                req_path = self._request_path()
                if req_path != owner._path:
                    self._reject_request(404, -32601, "Not found", drain_body=True)
                    return
                if not self._check_host(drain_body=True):
                    return
                if not self._check_origin(drain_body=True):
                    return
                authed, user = self._authenticate(drain_body=True)
                if not authed:
                    return
                if not self._check_rate_limit(user, drain_body=True):
                    return

                media_type = _parse_media_type(self.headers.get("Content-Type"))
                if media_type != "application/json":
                    self._reject_request(
                        415,
                        -32600,
                        "Unsupported Media Type: Content-Type must be application/json",
                        drain_body=True,
                    )
                    return

                raw_text = self._read_utf8_body()
                if raw_text is None:
                    return

                try:
                    payload = json.loads(raw_text)
                    json.dumps(payload, allow_nan=False, ensure_ascii=False)
                except (ValueError, RecursionError) as exc:
                    self._reject_request(400, -32700, f"Parse error: {exc}")
                    return

                if isinstance(payload, list):
                    if not payload:
                        self._reject_request(400, -32600, "Invalid Request: empty batch")
                        return
                    messages = payload
                    is_batch = True
                elif isinstance(payload, dict):
                    messages = [payload]
                    is_batch = False
                else:
                    self._reject_request(
                        400,
                        -32600,
                        "Invalid Request: expected JSON-RPC object or non-empty array",
                    )
                    return

                is_single_init = (
                    not is_batch
                    and isinstance(messages[0], dict)
                    and messages[0].get("method") == "initialize"
                    and "id" in messages[0]
                )
                has_sid = "Mcp-Session-Id" in self.headers
                incoming_sid = self.headers.get("Mcp-Session-Id", "").strip() if has_sid else ""
                if not is_single_init and has_sid and not self._check_session_access(incoming_sid, user):
                    return

                # Dispatch without holding _sessions_lock so concurrent MCP calls execute in parallel.
                responses: list[dict[str, Any]] = []
                single_status = 200
                for msg in messages:
                    resp, status_code = self._dispatch_message(
                        msg, user, session_id=incoming_sid or None
                    )
                    if not is_batch:
                        single_status = status_code
                    if resp is not None:
                        responses.append(resp)

                created_sid: str | None = None
                if is_single_init and responses and "result" in responses[0]:
                    proto_ver = responses[0]["result"].get("protocolVersion")
                    created_sid = owner._create_session(
                        protocol_version=str(proto_ver) if proto_ver is not None else None,
                        user=user,
                    )

                response_sid = created_sid or (incoming_sid if incoming_sid else None)
                extra_headers = {"Mcp-Session-Id": response_sid} if response_sid else None

                if not responses:
                    self._send_empty(202, extra_headers=extra_headers)
                    return

                out_payload: Any = responses if is_batch else responses[0]
                if not is_batch and single_status >= 400:
                    self._send_json(single_status, out_payload, extra_headers=extra_headers, close=True)
                    return
                accept_types = _parse_accept(self.headers.get("Accept"))
                if "text/event-stream" in accept_types and "application/json" not in accept_types:
                    self._send_sse_message(out_payload, extra_headers=extra_headers)
                    return
                self._send_json(200, out_payload, extra_headers=extra_headers)

        return _Handler

    def start(self) -> str:
        """Start the HTTP(S) MCP server on a background daemon thread and return its base URL."""
        with self._lifecycle_lock:
            if self.is_running:
                return self.url
            self._stop_event.clear()
            server = _McpThreadingHTTPServer(
                (self._host, self._requested_port),
                self._build_handler(),
            )
            if self._tls_certfile is not None and self._tls_keyfile is not None:
                try:
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                    ctx.load_cert_chain(
                        certfile=str(self._tls_certfile),
                        keyfile=str(self._tls_keyfile),
                    )
                    server.socket = ctx.wrap_socket(server.socket, server_side=True)
                except Exception:
                    server.server_close()
                    raise
            thread = threading.Thread(
                target=server.serve_forever,
                name="jlceda-mcp-http",
                daemon=True,
            )
            self._server = server
            self._thread = thread
            thread.start()
            return self.url

    def stop(self) -> None:
        """Wake active SSE streams and stop the HTTP(S) MCP server cleanly."""
        self._stop_event.set()
        with self._lifecycle_lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def __enter__(self) -> JlcEdaHttpMcpServer:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        _ = (exc_type, exc, tb)
        self.stop()
