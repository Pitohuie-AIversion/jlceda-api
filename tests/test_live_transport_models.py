"""Tests for jlceda.live.models and jlceda.live.transport."""

from __future__ import annotations

import http.client
import json
import urllib.request
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from jlceda.core.errors import BridgeError, ValidationError
from jlceda.live.models import (
    LiveDrcReport,
    LiveDrcViolation,
    LiveExportFile,
    LiveLayerInfo,
    LivePcbRegion,
    LiveSchComponent,
    LiveSyncResult,
    mm_to_pcb_mil,
    mm_to_sch_coord,
    pcb_mil_to_mm,
    sch_coord_to_mm,
)
from jlceda.live.transport import (
    HttpCanvasTransport,
    LiveHealthStatus,
    LiveTransport,
    RpcServerCanvasTransport,
)
from jlceda.sys.bridge import SYS_Bridge
from jlceda.sys.rpc_server import SYS_RpcServer
from tests.live_stub import LiveDesktopStub


@pytest.mark.parametrize(
    ("mm_val", "expected_sch"),
    [
        (0.0, 0.0),
        (0.254, 1.0),
        (2.54, 10.0),
        (25.4, 100.0),
        (-2.54, -10.0),
    ],
)
def test_sch_coord_conversions_and_roundtrip(mm_val: float, expected_sch: float) -> None:
    sch_val = mm_to_sch_coord(mm_val)
    assert sch_val == pytest.approx(expected_sch, abs=1e-9)
    assert sch_coord_to_mm(sch_val) == pytest.approx(mm_val, abs=1e-9)


@pytest.mark.parametrize(
    ("mm_val", "expected_mil"),
    [
        (0.0, 0.0),
        (0.0254, 1.0),
        (2.54, 100.0),
        (25.4, 1000.0),
        (-1.27, -50.0),
    ],
)
def test_pcb_mil_conversions_and_roundtrip(mm_val: float, expected_mil: float) -> None:
    mil_val = mm_to_pcb_mil(mm_val)
    assert mil_val == pytest.approx(expected_mil, abs=1e-9)
    assert pcb_mil_to_mm(mil_val) == pytest.approx(mm_val, abs=1e-9)


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf"), True, False])
@pytest.mark.parametrize(
    "fn",
    [mm_to_sch_coord, sch_coord_to_mm, mm_to_pcb_mil, pcb_mil_to_mm],
)
def test_live_unit_conversions_reject_non_finite_and_bool(fn: object, bad_val: object) -> None:
    with pytest.raises(ValidationError):
        fn(bad_val)  # type: ignore[operator]


def test_live_dtos_enforce_extra_forbid_and_validate_assignment() -> None:
    comp = LiveSchComponent(primitive_id="sch-1", designator="R1", x=10.0, y=20.0)
    with pytest.raises(PydanticValidationError):
        LiveSchComponent(primitive_id="sch-1", unknown_extra=123)  # type: ignore[call-arg]
    with pytest.raises((ValidationError, PydanticValidationError)):
        comp.x = float("nan")
    with pytest.raises((ValidationError, PydanticValidationError)):
        comp.rotation = True  # type: ignore[assignment]

    region = LivePcbRegion(primitive_id="reg-1")
    assert region.layer == 12
    with pytest.raises(PydanticValidationError):
        LivePcbRegion(primitive_id="reg-1", extra_field="bad")  # type: ignore[call-arg]
    with pytest.raises((ValidationError, PydanticValidationError)):
        region.layer = False  # type: ignore[assignment]

    report = LiveDrcReport(
        domain="pcb",
        passed=False,
        strict_passed=False,
        error_count=1,
        warning_count=0,
        violations=[LiveDrcViolation(severity="error", rule="Clearance", message="too close")],
    )
    with pytest.raises(PydanticValidationError):
        LiveDrcReport(domain="pcb", passed=True, strict_passed=True, bad=1)  # type: ignore[call-arg]
    with pytest.raises((ValidationError, PydanticValidationError)):
        report.error_count = -1
    with pytest.raises((ValidationError, PydanticValidationError)):
        report.domain = ""

    exported = LiveExportFile(
        name="Gerber.zip",
        mime_type="application/zip",
        size=4,
        data=b"PK\x03\x04",
    )
    with pytest.raises(PydanticValidationError):
        LiveExportFile(name="a", mime_type="text/plain", size=1, data=b"x", bogus=1)  # type: ignore[call-arg]
    with pytest.raises((ValidationError, PydanticValidationError)):
        exported.size = -5

    sync_res = LiveSyncResult(project_name="Demo", mode="replace")
    with pytest.raises(PydanticValidationError):
        LiveSyncResult(project_name="Demo", mode="replace", bogus=True)  # type: ignore[call-arg]
    with pytest.raises((ValidationError, PydanticValidationError)):
        sync_res.elapsed_ms = -1.0
    with pytest.raises((ValidationError, PydanticValidationError)):
        sync_res.boards_synced = True  # type: ignore[assignment]


@pytest.mark.parametrize("bad_transparency", [float("nan"), float("inf"), float("-inf"), True, False])
def test_live_layer_info_accepts_negative_finite_transparency_and_rejects_invalid(
    bad_transparency: object,
) -> None:
    layer = LiveLayerInfo(id=1, name="Top Layer", type="SIGNAL", transparency=-25400.0)
    assert layer.transparency == -25400.0
    with pytest.raises((ValidationError, PydanticValidationError)):
        LiveLayerInfo(id=1, name="Top Layer", type="SIGNAL", transparency=bad_transparency)  # type: ignore[arg-type]
    with pytest.raises((ValidationError, PydanticValidationError)):
        layer.transparency = bad_transparency  # type: ignore[assignment]


def test_base_live_transport_raises_bridge_error() -> None:
    base = LiveTransport()
    with pytest.raises(BridgeError):
        base.execute("ping")
    with pytest.raises(BridgeError):
        base.health()
    with pytest.raises(BridgeError):
        base.call_rpc("sys.get_version")
    base.close()
    assert base._closed is True


def test_http_canvas_transport_validation_and_roundtrip_with_stub() -> None:
    with pytest.raises(ValidationError):
        HttpCanvasTransport("")
    with pytest.raises(ValidationError):
        HttpCanvasTransport("ftp://127.0.0.1:8765")
    with pytest.raises(ValidationError):
        HttpCanvasTransport("http://127.0.0.1:8765", token="   ")
    with pytest.raises(ValidationError):
        HttpCanvasTransport("http://127.0.0.1:8765", default_timeout=0)
    with pytest.raises(ValidationError):
        HttpCanvasTransport("http://127.0.0.1:8765", default_timeout=True)  # type: ignore[arg-type]

    with LiveDesktopStub(token="tok-abc") as stub:
        unauth = HttpCanvasTransport(stub.url, token="wrong-token")
        for size in (0, 1024, 65536):
            with pytest.raises(BridgeError) as unauth_exc:
                unauth.execute("ping", {"data": "a" * size})
            assert unauth_exc.value.code == "BRIDGE_UNAUTHORIZED"
        assert not stub.executed_actions

        tr = HttpCanvasTransport(stub.url, token="tok-abc", default_timeout=5.0)
        health = tr.health()
        assert isinstance(health, LiveHealthStatus)
        assert health.ok is True
        assert health.canvas_connected is True
        assert "sys.get_version" in health.methods

        ping = tr.execute("ping")
        assert ping["ok"] is True
        assert ping["client"] == "easyeda-pro-stub"

        proj = tr.execute("get_project_info")
        assert proj["name"] == "DemoProject"

        ver = tr.call_rpc("sys.get_version")
        assert isinstance(ver, str) and len(ver) > 0

        with pytest.raises(BridgeError):
            tr.execute("unsupported_canvas_action")
        with pytest.raises(BridgeError):
            tr.call_rpc("nonexistent.rpc.method")

        tr.close()
        with pytest.raises(BridgeError) as closed_exc:
            tr.health()
        assert closed_exc.value.code == "BRIDGE_CLOSED"
        with pytest.raises(BridgeError):
            tr.execute("ping")
        with pytest.raises(BridgeError):
            tr.call_rpc("sys.get_version")


def test_http_canvas_transport_timeouts_and_malformed_responses() -> None:
    # Unanswered SYS_RpcServer -> HTTP 504 -> BRIDGE_TIMEOUT
    with SYS_RpcServer(SYS_Bridge(), host="127.0.0.1", port=0) as silent_srv:
        tr = HttpCanvasTransport(silent_srv.url, default_timeout=0.15)
        with pytest.raises(BridgeError) as timeout_exc:
            tr.execute("ping")
        assert timeout_exc.value.code == "BRIDGE_TIMEOUT"

    # Closed port -> URLError -> BridgeError
    closed_tr = HttpCanvasTransport(silent_srv.url, default_timeout=0.5)
    with pytest.raises(BridgeError):
        closed_tr.health()

    # Tiny HTTP server returning 504, 500, bad JSON, non-dict JSON, and slow socket timeout
    class _MockHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return None

        def do_GET(self) -> None:
            if self.path == "/health":
                body = b"{not-json"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            req = json.loads(raw.decode("utf-8"))
            action = req.get("action")
            if action == "gateway_timeout":
                body = json.dumps({"ok": False, "error": "timed out"}).encode("utf-8")
                self.send_response(504)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif action == "server_error":
                body = json.dumps({"ok": False, "error": "boom"}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif action == "list_json":
                body = b"[1, 2, 3]"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif action == "hang":
                # Hold the connection past the deadline. The client has disconnected
                # by then, so writing a late response would just reset the test socket.
                time.sleep(0.5)

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
    mock_thread = threading.Thread(target=mock_srv.serve_forever, daemon=True)
    mock_thread.start()
    try:
        host, port = mock_srv.server_address
        tr = HttpCanvasTransport(f"http://{host}:{port}", default_timeout=0.1)

        with pytest.raises(BridgeError):
            tr.health()
        with pytest.raises(BridgeError) as e504:
            tr.execute("gateway_timeout")
        assert e504.value.code == "BRIDGE_TIMEOUT"
        with pytest.raises(BridgeError):
            tr.execute("server_error")
        with pytest.raises(BridgeError):
            tr.execute("list_json")
        with pytest.raises(BridgeError) as ehang:
            tr.execute("hang", timeout=0.05)
        assert ehang.value.code == "BRIDGE_TIMEOUT"
    finally:
        mock_srv.shutdown()
        mock_srv.server_close()
        mock_thread.join(timeout=2.0)


def test_rpc_server_canvas_transport_roundtrip_and_errors() -> None:
    with pytest.raises(ValidationError):
        RpcServerCanvasTransport("not-a-server")  # type: ignore[arg-type]

    with LiveDesktopStub() as stub:
        with pytest.raises(ValidationError):
            RpcServerCanvasTransport(stub.server, bridge="bad")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            RpcServerCanvasTransport(stub.server, default_timeout=0)

        tr = RpcServerCanvasTransport(stub.server, default_timeout=5.0)
        health = tr.health()
        assert health.ok is True
        assert health.canvas_connected is True
        assert "eda.verify_manifest" in health.methods

        assert tr.execute("ping")["ok"] is True
        assert isinstance(tr.call_rpc("sys.get_version"), str)

        with pytest.raises(BridgeError):
            tr.execute("unsupported_canvas_action")
        with pytest.raises(BridgeError):
            tr.call_rpc("missing.method")

        tr.close()
        with pytest.raises(BridgeError) as closed_exc:
            tr.execute("ping")
        assert closed_exc.value.code == "BRIDGE_CLOSED"

    with SYS_RpcServer(SYS_Bridge(), host="127.0.0.1", port=0) as silent_srv:
        silent_tr = RpcServerCanvasTransport(silent_srv, default_timeout=0.15)
        with pytest.raises(BridgeError) as timeout_exc:
            silent_tr.execute("ping")
        assert timeout_exc.value.code == "BRIDGE_TIMEOUT"


def test_http_canvas_transport_wraps_os_and_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = HttpCanvasTransport(base_url="http://127.0.0.1:8765", default_timeout=2.0)

    def _raise_abort(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionAbortedError(10053, "An established connection was aborted")

    monkeypatch.setattr(urllib.request, "urlopen", _raise_abort)
    with pytest.raises(BridgeError, match="Bridge connection error"):
        transport.health()

    def _raise_disconnected(*args: Any, **kwargs: Any) -> Any:
        raise http.client.RemoteDisconnected("Remote end closed connection without response")

    monkeypatch.setattr(urllib.request, "urlopen", _raise_disconnected)
    with pytest.raises(BridgeError, match="Bridge connection error") as caught:
        transport.execute("ping")
    assert caught.value.details["action"] == "ping"
    assert caught.value.details["path"] == "/canvas/enqueue"
    assert isinstance(caught.value.__cause__, http.client.RemoteDisconnected)
