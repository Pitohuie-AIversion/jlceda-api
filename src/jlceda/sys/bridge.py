"""JSON-RPC 2.0 command bridge for jlceda."""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError as PydanticValidationError

from jlceda.core.errors import JlcEdaError, ValidationError
from jlceda.core.validation import require_non_empty_str


def _rpc_error(
    request_id: str | int | None,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    error_obj: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error_obj["data"] = data
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": error_obj,
    }


class SYS_Bridge:
    """JSON-RPC 2.0 method registry and request dispatcher."""

    def __init__(self) -> None:
        self._methods: dict[str, Callable[..., Any]] = {}

    def register_method(self, name: str, func: Callable[..., Any]) -> None:
        """Register a callable under an RPC method name."""
        require_non_empty_str(name, "name")
        if not callable(func):
            raise ValidationError("func must be callable")
        self._methods[name] = func

    def unregister_method(self, name: str) -> bool:
        """Remove a registered RPC method; returns True if it existed."""
        require_non_empty_str(name, "name")
        return self._methods.pop(name, None) is not None

    def list_methods(self) -> list[str]:
        """Return sorted list of registered RPC method names."""
        return sorted(self._methods.keys())

    def build_request(
        self,
        method: str,
        params: dict[str, Any] | list[Any] | None = None,
        request_id: str | int | None = None,
    ) -> dict[str, Any]:
        """Construct a JSON-RPC 2.0 request (or notification when request_id is None)."""
        require_non_empty_str(method, "method")
        request: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            if not isinstance(params, (dict, list)):
                raise ValidationError("params must be a dict, list, or None")
            request["params"] = params
        if request_id is not None:
            if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
                raise ValidationError("request_id must be str, int, or None")
            request["id"] = request_id
        return request

    def dispatch(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Dispatch a JSON-RPC 2.0 request dict; returns None for valid notifications."""
        if not isinstance(request, dict):
            return _rpc_error(None, -32600, "Invalid Request: request must be an object")

        has_id = "id" in request
        req_id = request.get("id")
        if has_id and req_id is not None:
            if isinstance(req_id, bool) or not isinstance(req_id, (str, int)):
                return _rpc_error(None, -32600, "Invalid Request: invalid id type")

        if request.get("jsonrpc") != "2.0":
            return _rpc_error(
                req_id if has_id else None,
                -32600,
                "Invalid Request: jsonrpc must be '2.0'",
            )

        method = request.get("method")
        if not isinstance(method, str) or not method.strip():
            return _rpc_error(
                req_id if has_id else None,
                -32600,
                "Invalid Request: method must be a non-empty string",
            )

        func = self._methods.get(method)
        if func is None:
            if not has_id:
                return None
            return _rpc_error(req_id, -32601, f"Method not found: {method}")

        raw_params = request.get("params", None)
        if raw_params is None:
            args: tuple[Any, ...] = ()
            kwargs: dict[str, Any] = {}
        elif isinstance(raw_params, list):
            args = tuple(raw_params)
            kwargs = {}
        elif isinstance(raw_params, dict):
            args = ()
            kwargs = dict(raw_params)
        else:
            if not has_id:
                return None
            return _rpc_error(
                req_id,
                -32602,
                "Invalid params: expected object, array, or omitted",
            )

        try:
            signature = inspect.signature(func)
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
        except (TypeError, ValueError) as exc:
            if not has_id:
                return None
            return _rpc_error(req_id, -32602, f"Invalid params: {exc}")

        try:
            result = func(*bound.args, **bound.kwargs)
        except (ValidationError, PydanticValidationError) as exc:
            if not has_id:
                return None
            return _rpc_error(req_id, -32602, f"Invalid params: {exc}")
        except JlcEdaError as exc:
            if not has_id:
                return None
            return _rpc_error(
                req_id,
                -32603,
                exc.message,
                data={"code": exc.code, "details": exc.details},
            )
        except Exception as exc:
            if not has_id:
                return None
            return _rpc_error(req_id, -32603, f"Internal error: {exc}")

        if not has_id:
            return None
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def dispatch_json(self, raw_json: str) -> str:
        """Parse raw JSON-RPC 2.0 payload, dispatch, and serialize response."""
        if not isinstance(raw_json, str):
            return json.dumps(
                _rpc_error(None, -32700, "Parse error: expected JSON string"),
                ensure_ascii=False,
            )
        def _reject_constant(token: str) -> Any:
            raise ValueError(f"Non-standard JSON constant {token!r} is not allowed")

        try:
            parsed = json.loads(raw_json, parse_constant=_reject_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            return json.dumps(
                _rpc_error(None, -32700, f"Parse error: {exc}"),
                ensure_ascii=False,
            )

        response = self.dispatch(parsed)
        if response is None:
            return ""
        try:
            return json.dumps(response, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            return json.dumps(
                _rpc_error(
                    response.get("id"),
                    -32603,
                    f"Internal error: response not JSON-serializable ({exc})",
                ),
                ensure_ascii=False,
            )
