"""Transport abstractions and concrete HTTP/in-process channels for LiveEdaClient."""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
import uuid
from typing import Any
from urllib.parse import urlsplit

from pydantic import Field, ValidationError as PydanticValidationError, ValidationInfo, field_validator

from jlceda.core.errors import BridgeError, ValidationError
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import (
    require_finite,
    require_non_empty_str,
    require_positive,
)
from jlceda.sys.bridge import SYS_Bridge
from jlceda.sys.rpc_server import SYS_RpcServer


class LiveHealthStatus(JlcBaseModel):
    """Health and reverse-canvas connectivity snapshot reported by the RPC bridge."""

    ok: bool
    service: str = "jlceda-rpc-bridge"
    methods: list[str] = Field(default_factory=list)
    canvas_queue_size: int = 0
    canvas_last_poll: float | None = None
    canvas_connected: bool = False

    @field_validator("canvas_queue_size", mode="before")
    @classmethod
    def _check_queue_size(cls, value: Any, info: ValidationInfo) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValidationError(
                f"canvas_queue_size must be a non-negative integer, got {value!r}",
                details={"field": info.field_name, "value": repr(value)},
            )
        return int(value)

    @field_validator("canvas_last_poll", mode="before")
    @classmethod
    def _check_last_poll(cls, value: Any, info: ValidationInfo) -> float | None:
        if value is None:
            return None
        return require_finite(value, info.field_name or "canvas_last_poll")


class LiveTransport:
    """Concrete base transport defining the live EasyEDA Pro bridge contract."""

    def __init__(self) -> None:
        self._closed = False

    def execute(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Execute a reverse-canvas command on the connected desktop extension."""
        raise BridgeError(
            "Transport method not implemented by base LiveTransport",
            details={"method": "execute", "action": action},
        )

    def health(self, *, timeout: float | None = None) -> LiveHealthStatus:
        """Query bridge health and reverse-canvas polling status."""
        raise BridgeError(
            "Transport method not implemented by base LiveTransport",
            details={"method": "health"},
        )

    def call_rpc(
        self,
        method: str,
        params: dict[str, Any] | list[Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Invoke a forward JSON-RPC 2.0 method registered on the bridge."""
        raise BridgeError(
            "Transport method not implemented by base LiveTransport",
            details={"method": "call_rpc", "rpc_method": method},
        )

    def close(self) -> None:
        """Mark the transport as closed and release owned client state."""
        self._closed = True


def _validate_base_url(base_url: str) -> str:
    cleaned = require_non_empty_str(base_url, "base_url").strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValidationError(
            f"base_url must be a valid http:// or https:// URL, got {base_url!r}",
            details={"field": "base_url", "value": base_url},
        )
    return cleaned


def _is_timeout_url_error(exc: urllib.error.URLError) -> bool:
    return isinstance(exc.reason, TimeoutError)


class HttpCanvasTransport(LiveTransport):
    """HTTP transport communicating with ``SYS_RpcServer`` endpoints."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8765",
        *,
        token: str | None = None,
        default_timeout: float = 15.0,
    ) -> None:
        super().__init__()
        self._base_url = _validate_base_url(base_url)
        if token is not None:
            require_non_empty_str(token, "token")
        self._token = token
        self._default_timeout = require_positive(default_timeout, "default_timeout")

    @property
    def base_url(self) -> str:
        """Normalized base URL of the target RPC bridge server."""
        return self._base_url

    @property
    def default_timeout(self) -> float:
        """Default request/command timeout in seconds."""
        return self._default_timeout

    def _ensure_open(self) -> None:
        if self._closed:
            raise BridgeError(
                "HttpCanvasTransport is closed",
                code="BRIDGE_CLOSED",
                details={"base_url": self._base_url},
            )

    def _resolve_timeout(self, timeout: float | None) -> float:
        if timeout is None:
            return self._default_timeout
        return require_positive(timeout, "timeout")

    def _build_headers(self, *, has_body: bool) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if has_body:
            headers["Content-Type"] = "application/json; charset=utf-8"
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _request_json(
        self,
        http_method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float,
        socket_timeout: float | None = None,
        action: str | None = None,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        http_timeout = socket_timeout if socket_timeout is not None else timeout
        body_bytes: bytes | None = None
        if payload is not None:
            try:
                body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise BridgeError(
                    f"Failed to serialize request payload for {path}: {exc}",
                    details={"url": url, "path": path, "action": action},
                ) from exc

        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers=self._build_headers(has_body=body_bytes is not None),
            method=http_method,
        )
        try:
            with urllib.request.urlopen(req, timeout=http_timeout) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                err_body = ""
            parsed_err: dict[str, Any] | None = None
            if err_body:
                try:
                    candidate = json.loads(err_body)
                    if isinstance(candidate, dict):
                        parsed_err = candidate
                except json.JSONDecodeError:
                    parsed_err = None

            err_msg = (
                str(parsed_err.get("error"))
                if parsed_err is not None and parsed_err.get("error") is not None
                else err_body or exc.reason or f"HTTP {exc.code}"
            )
            if exc.code == 401:
                raise BridgeError(
                    f"Unauthorized bridge request to {path}: {err_msg}",
                    code="BRIDGE_UNAUTHORIZED",
                    details={"url": url, "path": path, "status": 401},
                ) from exc
            if exc.code == 504:
                details: dict[str, Any] = {
                    "url": url,
                    "path": path,
                    "status": 504,
                    "timeout": timeout,
                }
                if action is not None:
                    details["action"] = action
                raise BridgeError(
                    f"Bridge request timed out ({path}): {err_msg}",
                    code="BRIDGE_TIMEOUT",
                    details=details,
                ) from exc
            details = {
                "url": url,
                "path": path,
                "status": exc.code,
                "body": err_body,
            }
            if action is not None:
                details["action"] = action
            raise BridgeError(
                f"Bridge HTTP {exc.code} error on {path}: {err_msg}",
                details=details,
            ) from exc
        except TimeoutError as exc:
            details = {"url": url, "path": path, "timeout": timeout}
            if action is not None:
                details["action"] = action
            raise BridgeError(
                f"Bridge request timed out after {timeout}s on {path}",
                code="BRIDGE_TIMEOUT",
                details=details,
            ) from exc
        except urllib.error.URLError as exc:
            if _is_timeout_url_error(exc):
                details = {"url": url, "path": path, "timeout": timeout}
                if action is not None:
                    details["action"] = action
                raise BridgeError(
                    f"Bridge request timed out after {timeout}s on {path}",
                    code="BRIDGE_TIMEOUT",
                    details=details,
                ) from exc
            details = {"url": url, "path": path, "reason": str(exc.reason)}
            if action is not None:
                details["action"] = action
            raise BridgeError(
                f"Failed to connect to bridge at {url}: {exc.reason}",
                details=details,
            ) from exc
        except (http.client.HTTPException, OSError) as exc:
            details = {"url": url, "path": path, "error": str(exc)}
            if action is not None:
                details["action"] = action
            raise BridgeError(
                f"Bridge connection error on {path}: {exc}",
                details=details,
            ) from exc

        try:
            text = raw_bytes.decode("utf-8")
            parsed = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            details = {"url": url, "path": path, "error": str(exc)}
            if action is not None:
                details["action"] = action
            raise BridgeError(
                f"Invalid JSON response from bridge on {path}: {exc}",
                details=details,
            ) from exc

        if not isinstance(parsed, dict):
            details = {"url": url, "path": path, "response_type": type(parsed).__name__}
            if action is not None:
                details["action"] = action
            raise BridgeError(
                f"Expected JSON object response from {path}, got {type(parsed).__name__}",
                details=details,
            )
        return parsed

    def execute(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Enqueue a reverse-canvas command via ``POST /canvas/enqueue``."""
        self._ensure_open()
        clean_action = require_non_empty_str(action, "action").strip()
        if params is not None and not isinstance(params, dict):
            raise ValidationError(
                "params must be a dict or None",
                details={"field": "params", "type": type(params).__name__},
            )
        effective_timeout = self._resolve_timeout(timeout)
        socket_timeout = effective_timeout + min(2.0, effective_timeout * 0.25 + 0.25)
        response = self._request_json(
            "POST",
            "/canvas/enqueue",
            {
                "action": clean_action,
                "params": params if params is not None else {},
                "timeout": effective_timeout,
            },
            timeout=effective_timeout,
            socket_timeout=socket_timeout,
            action=clean_action,
        )
        if not response.get("ok", False):
            raise BridgeError(
                f"EasyEDA Pro canvas command {clean_action!r} failed: {response.get('error', 'unknown error')}",
                details={"action": clean_action, "response": response},
            )
        return response.get("result")

    def health(self, *, timeout: float | None = None) -> LiveHealthStatus:
        """Fetch bridge health status via ``GET /health``."""
        self._ensure_open()
        effective_timeout = self._resolve_timeout(timeout)
        response = self._request_json("GET", "/health", timeout=effective_timeout)
        try:
            return LiveHealthStatus.model_validate(response)
        except (PydanticValidationError, ValidationError) as exc:
            raise BridgeError(
                f"Malformed /health payload from bridge: {exc}",
                details={"response": response},
            ) from exc

    def call_rpc(
        self,
        method: str,
        params: dict[str, Any] | list[Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Invoke a forward JSON-RPC 2.0 method via ``POST /rpc``."""
        self._ensure_open()
        clean_method = require_non_empty_str(method, "method").strip()
        if params is not None and not isinstance(params, (dict, list)):
            raise ValidationError(
                "params must be a dict, list, or None",
                details={"field": "params", "type": type(params).__name__},
            )
        effective_timeout = self._resolve_timeout(timeout)
        rpc_payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": uuid.uuid4().hex,
            "method": clean_method,
        }
        if params is not None:
            rpc_payload["params"] = params

        response = self._request_json(
            "POST",
            "/rpc",
            rpc_payload,
            timeout=effective_timeout,
        )
        if "error" in response and response["error"] is not None:
            err_obj = response["error"]
            err_msg = (
                err_obj.get("message", "unknown RPC error")
                if isinstance(err_obj, dict)
                else str(err_obj)
            )
            raise BridgeError(
                f"RPC call {clean_method!r} failed: {err_msg}",
                details={"method": clean_method, "rpc_error": err_obj},
            )
        return response.get("result")


class RpcServerCanvasTransport(LiveTransport):
    """In-process transport dispatching directly through a ``SYS_RpcServer`` instance."""

    def __init__(
        self,
        server: SYS_RpcServer,
        *,
        bridge: SYS_Bridge | None = None,
        default_timeout: float = 15.0,
    ) -> None:
        super().__init__()
        if not isinstance(server, SYS_RpcServer):
            raise ValidationError(
                f"server must be a SYS_RpcServer instance, got {type(server).__name__}",
                details={"field": "server"},
            )
        if bridge is not None and not isinstance(bridge, SYS_Bridge):
            raise ValidationError(
                f"bridge must be a SYS_Bridge instance or None, got {type(bridge).__name__}",
                details={"field": "bridge"},
            )
        self._server = server
        self._bridge = bridge if bridge is not None else server._bridge
        self._default_timeout = require_positive(default_timeout, "default_timeout")

    @property
    def server(self) -> SYS_RpcServer:
        """Underlying in-process ``SYS_RpcServer`` instance."""
        return self._server

    @property
    def default_timeout(self) -> float:
        """Default command timeout in seconds."""
        return self._default_timeout

    def _ensure_open(self) -> None:
        if self._closed:
            raise BridgeError(
                "RpcServerCanvasTransport is closed",
                code="BRIDGE_CLOSED",
            )

    def _resolve_timeout(self, timeout: float | None) -> float:
        if timeout is None:
            return self._default_timeout
        return require_positive(timeout, "timeout")

    def execute(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Enqueue a reverse-canvas command directly on ``SYS_RpcServer``."""
        self._ensure_open()
        clean_action = require_non_empty_str(action, "action").strip()
        if params is not None and not isinstance(params, dict):
            raise ValidationError(
                "params must be a dict or None",
                details={"field": "params", "type": type(params).__name__},
            )
        effective_timeout = self._resolve_timeout(timeout)
        try:
            return self._server.enqueue_canvas_command(
                clean_action,
                params,
                timeout=effective_timeout,
            )
        except TimeoutError as exc:
            raise BridgeError(
                str(exc),
                code="BRIDGE_TIMEOUT",
                details={"action": clean_action, "timeout": effective_timeout},
            ) from exc

    def health(self, *, timeout: float | None = None) -> LiveHealthStatus:
        """Read health and reverse-canvas polling state directly from ``SYS_RpcServer``."""
        self._ensure_open()
        if timeout is not None:
            require_positive(timeout, "timeout")
        with self._server._canvas_cond:
            queue_size = len(self._server._canvas_queue)
            last_poll = self._server._last_canvas_poll
        methods = self._bridge.list_methods() if self._bridge is not None else []
        canvas_connected = last_poll is not None and (time.time() - last_poll) <= 15.0
        return LiveHealthStatus(
            ok=bool(self._server.is_running),
            service="jlceda-rpc-bridge",
            methods=methods,
            canvas_queue_size=queue_size,
            canvas_last_poll=last_poll,
            canvas_connected=canvas_connected,
        )

    def call_rpc(
        self,
        method: str,
        params: dict[str, Any] | list[Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """Dispatch a JSON-RPC 2.0 request directly against the attached ``SYS_Bridge``."""
        self._ensure_open()
        clean_method = require_non_empty_str(method, "method").strip()
        if params is not None and not isinstance(params, (dict, list)):
            raise ValidationError(
                "params must be a dict, list, or None",
                details={"field": "params", "type": type(params).__name__},
            )
        if timeout is not None:
            require_positive(timeout, "timeout")
        if self._bridge is None:
            raise BridgeError(
                "No SYS_Bridge attached to RpcServerCanvasTransport",
                details={"method": clean_method},
            )
        request = self._bridge.build_request(
            clean_method,
            params=params,
            request_id=uuid.uuid4().hex,
        )
        response = self._bridge.dispatch(request)
        if response is None:
            raise BridgeError(
                f"RPC call {clean_method!r} returned no response",
                details={"method": clean_method},
            )
        if "error" in response and response["error"] is not None:
            err_obj = response["error"]
            err_msg = (
                err_obj.get("message", "unknown RPC error")
                if isinstance(err_obj, dict)
                else str(err_obj)
            )
            raise BridgeError(
                f"RPC call {clean_method!r} failed: {err_msg}",
                details={"method": clean_method, "rpc_error": err_obj},
            )
        return response.get("result")
