"""Integration tests for the local HTTP JSON-RPC 2.0 bridge transport and reverse canvas channel."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from jlceda.core.errors import BridgeError, ValidationError
from jlceda.eda import EdaAPI
from jlceda.sys.bridge import SYS_Bridge
from jlceda.sys.rpc_server import SYS_RpcServer


def _http_get(url: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def _http_post_raw(url: str, body: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def test_rpc_server_health_dispatch_and_notification() -> None:
    api = EdaAPI()
    seen: list[str] = []
    api.sys_Bridge.register_method("ping_note", lambda msg: seen.append(msg))

    with SYS_RpcServer(api.sys_Bridge, host="127.0.0.1", port=0) as srv:
        status, raw_health = _http_get(f"{srv.url}/health")
        health = json.loads(raw_health)
        assert status == 200
        assert health["ok"] is True
        assert "eda.verify_manifest" in health["methods"]
        assert health["canvas_connected"] is False

        code, body = _http_post_raw(
            f"{srv.url}/rpc",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "sys.get_version", "params": {}}),
        )
        assert code == 200
        parsed = json.loads(body)
        assert parsed["result"] == api.sys_Environment.get_version()

        # JSON-RPC notification returns 204 No Content
        code_note, body_note = _http_post_raw(
            f"{srv.url}/rpc",
            json.dumps({"jsonrpc": "2.0", "method": "ping_note", "params": {"msg": "hello"}}),
        )
        assert code_note == 204
        assert body_note == ""
        assert seen == ["hello"]

        # Parse error returns -32700
        code_bad, body_bad = _http_post_raw(f"{srv.url}/rpc", "{bad json")
        assert code_bad == 200
        assert json.loads(body_bad)["error"]["code"] == -32700


def test_rpc_server_bearer_token_and_loopback_guard() -> None:
    bridge = SYS_Bridge()
    bridge.register_method("add", lambda a, b: a + b)

    with pytest.raises(ValidationError, match="non-loopback"):
        SYS_RpcServer(bridge, host="0.0.0.0", port=0)

    with SYS_RpcServer(bridge, host="127.0.0.1", port=0, token="secret-123") as srv:
        payload = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "add", "params": [3, 4]})
        code_unauth, _ = _http_post_raw(f"{srv.url}/rpc", payload)
        assert code_unauth == 401

        code_wrong, _ = _http_post_raw(
            f"{srv.url}/rpc", payload, headers={"Authorization": "Bearer wrong"}
        )
        assert code_wrong == 401

        code_poll_unauth, _ = _http_get(f"{srv.url}/canvas/poll?wait=0")
        assert code_poll_unauth == 401

        code_ok, body_ok = _http_post_raw(
            f"{srv.url}/rpc", payload, headers={"Authorization": "Bearer secret-123"}
        )
        assert code_ok == 200
        assert json.loads(body_ok)["result"] == 7


def test_rpc_server_reverse_canvas_command_roundtrip_and_errors() -> None:
    bridge = SYS_Bridge()
    with SYS_RpcServer(bridge, host="127.0.0.1", port=0) as srv:
        # Empty poll returns 204 and marks canvas connected
        status_empty, body_empty = _http_get(f"{srv.url}/canvas/poll?wait=0")
        assert status_empty == 204
        assert body_empty == ""
        _, raw_health = _http_get(f"{srv.url}/health")
        assert json.loads(raw_health)["canvas_connected"] is True

        # Timeout when no extension answers
        with pytest.raises(TimeoutError):
            srv.enqueue_canvas_command("toast", {"message": "nobody"}, timeout=0.15)

        # Roundtrip success via extension worker thread
        def _fake_extension_ok() -> None:
            st, raw_cmd = _http_get(f"{srv.url}/canvas/poll?wait=2")
            assert st == 200
            cmd = json.loads(raw_cmd)
            assert cmd["action"] == "toast"
            assert cmd["params"]["message"] == "hi"
            res_st, _ = _http_post_raw(
                f"{srv.url}/canvas/result",
                json.dumps({"id": cmd["id"], "ok": True, "result": {"shown": "hi"}}),
            )
            assert res_st == 200

        t = threading.Thread(target=_fake_extension_ok, daemon=True)
        t.start()
        result = srv.enqueue_canvas_command("toast", {"message": "hi"}, timeout=3.0)
        t.join(timeout=2.0)
        assert result == {"shown": "hi"}

        # Roundtrip failure propagates BridgeError
        def _fake_extension_err() -> None:
            st, raw_cmd = _http_get(f"{srv.url}/canvas/poll?wait=2")
            cmd = json.loads(raw_cmd)
            _http_post_raw(
                f"{srv.url}/canvas/result",
                json.dumps({"id": cmd["id"], "ok": False, "error": "boom"}),
            )

        t2 = threading.Thread(target=_fake_extension_err, daemon=True)
        t2.start()
        with pytest.raises(BridgeError, match="boom"):
            srv.enqueue_canvas_command("get_project_info", timeout=3.0)
        t2.join(timeout=2.0)

        # Unknown command id returns 404
        st_unk, _ = _http_post_raw(
            f"{srv.url}/canvas/result",
            json.dumps({"id": "missing-id", "ok": True, "result": None}),
        )
        assert st_unk == 404


def test_rpc_server_accepts_chunked_transfer_encoding() -> None:
    import socket

    bridge = SYS_Bridge()
    bridge.register_method("mul", lambda a, b: a * b)
    with SYS_RpcServer(bridge, host="127.0.0.1", port=0) as srv:
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "mul", "params": [6, 7]}).encode("utf-8")
        raw_req = (
            f"POST /rpc HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{srv.port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Connection: close\r\n\r\n"
            f"{len(body):x}\r\n"
        ).encode("ascii") + body + b"\r\n0\r\n\r\n"
        with socket.create_connection(("127.0.0.1", srv.port), timeout=5) as sock:
            sock.sendall(raw_req)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
        raw_resp = b"".join(chunks).decode("utf-8")
        resp_body = raw_resp.split("\r\n\r\n", 1)[1]
        assert json.loads(resp_body)["result"] == 42


def test_rpc_server_default_and_validated_max_body_bytes() -> None:
    bridge = SYS_Bridge()
    srv_default = SYS_RpcServer(bridge, host="127.0.0.1", port=0)
    assert srv_default._max_body_bytes == 50 * 1024 * 1024

    for bad in (0, -1, -1024, True, False, 1.5, "1024", None):
        with pytest.raises(ValidationError, match="max_body_bytes"):
            SYS_RpcServer(bridge, host="127.0.0.1", port=0, max_body_bytes=bad)  # type: ignore[arg-type]


def test_rpc_server_large_payload_over_10mib_and_boundary_limit() -> None:
    import base64

    bridge = SYS_Bridge()
    bridge.register_method("byte_len", lambda data: len(data))

    # >10 MiB payload roundtrip through both /rpc and /canvas/result under default 50 MiB limit
    big_b64 = base64.b64encode(b"A" * (8 * 1024 * 1024)).decode("ascii")  # ~10.67 MiB base64
    assert len(big_b64.encode("utf-8")) > 10 * 1024 * 1024

    with SYS_RpcServer(bridge, host="127.0.0.1", port=0) as srv:
        code_rpc, body_rpc = _http_post_raw(
            f"{srv.url}/rpc",
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "byte_len", "params": [big_b64]}),
        )
        assert code_rpc == 200
        assert json.loads(body_rpc)["result"] == len(big_b64)

        def _fake_big_export() -> None:
            st, raw_cmd = _http_get(f"{srv.url}/canvas/poll?wait=2")
            assert st == 200
            cmd = json.loads(raw_cmd)
            res_st, _ = _http_post_raw(
                f"{srv.url}/canvas/result",
                json.dumps(
                    {
                        "id": cmd["id"],
                        "ok": True,
                        "result": {"__jlceda_file__": True, "base64": big_b64},
                    }
                ),
            )
            assert res_st == 200

        worker = threading.Thread(target=_fake_big_export, daemon=True)
        worker.start()
        result = srv.enqueue_canvas_command("export_file", {"api_path": "pcb_ManufactureData.getGerberFile"}, timeout=5.0)
        worker.join(timeout=2.0)
        assert len(result["base64"]) == len(big_b64)

    # Custom smaller max_body_bytes enforces exact limit with HTTP 413
    limit = 256
    with SYS_RpcServer(bridge, host="127.0.0.1", port=0, max_body_bytes=limit) as srv_small:
        ok_body = json.dumps({"jsonrpc": "2.0", "id": 11, "method": "byte_len", "params": ["x" * 10]})
        assert len(ok_body.encode("utf-8")) <= limit
        st_ok, resp_ok = _http_post_raw(f"{srv_small.url}/rpc", ok_body)
        assert st_ok == 200
        assert json.loads(resp_ok)["result"] == 10

        too_big_body = json.dumps({"jsonrpc": "2.0", "id": 12, "method": "byte_len", "params": ["x" * 300]})
        assert len(too_big_body.encode("utf-8")) > limit
        st_big, resp_big = _http_post_raw(f"{srv_small.url}/rpc", too_big_body)
        assert st_big == 413
        assert "Payload too large" in json.loads(resp_big)["error"]
