"""Local loopback HTTP JSON-RPC 2.0 server wrapping SYS_Bridge for desktop client integration."""

from __future__ import annotations

import hmac
import ipaddress
import json
import threading
import time
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from jlceda.core.errors import BridgeError, ValidationError
from jlceda.sys.bridge import SYS_Bridge

_MAX_BODY_BYTES = 50 * 1024 * 1024


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _PendingCanvasCommand:
    __slots__ = ("command", "event", "response")

    def __init__(self, command: dict[str, Any]) -> None:
        self.command = command
        self.event = threading.Event()
        self.response: dict[str, Any] | None = None


class SYS_RpcServer:
    """Thread-safe local HTTP JSON-RPC 2.0 transport bound to a loopback interface.

    Endpoints:
        - ``GET /health``: returns service status, RPC methods, and reverse-canvas queue state.
        - ``POST /rpc``: dispatches a UTF-8 JSON-RPC 2.0 request via ``SYS_Bridge``.
        - ``POST /canvas/enqueue``: enqueues a reverse command for the EasyEDA Pro extension
          and waits for its result.
        - ``GET /canvas/poll?wait=<sec>``: long-poll endpoint for the extension to pull commands.
        - ``POST /canvas/result``: endpoint for the extension to return execution results.
    """

    def __init__(
        self,
        bridge: SYS_Bridge,
        host: str = "127.0.0.1",
        port: int = 8765,
        *,
        token: str | None = None,
        allow_remote: bool = False,
        max_body_bytes: int = _MAX_BODY_BYTES,
    ) -> None:
        if not isinstance(bridge, SYS_Bridge):
            raise ValidationError("bridge must be a SYS_Bridge instance")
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
        if not allow_remote and not _is_loopback_host(host):
            raise ValidationError(
                f"Refusing to bind non-loopback host {host!r} without allow_remote=True"
            )
        self._bridge = bridge
        self._host = host
        self._requested_port = port
        self._token = token
        self._max_body_bytes = max_body_bytes
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

        # Reverse canvas command channel (Python -> EasyEDA Pro extension)
        self._canvas_cond = threading.Condition()
        self._canvas_queue: deque[_PendingCanvasCommand] = deque()
        self._canvas_inflight: dict[str, _PendingCanvasCommand] = {}
        self._last_canvas_poll: float | None = None

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self._requested_port

    @property
    def url(self) -> str:
        return f"http://{self._host}:{self.port}"

    @property
    def is_running(self) -> bool:
        return self._server is not None and self._thread is not None and self._thread.is_alive()

    @property
    def max_body_bytes(self) -> int:
        return self._max_body_bytes

    def enqueue_canvas_command(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 10.0,
    ) -> Any:
        """Send a command to the connected EasyEDA Pro extension and wait for its result."""
        if not isinstance(action, str) or not action.strip():
            raise ValidationError("action must be a non-empty string")
        if params is not None and not isinstance(params, dict):
            raise ValidationError("params must be a dict or None")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValidationError("timeout must be a positive number")

        cmd_id = uuid.uuid4().hex
        command = {
            "id": cmd_id,
            "action": action.strip(),
            "params": params if params is not None else {},
            "timestamp": time.time(),
        }
        pending = _PendingCanvasCommand(command)
        with self._canvas_cond:
            self._canvas_queue.append(pending)
            self._canvas_inflight[cmd_id] = pending
            self._canvas_cond.notify_all()

        finished = pending.event.wait(timeout=float(timeout))
        with self._canvas_cond:
            self._canvas_inflight.pop(cmd_id, None)
            if not finished:
                try:
                    self._canvas_queue.remove(pending)
                except ValueError:
                    pass
                raise TimeoutError(
                    f"Timed out after {timeout}s waiting for EasyEDA Pro extension response to {action!r}"
                )

        response = pending.response or {"ok": False, "error": "Empty extension response"}
        if not response.get("ok", False):
            raise BridgeError(
                f"EasyEDA Pro canvas command {action!r} failed: {response.get('error', 'unknown error')}",
                details={"command_id": cmd_id, "action": action},
            )
        return response.get("result")

    def _poll_canvas_command(self, wait_seconds: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.0, min(wait_seconds, 10.0))
        with self._canvas_cond:
            self._last_canvas_poll = time.time()
            while not self._canvas_queue:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._canvas_cond.wait(timeout=remaining)
            pending = self._canvas_queue.popleft()
            return pending.command

    def _submit_canvas_result(self, payload: dict[str, Any]) -> bool:
        cmd_id = payload.get("id")
        if not isinstance(cmd_id, str) or not cmd_id:
            return False
        with self._canvas_cond:
            pending = self._canvas_inflight.get(cmd_id)
            if pending is None:
                return False
            pending.response = payload
            pending.event.set()
            return True

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self
        bridge = self._bridge
        expected_token = self._token

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return None

            def _send_cors_headers(self) -> None:
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header(
                    "Access-Control-Allow-Headers",
                    "Content-Type, Authorization, X-JLCEDA-Token",
                )

            def _send_json(self, status: int, payload: str | dict[str, Any]) -> None:
                body = (
                    payload
                    if isinstance(payload, str)
                    else json.dumps(payload, ensure_ascii=False)
                ).encode("utf-8")
                should_close = status >= 400 or bool(getattr(self, "close_connection", False))
                if should_close:
                    self.close_connection = True
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                if should_close:
                    self.send_header("Connection", "close")
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(body)

            def _send_no_content(self) -> None:
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self._send_cors_headers()
                self.end_headers()

            def _authorized(self) -> bool:
                if expected_token is None:
                    return True
                auth_header = self.headers.get("Authorization", "")
                supplied = ""
                if auth_header.startswith("Bearer "):
                    supplied = auth_header[7:].strip()
                elif "X-JLCEDA-Token" in self.headers:
                    supplied = self.headers.get("X-JLCEDA-Token", "").strip()
                return bool(supplied) and hmac.compare_digest(supplied, expected_token)

            def _read_chunked_body(self) -> bytes | None:
                chunks: list[bytes] = []
                total = 0
                while True:
                    size_line = self.rfile.readline(64)
                    if not size_line:
                        self._send_json(400, {"ok": False, "error": "Malformed chunked body"})
                        return None
                    size_str = size_line.split(b";", 1)[0].strip()
                    try:
                        chunk_size = int(size_str, 16)
                    except ValueError:
                        self._send_json(400, {"ok": False, "error": "Invalid chunk size"})
                        return None
                    if chunk_size == 0:
                        # Consume trailing headers up to empty line
                        while True:
                            trailer = self.rfile.readline(1024)
                            if trailer in (b"", b"\r\n", b"\n"):
                                break
                        return b"".join(chunks)
                    total += chunk_size
                    if total > owner._max_body_bytes:
                        self._send_json(413, {"ok": False, "error": "Payload too large"})
                        return None
                    data = self.rfile.read(chunk_size)
                    if len(data) != chunk_size:
                        self._send_json(400, {"ok": False, "error": "Truncated chunked body"})
                        return None
                    chunks.append(data)
                    crlf = self.rfile.read(2)
                    if crlf not in (b"\r\n", b"\n"):
                        self._send_json(400, {"ok": False, "error": "Missing chunk CRLF"})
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
                        self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
                        return None
                    if content_len < 0 or content_len > owner._max_body_bytes:
                        self._reject_post(413, "Payload too large")
                        return None
                    raw_bytes = self.rfile.read(content_len) if content_len > 0 else b""
                try:
                    text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    self._send_json(400, {"ok": False, "error": "Request body must be UTF-8"})
                    return None
                return text

            def do_OPTIONS(self) -> None:  # noqa: N802
                self._send_no_content()

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                path = parts.path.rstrip("/")
                if path == "/health":
                    with owner._canvas_cond:
                        queue_size = len(owner._canvas_queue)
                        last_poll = owner._last_canvas_poll
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "service": "jlceda-rpc-bridge",
                            "methods": bridge.list_methods(),
                            "canvas_queue_size": queue_size,
                            "canvas_last_poll": last_poll,
                            "canvas_connected": (
                                last_poll is not None and (time.time() - last_poll) <= 15.0
                            ),
                        },
                    )
                    return

                if path == "/canvas/poll":
                    if not self._authorized():
                        self._send_json(401, {"ok": False, "error": "Unauthorized"})
                        return
                    qs = parse_qs(parts.query)
                    raw_wait = qs.get("wait", ["1.0"])[0]
                    try:
                        wait_sec = float(raw_wait)
                    except ValueError:
                        self._send_json(400, {"ok": False, "error": "Invalid wait parameter"})
                        return
                    cmd = owner._poll_canvas_command(wait_sec)
                    if cmd is None:
                        self._send_no_content()
                        return
                    self._send_json(200, cmd)
                    return

                self._send_json(404, {"ok": False, "error": "Not found"})

            def _reject_post(self, status: int, message: str) -> None:
                self._send_json(status, {"ok": False, "error": message})
                # Closing with unread POST bytes can reset the socket on Windows and
                # hide the HTTP status. Discard bytes without parsing or dispatching them.
                try:
                    remaining = min(int(self.headers.get("Content-Length", "0")), owner.max_body_bytes)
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

            def do_POST(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path.rstrip("/")
                if path not in ("/rpc", "/canvas/enqueue", "/canvas/result"):
                    self._reject_post(404, "Not found")
                    return
                if not self._authorized():
                    self._reject_post(401, "Unauthorized")
                    return
                raw_text = self._read_utf8_body()
                if raw_text is None:
                    return

                if path == "/rpc":
                    response_text = bridge.dispatch_json(raw_text)
                    if response_text == "":
                        self._send_no_content()
                        return
                    self._send_json(200, response_text)
                    return

                try:
                    payload = json.loads(raw_text)
                except json.JSONDecodeError as exc:
                    self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"ok": False, "error": "JSON body must be an object"})
                    return

                if path == "/canvas/result":
                    matched = owner._submit_canvas_result(payload)
                    if not matched:
                        self._send_json(
                            404, {"ok": False, "error": "Unknown or expired command id"}
                        )
                        return
                    self._send_json(200, {"ok": True})
                    return

                # /canvas/enqueue
                action = payload.get("action")
                params = payload.get("params")
                timeout = payload.get("timeout", 10.0)
                try:
                    result = owner.enqueue_canvas_command(
                        action, params, timeout=timeout
                    )
                except TimeoutError as exc:
                    self._send_json(504, {"ok": False, "error": str(exc)})
                    return
                except (ValidationError, BridgeError) as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                self._send_json(200, {"ok": True, "result": result})

        return _Handler

    def start(self) -> str:
        """Start the HTTP RPC server on a background daemon thread and return its base URL."""
        if self.is_running:
            return self.url
        server = ThreadingHTTPServer((self._host, self._requested_port), self._build_handler())
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, name="jlceda-rpc-server", daemon=True)
        self._server = server
        self._thread = thread
        thread.start()
        return self.url

    def stop(self) -> None:
        """Stop the HTTP RPC server and release the listening socket."""
        with self._canvas_cond:
            self._canvas_cond.notify_all()
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def __enter__(self) -> SYS_RpcServer:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()
