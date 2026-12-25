"""Pure-Python stdlib Streamable HTTP MCP transport server for jlceda."""

from __future__ import annotations

import hmac
import ipaddress
import json
import secrets
import sys
import threading
import time
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from jlceda.core.errors import ValidationError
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


def _is_allowed_origin(origin: str) -> bool:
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

        self._mcp_server = mcp_server
        self._host = clean_host
        self._requested_port = port
        self._path = _normalize_path(path)
        self._require_auth = require_auth
        self._allow_remote = allow_remote
        self._max_body_bytes = max_body_bytes

        if require_auth:
            self._auth_token: str | None = (
                auth_token if auth_token is not None else secrets.token_urlsafe(32)
            )
        else:
            self._auth_token = None

        self._lifecycle_lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

        self._sessions_lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._terminated_sessions: set[str] = set()
        self._terminated_order: deque[str] = deque()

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
    def url(self) -> str:
        return f"http://{_format_url_host(self._host)}:{self.port}"

    @property
    def mcp_url(self) -> str:
        return f"{self.url}{self._path}"

    @property
    def auth_token(self) -> str | None:
        return self._auth_token

    @property
    def require_auth(self) -> bool:
        return self._require_auth

    @property
    def allow_remote(self) -> bool:
        return self._allow_remote

    @property
    def max_body_bytes(self) -> int:
        return self._max_body_bytes

    @property
    def is_running(self) -> bool:
        return self._server is not None and self._thread is not None and self._thread.is_alive()

    def _create_session(self, protocol_version: str | None = None) -> str:
        sid = str(uuid.uuid4())
        with self._sessions_lock:
            self._sessions[sid] = {
                "created_at": time.time(),
                "protocol_version": protocol_version,
            }
        return sid

    def _is_active_session(self, sid: str) -> bool:
        if not sid:
            return False
        with self._sessions_lock:
            return sid in self._sessions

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

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _ = (format, args)
                return None

            def _send_cors_headers(self) -> None:
                origin = self.headers.get("Origin")
                if origin:
                    if owner._allow_remote or _is_allowed_origin(origin):
                        self.send_header("Access-Control-Allow-Origin", origin.strip())
                        self.send_header("Vary", "Origin")
                else:
                    self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
                self.send_header(
                    "Access-Control-Allow-Headers",
                    "Content-Type, Authorization, Mcp-Session-Id, MCP-Protocol-Version, Last-Event-ID",
                )
                self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")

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

            def _check_origin(self, *, drain_body: bool = False) -> bool:
                origin = self.headers.get("Origin")
                if origin is None or owner._allow_remote:
                    return True
                if _is_allowed_origin(origin):
                    return True
                self._reject_request(
                    403,
                    -32003,
                    "Forbidden: non-loopback Origin rejected",
                    drain_body=drain_body,
                )
                return False

            def _check_auth(self, *, drain_body: bool = False) -> bool:
                if not owner._require_auth or owner._auth_token is None:
                    return True
                auth_header = self.headers.get("Authorization", "").strip()
                supplied = ""
                parts = auth_header.split(None, 1)
                if len(parts) == 2 and parts[0].lower() == "bearer":
                    supplied = parts[1].strip()
                expected_bytes = owner._auth_token.encode("utf-8")
                supplied_bytes = supplied.encode("utf-8")
                if not supplied or not hmac.compare_digest(supplied_bytes, expected_bytes):
                    self._reject_request(
                        401,
                        -32001,
                        "Unauthorized",
                        extra_headers={"WWW-Authenticate": 'Bearer realm="jlceda-mcp"'},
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

            def do_OPTIONS(self) -> None:  # noqa: N802
                req_path = self._request_path()
                if req_path not in (owner._path, "/health"):
                    self._send_empty(404)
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
                            "supported_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
                        },
                    )
                    return

                if req_path != owner._path:
                    self._reject_request(404, -32601, "Not found")
                    return

                if not self._check_origin():
                    return
                if not self._check_auth():
                    return

                has_sid = "Mcp-Session-Id" in self.headers
                sid = self.headers.get("Mcp-Session-Id", "").strip() if has_sid else ""
                if has_sid and not owner._is_active_session(sid):
                    self._reject_request(404, -32004, "Session not found")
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
                if not self._check_origin():
                    return
                if not self._check_auth():
                    return

                sid = self.headers.get("Mcp-Session-Id", "").strip()
                if not sid:
                    self._reject_request(400, -32600, "Missing Mcp-Session-Id header")
                    return
                if not owner._terminate_session(sid):
                    self._reject_request(404, -32004, "Session not found")
                    return
                self._send_empty(204)

            def do_POST(self) -> None:  # noqa: N802
                req_path = self._request_path()
                if req_path != owner._path:
                    self._reject_request(404, -32601, "Not found", drain_body=True)
                    return
                if not self._check_origin(drain_body=True):
                    return
                if not self._check_auth(drain_body=True):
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
                if not is_single_init and has_sid and not owner._is_active_session(incoming_sid):
                    self._reject_request(404, -32004, "Session not found")
                    return

                # Dispatch without holding _sessions_lock so concurrent MCP calls execute in parallel.
                responses: list[dict[str, Any]] = []
                for msg in messages:
                    try:
                        resp = owner._mcp_server.handle_message(msg)
                    except Exception as exc:
                        req_id = msg.get("id") if isinstance(msg, dict) else None
                        resp = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32603,
                                "message": f"Internal error: {type(exc).__name__}",
                            },
                        }
                    if resp is not None:
                        responses.append(resp)

                created_sid: str | None = None
                if is_single_init and responses and "result" in responses[0]:
                    proto_ver = responses[0]["result"].get("protocolVersion")
                    created_sid = owner._create_session(
                        str(proto_ver) if proto_ver is not None else None
                    )

                response_sid = created_sid or (incoming_sid if incoming_sid else None)
                extra_headers = {"Mcp-Session-Id": response_sid} if response_sid else None

                if not responses:
                    self._send_empty(202, extra_headers=extra_headers)
                    return

                out_payload: Any = responses if is_batch else responses[0]
                accept_types = _parse_accept(self.headers.get("Accept"))
                if "text/event-stream" in accept_types and "application/json" not in accept_types:
                    self._send_sse_message(out_payload, extra_headers=extra_headers)
                    return
                self._send_json(200, out_payload, extra_headers=extra_headers)

        return _Handler

    def start(self) -> str:
        """Start the HTTP MCP server on a background daemon thread and return its base URL."""
        with self._lifecycle_lock:
            if self.is_running:
                return self.url
            self._stop_event.clear()
            server = _McpThreadingHTTPServer(
                (self._host, self._requested_port),
                self._build_handler(),
            )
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
        """Wake active SSE streams and stop the HTTP MCP server cleanly."""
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
