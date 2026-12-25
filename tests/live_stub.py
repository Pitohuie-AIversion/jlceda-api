"""Deterministic in-process EasyEDA Pro 4.1.128 canvas bridge simulator for offline tests.

Runs a real ``SYS_RpcServer(SYS_Bridge(), host="127.0.0.1", port=0)`` paired with
a background polling worker thread that long-polls ``GET /canvas/poll`` and posts
results to ``POST /canvas/result``.
"""

from __future__ import annotations

import base64
import io
import json
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass, field
from typing import Any, Literal

from jlceda import eda
from jlceda.sys.bridge import SYS_Bridge
from jlceda.sys.rpc_server import SYS_RpcServer

_FORBIDDEN_PATH_PARTS = frozenset({"__proto__", "prototype", "constructor"})
_UNSET: Any = object()
_VALID_REGION_LAYERS = frozenset({1, 2, 12} | set(range(15, 45)))
_VALID_NET_FLAG_IDS = frozenset({"Power", "Ground", "AnalogGround", "ProtectGround"})
_VALID_NET_PORT_DIRS = frozenset({"IN", "OUT", "BI"})
_VALID_COPPER_COUNTS = frozenset({2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 26, 28, 30, 32})

_MINIMAL_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
    b"\x00\x00\x00\x0bIDATx\x9cc`\x00\x02\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_minimal_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_minimal_pdf_bytes(title: str) -> bytes:
    safe = title.replace("(", "[").replace(")", "]")
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >> endobj\n"
        + f"% {safe}\n".encode("ascii", errors="replace")
        + b"xref\n0 4\n0000000000 65535 f \n"
        b"trailer << /Size 4 /Root 1 0 R >>\nstartxref\n0\n%%EOF\n"
    )


def _unwrap_polygon(poly_or_source: Any) -> list[Any]:
    if isinstance(poly_or_source, dict) and "__polygon__" in poly_or_source:
        src = poly_or_source.get("source", [])
        return list(src) if isinstance(src, list) else []
    if isinstance(poly_or_source, list):
        return list(poly_or_source)
    raise ValueError("Expected IPCB_Polygon / IPCB_ComplexPolygon instance")


def _serialize_result(value: Any, _seen: set[int] | None = None) -> Any:
    if value is None:
        return None
    if isinstance(value, (bool, int, float, str)):
        return value
    if _seen is None:
        _seen = set()
    obj_id = id(value)
    if obj_id in _seen:
        return None
    if isinstance(value, list):
        _seen.add(obj_id)
        try:
            return [_serialize_result(item, _seen) for item in value]
        finally:
            _seen.remove(obj_id)
    if isinstance(value, tuple):
        _seen.add(obj_id)
        try:
            return [_serialize_result(item, _seen) for item in value]
        finally:
            _seen.remove(obj_id)
    if isinstance(value, dict):
        if value.get("__polygon__"):
            return {"source": _serialize_result(value.get("source", []), _seen)}
        _seen.add(obj_id)
        try:
            return {
                str(k): _serialize_result(v, _seen)
                for k, v in value.items()
                if not str(k).startswith("__internal_")
            }
        finally:
            _seen.remove(obj_id)
    return value


def _normalize_id_list(primitive_ids: Any) -> list[str]:
    if isinstance(primitive_ids, str):
        return [primitive_ids]
    if isinstance(primitive_ids, dict):
        pid = primitive_ids.get("primitiveId")
        return [str(pid)] if pid else []
    if isinstance(primitive_ids, (list, tuple)):
        out: list[str] = []
        for item in primitive_ids:
            if isinstance(item, dict):
                pid = item.get("primitiveId")
                if pid:
                    out.append(str(pid))
            elif item is not None:
                out.append(str(item))
        return out
    return []


def _extract_wire_pairs(line: Any) -> list[list[float]]:
    if not isinstance(line, list) or not line:
        raise ValueError("WIRE_GEOMETRY_INVALID: line must be a non-empty list")
    if isinstance(line[0], (int, float)):
        if len(line) < 4 or len(line) % 2 != 0:
            raise ValueError("WIRE_GEOMETRY_INVALID: flat coordinate array must have >= 4 even numbers")
        return [[float(x) for x in line]]
    segments: list[list[float]] = []
    for seg in line:
        if not isinstance(seg, list) or len(seg) < 4 or len(seg) % 2 != 0:
            raise ValueError("WIRE_GEOMETRY_INVALID: segment must have >= 4 even numbers")
        segments.append([float(x) for x in seg])
    return segments


def _validate_orthogonal_wire(line: Any) -> list[list[float]]:
    segments = _extract_wire_pairs(line)
    for seg in segments:
        for idx in range(0, len(seg) - 2, 2):
            x0, y0 = seg[idx], seg[idx + 1]
            x1, y1 = seg[idx + 2], seg[idx + 3]
            dx = abs(x1 - x0)
            dy = abs(y1 - y0)
            if dx > 1e-6 and dy > 1e-6:
                raise ValueError(
                    f"WIRE_GEOMETRY_INVALID: diagonal wire segment ({x0}, {y0}) -> ({x1}, {y1}) is not allowed"
                )
    return segments


def _validate_pad_shape(pad_shape: Any) -> None:
    if pad_shape is None:
        return
    if not isinstance(pad_shape, (list, tuple)) or not pad_shape:
        raise ValueError(f"Invalid pad shape tuple: {pad_shape!r}")
    kind = str(pad_shape[0]).upper()
    if kind == "RECT":
        if len(pad_shape) != 4:
            raise ValueError(f"RECT pad shape must have 4 elements ['RECT', w, h, r], got {pad_shape!r}")
    elif kind in ("ELLIPSE", "OVAL"):
        if len(pad_shape) != 3:
            raise ValueError(f"{kind} pad shape must have 3 elements [{kind!r}, w, h], got {pad_shape!r}")
    elif kind == "POLYGON":
        if len(pad_shape) < 2:
            raise ValueError(f"POLYGON pad shape must include polygon source, got {pad_shape!r}")
    else:
        raise ValueError(f"Unsupported pad shape kind {kind!r}")


@dataclass
class _StubSchematicPage:
    uuid: str
    schematic_uuid: str
    name: str
    tab_id: str
    components: dict[str, dict[str, Any]] = field(default_factory=dict)
    attributes: dict[str, dict[str, Any]] = field(default_factory=dict)
    wires: dict[str, dict[str, Any]] = field(default_factory=dict)
    texts: dict[str, dict[str, Any]] = field(default_factory=dict)
    rectangles: dict[str, dict[str, Any]] = field(default_factory=dict)
    circles: dict[str, dict[str, Any]] = field(default_factory=dict)
    arcs: dict[str, dict[str, Any]] = field(default_factory=dict)
    polygons: dict[str, dict[str, Any]] = field(default_factory=dict)
    buses: dict[str, dict[str, Any]] = field(default_factory=dict)
    selected_ids: list[str] = field(default_factory=list)
    save_count: int = 0
    last_navigation: tuple[float, float] | None = None


@dataclass
class _StubPcbBoard:
    uuid: str
    name: str
    tab_id: str
    copper_layers: int = 2
    current_layer: int = 1
    layers: dict[int, dict[str, Any]] = field(default_factory=dict)
    components: dict[str, dict[str, Any]] = field(default_factory=dict)
    lines: dict[str, dict[str, Any]] = field(default_factory=dict)
    arcs: dict[str, dict[str, Any]] = field(default_factory=dict)
    pads: dict[str, dict[str, Any]] = field(default_factory=dict)
    vias: dict[str, dict[str, Any]] = field(default_factory=dict)
    polylines: dict[str, dict[str, Any]] = field(default_factory=dict)
    pours: dict[str, dict[str, Any]] = field(default_factory=dict)
    regions: dict[str, dict[str, Any]] = field(default_factory=dict)
    strings: dict[str, dict[str, Any]] = field(default_factory=dict)
    selected_ids: list[str] = field(default_factory=list)
    selected_nets: set[str] = field(default_factory=set)
    highlighted_nets: set[str] = field(default_factory=set)
    save_count: int = 0
    last_navigation: tuple[float, float] | None = None

    def __post_init__(self) -> None:
        if not self.layers:
            self.layers = _default_pcb_layers(self.copper_layers)


def _default_pcb_layers(copper_layers: int = 2) -> dict[int, dict[str, Any]]:
    defs = [
        (1, "TopLayer", "SIGNAL", "#FF0000", 1),
        (2, "BottomLayer", "SIGNAL", "#0000FF", 1),
        (3, "TopSilkscreen", "SILK", "#FFFF00", 1),
        (4, "BottomSilkscreen", "SILK", "#808000", 1),
        (5, "TopSolderMask", "SOLDER_MASK", "#800080", 1),
        (6, "BottomSolderMask", "SOLDER_MASK", "#800080", 1),
        (7, "TopPasteMask", "PASTE_MASK", "#808080", 1),
        (8, "BottomPasteMask", "PASTE_MASK", "#808080", 1),
        (9, "TopAssembly", "ASSEMBLY", "#008080", 1),
        (10, "BottomAssembly", "ASSEMBLY", "#008080", 1),
        (11, "BoardOutline", "OUTLINE", "#FF00FF", 1),
        (12, "MultiLayer", "MULTI", "#C0C0C0", 1),
        (13, "Document", "DOCUMENT", "#FFFFFF", 1),
        (15, "Inner1", "SIGNAL", "#008000", 1 if copper_layers >= 4 else 0),
        (16, "Inner2", "SIGNAL", "#800000", 1 if copper_layers >= 4 else 0),
        (17, "Inner3", "SIGNAL", "#008080", 1 if copper_layers >= 6 else 0),
        (18, "Inner4", "SIGNAL", "#808000", 1 if copper_layers >= 6 else 0),
        (47, "Hole", "HOLE", "#C0C0C0", 1),
    ]
    return {
        lid: {
            "id": lid,
            "name": name,
            "type": ltype,
            "color": color,
            "transparency": 0.0,
            "inactiveColor": color,
            "inactiveTransparency": 0.5,
            "layerStatus": status,
            "locked": False,
        }
        for lid, name, ltype, color, status in defs
    }


def _default_system_catalog() -> list[dict[str, Any]]:
    lib_uuid = "sys-lib-uuid-0001"
    return [
        {
            "uuid": "dev-r-0603",
            "libraryUuid": lib_uuid,
            "name": "R_0603",
            "symbolUuid": "sym-r-0603",
            "symbolName": "R_0603",
            "footprintUuid": "fp-0603",
            "footprintName": "R0603",
            "lcscPart": "C25804",
            "supplierId": "C25804",
            "otherProperty": {"Value": "1k", "Supplier Part": "C25804"},
        },
        {
            "uuid": "dev-c-0603",
            "libraryUuid": lib_uuid,
            "name": "C_0603",
            "symbolUuid": "sym-c-0603",
            "symbolName": "C_0603",
            "footprintUuid": "fp-0603",
            "footprintName": "C0603",
            "lcscPart": "C14663",
            "supplierId": "C14663",
            "otherProperty": {"Value": "100nF", "Supplier Part": "C14663"},
        },
        {
            "uuid": "dev-led-0603",
            "libraryUuid": lib_uuid,
            "name": "LED_0603",
            "symbolUuid": "sym-led-0603",
            "symbolName": "LED_0603",
            "footprintUuid": "fp-led-0603",
            "footprintName": "LED0603",
            "lcscPart": "C2286",
            "supplierId": "C2286",
            "otherProperty": {"Value": "RED", "Supplier Part": "C2286"},
        },
        {
            "uuid": "dev-ams1117",
            "libraryUuid": lib_uuid,
            "name": "AMS1117-3.3",
            "symbolUuid": "sym-ams1117",
            "symbolName": "AMS1117-3.3",
            "footprintUuid": "fp-sot223",
            "footprintName": "SOT-223",
            "lcscPart": "C6186",
            "supplierId": "C6186",
            "otherProperty": {"Value": "3.3V", "Supplier Part": "C6186"},
        },
    ]


def _default_footprint_catalog() -> list[dict[str, Any]]:
    lib_uuid = "sys-lib-uuid-0001"
    return [
        {
            "uuid": "fp-0603",
            "libraryUuid": lib_uuid,
            "ordinal": 1,
            "name": "R0603",
            "description": "0603 SMD Resistor Footprint",
            "updateTimestamp": 1700000000,
            "ascription": "system",
            "lastModifiedBy": "lcsc",
        },
        {
            "uuid": "fp-sot223",
            "libraryUuid": lib_uuid,
            "ordinal": 2,
            "name": "SOT-223",
            "description": "SOT-223 LDO Footprint",
            "updateTimestamp": 1700000000,
            "ascription": "system",
            "lastModifiedBy": "lcsc",
        },
        {
            "uuid": "fp-qfn24",
            "libraryUuid": lib_uuid,
            "ordinal": 3,
            "name": "QFN-24_4x4",
            "description": "QFN-24 0.5mm pitch",
            "updateTimestamp": 1700000000,
            "ascription": "system",
            "lastModifiedBy": "lcsc",
        },
    ]


def _default_symbol_catalog() -> list[dict[str, Any]]:
    lib_uuid = "sys-lib-uuid-0001"
    return [
        {
            "uuid": "sym-r-0603",
            "libraryUuid": lib_uuid,
            "ordinal": 1,
            "name": "R_0603",
            "type": 2,
            "description": "Resistor Symbol",
            "updateTimestamp": 1700000000,
            "ascription": "system",
            "lastModifiedBy": "lcsc",
        },
        {
            "uuid": "sym-c-0603",
            "libraryUuid": lib_uuid,
            "ordinal": 2,
            "name": "C_0603",
            "type": 2,
            "description": "Capacitor Symbol",
            "updateTimestamp": 1700000000,
            "ascription": "system",
            "lastModifiedBy": "lcsc",
        },
        {
            "uuid": "sym-ams1117",
            "libraryUuid": lib_uuid,
            "ordinal": 3,
            "name": "AMS1117-3.3",
            "type": 2,
            "description": "LDO Voltage Regulator",
            "updateTimestamp": 1700000000,
            "ascription": "system",
            "lastModifiedBy": "lcsc",
        },
    ]


class _ApiNamespace:
    """Simple attribute namespace resolved by ``invoke_api``."""

    def __init__(self, mapping: dict[str, Any]) -> None:
        for k, v in mapping.items():
            setattr(self, k, v)


class LiveDesktopStub:
    """Deterministic in-process EasyEDA Pro 4.1.128 desktop canvas simulator.

    Wraps a real ``SYS_RpcServer`` and runs a background worker thread polling
    ``/canvas/poll`` and posting ``/canvas/result`` so ``HttpCanvasTransport``,
    ``RpcServerCanvasTransport``, and ``LiveEdaClient`` can be tested end-to-end
    offline without a desktop GUI process.
    """

    def __init__(
        self,
        *,
        bridge: SYS_Bridge | None = None,
        token: str | None = None,
        project_name: str = "DemoProject",
        sch_name: str = "Main",
        pcb_name: str = "MainPCB",
        copper_layers: int = 2,
    ) -> None:
        self._lock = threading.RLock()
        self._seq = 0
        self.bridge = bridge if bridge is not None else eda.sys_Bridge
        self.token = token
        self.server = SYS_RpcServer(self.bridge, host="127.0.0.1", port=0, token=token)

        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None

        # Configurable simulation flags
        self.project_open: bool = True
        self.sch_drc_mode: Literal["pass", "warn", "error"] = "pass"
        self.pcb_drc_mode: Literal["pass", "warn", "error"] = "pass"
        self.custom_sch_drc_errors: list[dict[str, Any]] | None = None
        self.custom_pcb_drc_groups: list[dict[str, Any]] | None = None
        self.offline_library: bool = False
        self.offline_library_raises: bool = False
        self.batch_search_unsupported: bool = False
        self.unsupported_canvas_actions: set[str] = set()
        self.omit_library_uuid_in_search: bool = False
        self.sch_pdf_unsupported: bool = False
        self.stale_modify_returns: bool = False
        self.allow_source_net_label_remove: bool = True

        # Observable history
        self.toasts: list[str] = []
        self.executed_actions: list[tuple[str, dict[str, Any]]] = []

        # Project / documents state
        self.project_uuid = "proj-stub-0001"
        self.project_name = project_name
        self.project_friendly_name = project_name
        self.project_description = "Deterministic EasyEDA Pro 4.1.128 Stub Project"
        self.system_library_uuid = "sys-lib-uuid-0001"
        self.catalog_devices: list[dict[str, Any]] = _default_system_catalog()
        self.catalog_footprints: list[dict[str, Any]] = _default_footprint_catalog()
        self.catalog_symbols: list[dict[str, Any]] = _default_symbol_catalog()

        self.schematics: dict[str, dict[str, Any]] = {}
        self.sch_pages: dict[str, _StubSchematicPage] = {}
        self.pcbs: dict[str, _StubPcbBoard] = {}
        self.boards: dict[str, dict[str, Any]] = {}
        self.tabs: dict[str, tuple[int, str]] = {}  # tab_id -> (doc_type, doc_uuid)

        sch_uuid = "sch-stub-0001"
        page_uuid = "page-stub-0001"
        pcb_uuid = "pcb-stub-0001"
        page = _StubSchematicPage(
            uuid=page_uuid,
            schematic_uuid=sch_uuid,
            name="P1",
            tab_id="tab-sch-1",
        )
        board = _StubPcbBoard(
            uuid=pcb_uuid,
            name=pcb_name,
            tab_id="tab-pcb-1",
            copper_layers=copper_layers,
        )
        self.sch_pages[page_uuid] = page
        self.schematics[sch_uuid] = {
            "itemType": "SCHEMATIC",
            "uuid": sch_uuid,
            "name": sch_name,
            "parentProjectUuid": self.project_uuid,
            "parentBoardName": pcb_name,
            "page": [{"uuid": page_uuid, "name": "P1"}],
        }
        self.pcbs[pcb_uuid] = board
        self.boards[pcb_name] = {
            "itemType": "BOARD",
            "name": pcb_name,
            "parentProjectUuid": self.project_uuid,
            "schematic": self.schematics[sch_uuid],
            "pcb": {
                "itemType": "PCB",
                "uuid": pcb_uuid,
                "name": pcb_name,
                "parentProjectUuid": self.project_uuid,
                "parentBoardName": pcb_name,
            },
        }
        self.tabs[page.tab_id] = (1, page_uuid)
        self.tabs[board.tab_id] = (3, pcb_uuid)
        self.active_sch_page_uuid: str = page_uuid
        self.active_pcb_uuid: str = pcb_uuid
        self.active_tab_id: str | None = board.tab_id

        self._api_root = self._build_api_root()

    @property
    def url(self) -> str:
        return self.server.url

    @property
    def active_sch_page(self) -> _StubSchematicPage:
        return self.sch_pages[self.active_sch_page_uuid]

    @property
    def active_pcb_doc(self) -> _StubPcbBoard:
        return self.pcbs[self.active_pcb_uuid]

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def set_sch_drc_mode(
        self,
        mode: Literal["pass", "warn", "error"],
        *,
        custom_errors: list[dict[str, Any]] | None = None,
    ) -> None:
        with self._lock:
            self.sch_drc_mode = mode
            self.custom_sch_drc_errors = custom_errors

    def set_pcb_drc_mode(
        self,
        mode: Literal["pass", "warn", "error"],
        *,
        custom_groups: list[dict[str, Any]] | None = None,
    ) -> None:
        with self._lock:
            self.pcb_drc_mode = mode
            self.custom_pcb_drc_groups = custom_groups

    def set_offline_library(self, offline: bool, *, raises: bool = False) -> None:
        with self._lock:
            self.offline_library = offline
            self.offline_library_raises = raises

    def set_project_open(self, is_open: bool) -> None:
        with self._lock:
            self.project_open = is_open

    def seed_device(self, item: dict[str, Any]) -> None:
        with self._lock:
            self.catalog_devices.append(dict(item))

    def seed_sch_attribute(
        self,
        *,
        key: str,
        value: str,
        x: float = 0.0,
        y: float = 0.0,
        parent_primitive_id: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            pid = self._next_id("sch-attr")
            item = {
                "primitiveId": pid,
                "primitiveType": "Attribute",
                "key": str(key),
                "value": str(value),
                "parentPrimitiveId": str(parent_primitive_id),
                "x": float(x),
                "y": float(y),
            }
            self.active_sch_page.attributes[pid] = item
            return dict(item)

    def start(self) -> str:
        base_url = self.server.start()
        if self._worker_thread is None or not self._worker_thread.is_alive():
            self._stop_event.clear()
            self._worker_thread = threading.Thread(
                target=self._poll_loop,
                name="jlceda-live-stub-poller",
                daemon=True,
            )
            self._worker_thread.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with self.server._canvas_cond:
                if self.server._last_canvas_poll is not None:
                    break
            time.sleep(0.01)
        return base_url

    def stop(self) -> None:
        self._stop_event.set()
        with self.server._canvas_cond:
            self.server._canvas_cond.notify_all()
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=2.0)
        self._worker_thread = None
        self.server.stop()

    def __enter__(self) -> LiveDesktopStub:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def _headers(self, *, has_body: bool) -> dict[str, str]:
        headers: dict[str, str] = {}
        if has_body:
            headers["Content-Type"] = "application/json"
        if self.token is not None:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set() and self.server.is_running:
            poll_url = f"{self.server.url}/canvas/poll?wait=0.2"
            req = urllib.request.Request(
                poll_url,
                headers=self._headers(has_body=False),
                method="GET",
            )
            try:
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    if resp.status == 204:
                        continue
                    cmd = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError:
                continue
            except Exception:
                if self._stop_event.is_set():
                    break
                time.sleep(0.02)
                continue

            cmd_id = cmd.get("id")
            action = cmd.get("action", "")
            params = cmd.get("params") or {}
            try:
                result = self.execute_canvas_command(action, params)
                payload = {"id": cmd_id, "ok": True, "result": result}
            except Exception as exc:
                payload = {"id": cmd_id, "ok": False, "error": str(exc)}

            post_req = urllib.request.Request(
                f"{self.server.url}/canvas/result",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=self._headers(has_body=True),
                method="POST",
            )
            try:
                with urllib.request.urlopen(post_req, timeout=2.0):
                    pass
            except Exception:
                if self._stop_event.is_set():
                    break

    def execute_canvas_command(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        _in_batch: bool = False,
    ) -> Any:
        args_dict = dict(params or {})
        with self._lock:
            self.executed_actions.append((action, args_dict))
            if action in self.unsupported_canvas_actions:
                raise ValueError(f"Unsupported canvas action: {action}")
            if action == "ping":
                return {"ok": True, "client": "easyeda-pro-stub", "has_eda": True}
            if action == "toast":
                msg = str(args_dict.get("message", ""))
                self.toasts.append(msg)
                return {"ok": True, "message": msg, "shown": msg}
            if action == "get_project_info":
                return self._dmt_get_current_project_info()
            if action == "get_current_document":
                return self._dmt_get_current_document_info()
            if action == "get_selected":
                domain = str(args_dict.get("domain", "")).lower()
                if not domain and self.active_tab_id in self.tabs:
                    doc_type, _ = self.tabs[self.active_tab_id]
                    domain = "sch" if doc_type == 1 else "pcb"
                if domain == "sch":
                    return self._sch_get_all_selected()
                if domain == "pcb":
                    return self._pcb_get_all_selected()
                raise ValueError(f"Selection API unavailable for domain: {domain or 'unknown'}")
            if action == "invoke_api":
                api_path = str(args_dict.get("api_path", ""))
                raw_args = args_dict.get("args", [])
                call_args = list(raw_args) if isinstance(raw_args, list) else []
                target = self._resolve_api_target(api_path)
                return _serialize_result(target(*call_args))
            if action == "create_polygon_primitive":
                api_path = str(args_dict.get("api_path", ""))
                poly_src = args_dict.get("polygon_source")
                is_complex = bool(args_dict.get("complex", False))
                if not isinstance(poly_src, list) or not poly_src:
                    raise ValueError("polygon_source must be a non-empty coordinate array")
                if isinstance(poly_src[0], list):
                    if not all(isinstance(part, list) and len(part) >= 5 for part in poly_src):
                        raise ValueError("2D polygon_source entries must have >= 5 items")
                elif len(poly_src) < 5:
                    raise ValueError("polygon_source must be a coordinate array with >= 5 items")
                poly_obj = (
                    self._pcb_create_complex_polygon(poly_src)
                    if is_complex
                    else self._pcb_create_polygon(poly_src)
                )
                before = list(args_dict.get("args_before") or [])
                after = list(args_dict.get("args_after") or [])
                target = self._resolve_api_target(api_path)
                return _serialize_result(target(*before, poly_obj, *after))
            if action == "modify_polygon_primitive":
                api_path = str(args_dict.get("api_path", ""))
                primitive_id = str(args_dict.get("primitive_id", ""))
                prop = dict(args_dict.get("property") or {})
                poly_src = args_dict.get("polygon_source")
                if poly_src is not None:
                    if not isinstance(poly_src, list) or not poly_src:
                        raise ValueError("polygon_source must be a non-empty coordinate array")
                    if isinstance(poly_src[0], list):
                        if not all(isinstance(part, list) and len(part) >= 5 for part in poly_src):
                            raise ValueError("2D polygon_source entries must have >= 5 items")
                    elif len(poly_src) < 5:
                        raise ValueError("polygon_source must be a coordinate array with >= 5 items")
                    is_complex = bool(args_dict.get("complex", False))
                    poly_field = str(args_dict.get("polygon_field") or "polygon")
                    prop[poly_field] = (
                        self._pcb_create_complex_polygon(poly_src)
                        if is_complex
                        else self._pcb_create_polygon(poly_src)
                    )
                target = self._resolve_api_target(api_path)
                return _serialize_result(target(primitive_id, prop))
            if action == "export_file":
                api_path = str(args_dict.get("api_path", ""))
                raw_args = args_dict.get("args", [])
                call_args = list(raw_args) if isinstance(raw_args, list) else []
                target = self._resolve_api_target(api_path)
                exported = target(*call_args)
                if exported is None:
                    raise ValueError("Export returned empty result")
                return exported
            if action == "search_native_library":
                return self._canvas_search_native_library(args_dict)
            if action == "place_native_component":
                return self._canvas_place_native_component(args_dict)
            if action == "batch":
                if _in_batch:
                    raise ValueError("Nested batch action is forbidden")
                commands = args_dict.get("commands")
                if not isinstance(commands, list):
                    raise ValueError("batch.commands must be a list")
                stop_on_error = bool(args_dict.get("stop_on_error", True))
                results: list[dict[str, Any]] = []
                for sub in commands:
                    if not isinstance(sub, dict):
                        entry = {"ok": False, "error": "Invalid batch command entry"}
                        results.append(entry)
                        if stop_on_error:
                            break
                        continue
                    sub_action = str(sub.get("action", ""))
                    if sub_action == "batch":
                        entry = {"ok": False, "error": "Nested batch action is forbidden"}
                        results.append(entry)
                        if stop_on_error:
                            break
                        continue
                    sub_params = sub.get("params") or {}
                    try:
                        sub_res = self.execute_canvas_command(
                            sub_action, sub_params, _in_batch=True
                        )
                        results.append({"ok": True, "result": sub_res})
                    except Exception as exc:
                        results.append({"ok": False, "error": str(exc)})
                        if stop_on_error:
                            break
                return {"results": results}
            raise ValueError(f"Unsupported canvas action: {action}")

    def _resolve_api_target(self, api_path: str) -> Any:
        parts = [p for p in api_path.split(".") if p]
        if len(parts) < 2 or any(p in _FORBIDDEN_PATH_PARTS for p in parts):
            raise ValueError(f"Invalid api_path: {api_path}")
        cur: Any = self._api_root
        for part in parts:
            if cur is None or not hasattr(cur, part):
                raise ValueError(f"API path not found: {api_path}")
            cur = getattr(cur, part)
        if not callable(cur):
            raise ValueError(f"Target is not callable: {api_path}")
        return cur

    # ------------------------------------------------------------------
    # Generic CRUD helpers for SCH & PCB collections
    # ------------------------------------------------------------------
    @staticmethod
    def _crud_get(store: dict[str, dict[str, Any]], primitive_ids: Any) -> Any:
        if isinstance(primitive_ids, str):
            item = store.get(primitive_ids)
            return dict(item) if item is not None else None
        if isinstance(primitive_ids, (list, tuple)):
            return [dict(store[str(pid)]) for pid in primitive_ids if str(pid) in store]
        return None

    @staticmethod
    def _crud_delete(store: dict[str, dict[str, Any]], primitive_ids: Any) -> bool:
        ids = _normalize_id_list(primitive_ids)
        for pid in ids:
            store.pop(pid, None)
        return True

    def _crud_modify(
        self,
        store: dict[str, dict[str, Any]],
        primitive_id: Any,
        prop: dict[str, Any],
    ) -> dict[str, Any] | None:
        pid = primitive_id.get("primitiveId") if isinstance(primitive_id, dict) else str(primitive_id)
        if pid not in store:
            return None
        target = store[pid]
        before = dict(target)
        for key, value in dict(prop).items():
            if key == "otherProperty" and isinstance(value, dict) and isinstance(target.get("otherProperty"), dict):
                merged_other = dict(target["otherProperty"])
                merged_other.update(value)
                target["otherProperty"] = merged_other
            elif key in ("polygon", "complexPolygon") and isinstance(value, dict) and value.get("__polygon__"):
                src = list(value.get("source", []))
                target[key] = {"__polygon__": True, "source": src}
                target["source"] = src
            else:
                target[key] = value
        return before if self.stale_modify_returns else dict(target)

    # ------------------------------------------------------------------
    # DMT / Project / Document / Library methods
    # ------------------------------------------------------------------
    def _dmt_get_current_project_info(self) -> dict[str, Any] | None:
        if not self.project_open:
            return None
        items = list(self.boards.values())
        return {
            "itemType": "PROJECT",
            "uuid": self.project_uuid,
            "name": self.project_name,
            "friendlyName": self.project_friendly_name,
            "description": self.project_description,
            "teamUuid": "team-stub-0001",
            "data": items,
            "items": items,
        }

    def _dmt_get_current_document_info(self) -> dict[str, Any] | None:
        if not self.project_open or not self.active_tab_id:
            return None
        info = self.tabs.get(self.active_tab_id)
        if info is None:
            return None
        doc_type, doc_uuid = info
        name = (
            self.sch_pages[doc_uuid].name
            if doc_type == 1 and doc_uuid in self.sch_pages
            else self.pcbs[doc_uuid].name
            if doc_type == 3 and doc_uuid in self.pcbs
            else ""
        )
        return {
            "uuid": doc_uuid,
            "documentType": doc_type,
            "tabId": self.active_tab_id,
            "parentProjectUuid": self.project_uuid,
            "name": name,
        }

    def _dmt_create_schematic(self, board_name: str | None = None) -> str:
        sch_uuid = self._next_id("sch")
        page_uuid = self._next_id("page")
        tab_id = self._next_id("tab-sch")
        page = _StubSchematicPage(uuid=page_uuid, schematic_uuid=sch_uuid, name="P1", tab_id=tab_id)
        self.sch_pages[page_uuid] = page
        self.tabs[tab_id] = (1, page_uuid)
        self.schematics[sch_uuid] = {
            "itemType": "SCHEMATIC",
            "uuid": sch_uuid,
            "name": board_name or f"Schematic_{sch_uuid}",
            "parentProjectUuid": self.project_uuid,
            "parentBoardName": board_name,
            "page": [{"uuid": page_uuid, "name": "P1"}],
        }
        return sch_uuid

    def _dmt_create_schematic_page(self, schematic_uuid: str) -> str | None:
        sch = self.schematics.get(schematic_uuid)
        if sch is None:
            return None
        page_uuid = self._next_id("page")
        tab_id = self._next_id("tab-sch")
        page_num = len(sch["page"]) + 1
        page_name = f"P{page_num}"
        page = _StubSchematicPage(
            uuid=page_uuid, schematic_uuid=schematic_uuid, name=page_name, tab_id=tab_id
        )
        self.sch_pages[page_uuid] = page
        self.tabs[tab_id] = (1, page_uuid)
        sch["page"].append({"uuid": page_uuid, "name": page_name})
        return page_uuid

    def _dmt_create_pcb(self, board_name: str | None = None) -> str:
        pcb_uuid = self._next_id("pcb")
        tab_id = self._next_id("tab-pcb")
        name = board_name or f"PCB_{pcb_uuid}"
        board = _StubPcbBoard(uuid=pcb_uuid, name=name, tab_id=tab_id)
        self.pcbs[pcb_uuid] = board
        self.tabs[tab_id] = (3, pcb_uuid)
        return pcb_uuid

    def _dmt_create_board(
        self, schematic_uuid: str | None = None, pcb_uuid: str | None = None
    ) -> str | None:
        if schematic_uuid is not None and schematic_uuid not in self.schematics:
            return None
        if pcb_uuid is not None and pcb_uuid not in self.pcbs:
            return None
        sch_uuid = schematic_uuid or self._dmt_create_schematic()
        target_pcb_uuid = pcb_uuid or self._dmt_create_pcb()
        board_name = self.pcbs[target_pcb_uuid].name
        self.schematics[sch_uuid]["parentBoardName"] = board_name
        self.boards[board_name] = {
            "itemType": "BOARD",
            "name": board_name,
            "parentProjectUuid": self.project_uuid,
            "schematic": self.schematics[sch_uuid],
            "pcb": {
                "itemType": "PCB",
                "uuid": target_pcb_uuid,
                "name": board_name,
                "parentProjectUuid": self.project_uuid,
                "parentBoardName": board_name,
            },
        }
        return board_name

    def _dmt_open_document(self, document_uuid: str, split_screen_id: str | None = None) -> str | None:
        if document_uuid in self.sch_pages:
            page = self.sch_pages[document_uuid]
            self.active_sch_page_uuid = page.uuid
            self.active_tab_id = page.tab_id
            return page.tab_id
        if document_uuid in self.pcbs:
            board = self.pcbs[document_uuid]
            self.active_pcb_uuid = board.uuid
            self.active_tab_id = board.tab_id
            return board.tab_id
        return None

    def _dmt_activate_document(self, tab_id: str) -> bool:
        entry = self.tabs.get(tab_id)
        if entry is None:
            return False
        doc_type, doc_uuid = entry
        self.active_tab_id = tab_id
        if doc_type == 1:
            self.active_sch_page_uuid = doc_uuid
        elif doc_type == 3:
            self.active_pcb_uuid = doc_uuid
        return True

    def _dmt_wait_for_document_ready(self, doc_or_tab: str, timeout_ms: int = 5000) -> bool:
        return (
            doc_or_tab in self.sch_pages
            or doc_or_tab in self.pcbs
            or doc_or_tab in self.tabs
        )

    def _lib_format_item(self, item: dict[str, Any]) -> dict[str, Any]:
        out = dict(item)
        if self.omit_library_uuid_in_search:
            out.pop("libraryUuid", None)
        return out

    def _lib_get_by_lcsc_ids(
        self, lcsc_ids: str | list[str], library_uuid: str | None = None, allow_multi: bool = False
    ) -> Any:
        if self.offline_library:
            if self.offline_library_raises:
                raise RuntimeError("LIB_OFFLINE_UNSUPPORTED")
            return [] if isinstance(lcsc_ids, list) or allow_multi else None
        wanted = [lcsc_ids] if isinstance(lcsc_ids, str) else list(lcsc_ids)
        wanted_upper = {w.strip().upper() for w in wanted}
        matches = [
            self._lib_format_item(dev)
            for dev in self.catalog_devices
            if str(dev.get("lcscPart", "")).upper() in wanted_upper
        ]
        if isinstance(lcsc_ids, str) and not allow_multi:
            return matches[0] if matches else None
        return matches

    def _lib_search(
        self,
        key: str,
        library_uuid: str | None = None,
        classification: Any = None,
        symbol_type: Any = None,
        items_of_page: int = 20,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        if self.offline_library:
            if self.offline_library_raises:
                raise RuntimeError("LIB_OFFLINE_UNSUPPORTED")
            return []
        q = key.strip().lower()
        matches = [
            self._lib_format_item(dev)
            for dev in self.catalog_devices
            if not q
            or q in str(dev.get("name", "")).lower()
            or q in str(dev.get("lcscPart", "")).lower()
            or q in str(dev.get("footprintName", "")).lower()
        ]
        return matches[: max(1, int(items_of_page))]

    def _lib_batch_search_devices(self, options: dict[str, Any]) -> list[dict[str, Any]]:
        if self.offline_library or self.batch_search_unsupported:
            raise RuntimeError("UNSUPPORTED: batchSearchDevices is unavailable in offline mode")
        raw_queries = options.get("queries") if isinstance(options, dict) else []
        if not isinstance(raw_queries, list):
            return []
        groups: list[dict[str, Any]] = []
        for q_entry in raw_queries[:100]:
            if not isinstance(q_entry, dict):
                continue
            wd = str(q_entry.get("wd") or "").strip()
            if not wd:
                continue
            raw_limit = int(q_entry.get("limit") or 3)
            clamped_limit = max(1, min(10, raw_limit))
            offset = max(0, min(1000, int(q_entry.get("offset") or 0)))
            q_lower = wd.lower()
            all_hits = [
                dev
                for dev in self.catalog_devices
                if q_lower in str(dev.get("name", "")).lower()
                or q_lower in str(dev.get("lcscPart", "")).lower()
                or q_lower in str(dev.get("footprintName", "")).lower()
            ]
            sliced = all_hits[offset : offset + clamped_limit]
            if not sliced:
                continue
            devices_out: list[dict[str, Any]] = []
            for dev in sliced:
                item: dict[str, Any] = {
                    "uuid": dev["uuid"],
                    "title": dev["name"],
                    "displayTitle": dev["name"],
                    "description": str(dev.get("description") or ""),
                    "attributes": dict(dev.get("otherProperty") or {}),
                    "symbol": {
                        "uuid": dev.get("symbolUuid", ""),
                        "title": dev.get("symbolName", ""),
                        "displayTitle": dev.get("symbolName", ""),
                    }
                    if dev.get("symbolUuid")
                    else None,
                    "footprint": {
                        "uuid": dev.get("footprintUuid", ""),
                        "title": dev.get("footprintName", ""),
                        "displayTitle": dev.get("footprintName", ""),
                    }
                    if dev.get("footprintUuid")
                    else None,
                }
                if not self.omit_library_uuid_in_search and dev.get("libraryUuid"):
                    item["libraryUuid"] = dev["libraryUuid"]
                devices_out.append(item)
            groups.append({"wd": wd, "total": len(all_hits), "devices": devices_out})
        return groups

    def _lib_footprint_search(
        self,
        key: str,
        library_uuid: str | None = None,
        classification: Any = None,
        items_of_page: int = 20,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        if self.offline_library:
            if self.offline_library_raises:
                raise RuntimeError("LIB_OFFLINE_UNSUPPORTED")
            return []
        q = key.strip().lower()
        matches = [
            self._lib_format_item(fp)
            for fp in self.catalog_footprints
            if not q
            or q in str(fp.get("name", "")).lower()
            or q in str(fp.get("description", "")).lower()
        ]
        return matches[: max(1, int(items_of_page))]

    def _lib_symbol_search(
        self,
        key: str,
        library_uuid: str | None = None,
        classification: Any = None,
        symbol_type: Any = None,
        items_of_page: int = 20,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        if self.offline_library:
            if self.offline_library_raises:
                raise RuntimeError("LIB_OFFLINE_UNSUPPORTED")
            return []
        q = key.strip().lower()
        matches = [
            self._lib_format_item(sym)
            for sym in self.catalog_symbols
            if not q
            or q in str(sym.get("name", "")).lower()
            or q in str(sym.get("description", "")).lower()
        ]
        return matches[: max(1, int(items_of_page))]

    def _canvas_search_native_library(self, params: dict[str, Any]) -> dict[str, Any]:
        query = str(params.get("query") or "").strip()
        lcsc_part = str(params.get("lcsc_part") or "").strip()
        kind = str(params.get("kind") or "device").strip().lower()
        limit = int(params.get("limit") or 10)
        if kind not in {"device", "footprint", "symbol"}:
            return {
                "ok": False,
                "supported": False,
                "fallback_recommended": True,
                "error": f"Unsupported library search kind: {kind}",
                "items": [],
            }
        if not query and not lcsc_part:
            return {
                "ok": False,
                "supported": False,
                "fallback_recommended": True,
                "error": "query or lcsc_part is required",
                "items": [],
            }
        try:
            sys_lib = self.system_library_uuid
            raw_items: list[dict[str, Any]] = []
            if kind == "device":
                if lcsc_part:
                    found = self._lib_get_by_lcsc_ids(lcsc_part, sys_lib)
                    if isinstance(found, list):
                        raw_items = [dict(x) for x in found if isinstance(x, dict)]
                    elif isinstance(found, dict):
                        raw_items = [dict(found)]
                else:
                    used_batch = False
                    if limit <= 10:
                        try:
                            batch_limit = max(1, min(10, limit))
                            groups = self._lib_batch_search_devices(
                                {"queries": [{"wd": query, "limit": batch_limit}]}
                            )
                            for grp in groups:
                                for dev in grp.get("devices") or []:
                                    if isinstance(dev, dict):
                                        raw_items.append(dict(dev))
                            if raw_items:
                                used_batch = True
                        except Exception:
                            used_batch = False
                    if not used_batch:
                        raw_items = self._lib_search(query, sys_lib, None, None, limit, 1)
            elif kind == "footprint":
                raw_items = self._lib_footprint_search(query or lcsc_part, sys_lib, None, limit, 1)
            else:
                raw_items = self._lib_symbol_search(
                    query or lcsc_part, sys_lib, None, None, limit, 1
                )

            normalized: list[dict[str, Any]] = []
            for entry in raw_items[:limit]:
                item = dict(entry)
                if not item.get("libraryUuid"):
                    item["libraryUuid"] = sys_lib
                if "name" not in item and (item.get("displayTitle") or item.get("title")):
                    item["name"] = item.get("displayTitle") or item.get("title")
                normalized.append(item)
            return {"ok": True, "supported": True, "items": normalized}
        except Exception as exc:
            return {
                "ok": False,
                "supported": False,
                "fallback_recommended": True,
                "error": str(exc),
                "items": [],
            }

    def _canvas_place_native_component(self, params: dict[str, Any]) -> dict[str, Any]:
        domain = str(params.get("domain") or "pcb").strip().lower()
        if domain not in {"sch", "pcb"}:
            return {
                "placed": False,
                "fallback_recommended": True,
                "reason": f"Unsupported domain: {domain}",
            }
        try:
            doc_info = self._dmt_get_current_document_info()
            expected_type = 1 if domain == "sch" else 3
            if not doc_info or doc_info.get("documentType") != expected_type:
                return {
                    "placed": False,
                    "fallback_recommended": True,
                    "reason": "wrong_document_type",
                    "current_document_type": doc_info.get("documentType") if doc_info else None,
                }

            raw_comp = params.get("component")
            comp_ref: dict[str, Any] | None = (
                dict(raw_comp) if isinstance(raw_comp, dict) else None
            )
            if comp_ref is not None:
                if not comp_ref.get("libraryUuid"):
                    comp_ref["libraryUuid"] = self.system_library_uuid
            else:
                lcsc_part = str(params.get("lcsc_part") or "").strip()
                query = str(params.get("query") or "").strip()
                if not lcsc_part and not query:
                    return {
                        "placed": False,
                        "fallback_recommended": True,
                        "reason": "component, lcsc_part, or query is required",
                    }
                search_res = self._canvas_search_native_library(
                    {
                        "kind": "device",
                        "lcsc_part": lcsc_part or None,
                        "query": query or None,
                        "limit": 1,
                    }
                )
                if not search_res.get("ok") or not search_res.get("items"):
                    return {
                        "placed": False,
                        "fallback_recommended": True,
                        "reason": search_res.get("error")
                        or "Component not found in native library",
                    }
                comp_ref = dict(search_res["items"][0])
                if not comp_ref.get("libraryUuid"):
                    comp_ref["libraryUuid"] = self.system_library_uuid

            x = float(params.get("x") or 0.0)
            y = float(params.get("y") or 0.0)
            rotation = float(params.get("rotation") or 0.0)
            designator = params.get("designator")
            value = params.get("value")

            if domain == "sch":
                created = self._sch_comp_create(comp_ref, x, y, None, rotation, False, True, True)
                pid = str(created["primitiveId"])
                if designator is not None or value is not None:
                    patch: dict[str, Any] = {}
                    if designator is not None:
                        patch["designator"] = designator
                    if value is not None:
                        patch["otherProperty"] = {"Value": value}
                    refreshed = self._crud_modify(self.active_sch_page.components, pid, patch)
                    if isinstance(refreshed, dict):
                        created = refreshed
            else:
                layer = int(params.get("layer") or 1)
                created = self._pcb_comp_create(comp_ref, layer, x, y, rotation, False)
                pid = str(created["primitiveId"])
                if designator is not None or value is not None:
                    patch = {}
                    if designator is not None:
                        patch["designator"] = designator
                    if value is not None:
                        patch["otherProperty"] = {"Value": value}
                    refreshed = self._crud_modify(self.active_pcb_doc.components, pid, patch)
                    if isinstance(refreshed, dict):
                        created = refreshed

            return {
                "placed": True,
                "primitiveId": created.get("primitiveId"),
                "designator": created.get("designator") or designator,
                "name": created.get("name") or comp_ref.get("name"),
                "x": created.get("x"),
                "y": created.get("y"),
            }
        except Exception as exc:
            return {
                "placed": False,
                "fallback_recommended": True,
                "reason": str(exc),
            }

    # ------------------------------------------------------------------
    # SCH APIs (0.01 inch / 10 mil coordinates)
    # ------------------------------------------------------------------
    def _sch_comp_get_all(
        self, component_type: Any = _UNSET, all_pages: bool = False
    ) -> list[dict[str, Any]]:
        pages = list(self.sch_pages.values()) if all_pages else [self.active_sch_page]
        out: list[dict[str, Any]] = []
        for pg in pages:
            for item in pg.components.values():
                if component_type is not _UNSET:
                    if component_type is None:
                        if item.get("componentType") is not None:
                            continue
                    elif item.get("componentType") != component_type:
                        continue
                out.append(dict(item))
        return out

    def _sch_comp_create(
        self,
        component: dict[str, Any],
        x: float,
        y: float,
        sub_part_name: str | None = None,
        rotation: float = 0.0,
        mirror: bool = False,
        add_into_bom: bool = True,
        add_into_pcb: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(component, dict) or not component.get("uuid"):
            raise ValueError("sch_PrimitiveComponent.create requires a component dict with uuid")
        pid = self._next_id("sch-comp")
        item = {
            "primitiveId": pid,
            "primitiveType": "Component",
            "componentType": "part",
            "component": dict(component),
            "name": str(component.get("name", "")),
            "designator": str(component.get("designator", "")),
            "x": float(x),
            "y": float(y),
            "subPartName": sub_part_name or "",
            "rotation": float(rotation),
            "mirror": bool(mirror),
            "addIntoBom": bool(add_into_bom),
            "addIntoPcb": bool(add_into_pcb),
            "net": "",
            "supplierId": component.get("supplierId") or component.get("lcscPart"),
            "otherProperty": dict(component.get("otherProperty") or {}),
        }
        self.active_sch_page.components[pid] = item
        return dict(item)

    def _sch_comp_create_net_flag(
        self,
        identification: str,
        net: str,
        x: float,
        y: float,
        rotation: float = 0.0,
        mirror: bool = False,
    ) -> dict[str, Any]:
        if identification not in _VALID_NET_FLAG_IDS:
            raise ValueError(f"Invalid net flag identification {identification!r}")
        pid = self._next_id("sch-flag")
        item = {
            "primitiveId": pid,
            "primitiveType": "Component",
            "componentType": "netflag",
            "identification": identification,
            "name": str(net),
            "designator": "",
            "x": float(x),
            "y": float(y),
            "rotation": float(rotation),
            "mirror": bool(mirror),
            "net": str(net),
            "addIntoBom": False,
            "addIntoPcb": False,
            "otherProperty": {},
        }
        self.active_sch_page.components[pid] = item
        return dict(item)

    def _sch_comp_create_net_port(
        self,
        direction: str,
        net: str,
        x: float,
        y: float,
        rotation: float = 0.0,
        mirror: bool = False,
    ) -> dict[str, Any]:
        if direction not in _VALID_NET_PORT_DIRS:
            raise ValueError(f"Invalid net port direction {direction!r}")
        pid = self._next_id("sch-port")
        item = {
            "primitiveId": pid,
            "primitiveType": "Component",
            "componentType": "netport",
            "direction": direction,
            "name": str(net),
            "designator": "",
            "x": float(x),
            "y": float(y),
            "rotation": float(rotation),
            "mirror": bool(mirror),
            "net": str(net),
            "addIntoBom": False,
            "addIntoPcb": False,
            "otherProperty": {},
        }
        self.active_sch_page.components[pid] = item
        return dict(item)

    def _sch_attr_create_net_label(self, x: float, y: float, net: str) -> dict[str, Any]:
        pid = self._next_id("sch-attr")
        item = {
            "primitiveId": pid,
            "primitiveType": "Attribute",
            "key": "NAME",
            "value": str(net),
            "parentPrimitiveId": "",
            "x": float(x),
            "y": float(y),
        }
        self.active_sch_page.attributes[pid] = item
        return dict(item)

    def _sch_source_remove_net_label(self, opts: dict[str, Any]) -> bool:
        if not self.allow_source_net_label_remove:
            raise RuntimeError("sch_SourcePrimitiveAttribute.removeNetLabel is unavailable")
        if not isinstance(opts, dict):
            return False
        pid = str(opts.get("primitiveId") or "")
        if not pid:
            return False
        page_name = opts.get("pageName")
        target_pages = (
            [pg for pg in self.sch_pages.values() if pg.name == page_name]
            if page_name
            else [self.active_sch_page]
        )
        for pg in target_pages:
            attr = pg.attributes.get(pid)
            if attr is not None and not attr.get("parentPrimitiveId"):
                pg.attributes.pop(pid, None)
                return True
        return False

    def _sch_wire_create(
        self,
        line: Any,
        net: str | None = None,
        color: str | None = None,
        line_width: float | None = None,
        line_type: int | None = None,
    ) -> dict[str, Any]:
        segments = _validate_orthogonal_wire(line)
        pid = self._next_id("sch-wire")
        item = {
            "primitiveId": pid,
            "primitiveType": "Wire",
            "line": segments[0] if len(segments) == 1 else segments,
            "net": net or "",
            "color": color,
            "lineWidth": line_width,
            "lineType": line_type,
        }
        self.active_sch_page.wires[pid] = item
        return dict(item)

    def _sch_wire_get_all(self, net: str | list[str] | None = None) -> list[dict[str, Any]]:
        wires = list(self.active_sch_page.wires.values())
        if net is None:
            return [dict(w) for w in wires]
        allowed = {net} if isinstance(net, str) else set(net)
        return [dict(w) for w in wires if w.get("net") in allowed]

    def _sch_text_create(
        self,
        x: float,
        y: float,
        content: str,
        rotation: float = 0.0,
        text_color: str | None = None,
        font_name: str | None = None,
        font_size: float | None = None,
        bold: bool = False,
        italic: bool = False,
        underline: bool = False,
        align_mode: int = 0,
    ) -> dict[str, Any]:
        pid = self._next_id("sch-text")
        item = {
            "primitiveId": pid,
            "primitiveType": "Text",
            "x": float(x),
            "y": float(y),
            "content": str(content),
            "rotation": float(rotation),
            "textColor": text_color,
            "fontName": font_name,
            "fontSize": float(font_size) if font_size is not None else None,
            "bold": bool(bold),
            "italic": bool(italic),
            "underLine": bool(underline),
            "alignMode": int(align_mode),
        }
        self.active_sch_page.texts[pid] = item
        return dict(item)

    def _sch_rect_create(
        self,
        top_left_x: float,
        top_left_y: float,
        width: float,
        height: float,
        corner_radius: float = 0.0,
        rotation: float = 0.0,
        color: str | None = None,
        fill_color: str | None = None,
        line_width: float | None = None,
        line_type: int | None = None,
        fill_style: int | None = None,
        bind_page_uuid: str | None = None,
    ) -> dict[str, Any]:
        pid = self._next_id("sch-rect")
        item = {
            "primitiveId": pid,
            "primitiveType": "Rectangle",
            "topLeftX": float(top_left_x),
            "topLeftY": float(top_left_y),
            "width": float(width),
            "height": float(height),
            "cornerRadius": float(corner_radius),
            "rotation": float(rotation),
            "color": color,
            "fillColor": fill_color,
            "lineWidth": line_width,
            "lineType": line_type,
            "fillStyle": fill_style,
            "bindSchematicPageUuid": bind_page_uuid,
        }
        self.active_sch_page.rectangles[pid] = item
        return dict(item)

    def _sch_circle_create(
        self,
        center_x: float,
        center_y: float,
        radius: float,
        color: str | None = None,
        fill_color: str | None = None,
        line_width: float | None = None,
        line_type: int | None = None,
        fill_style: int | None = None,
    ) -> dict[str, Any]:
        pid = self._next_id("sch-circle")
        item = {
            "primitiveId": pid,
            "primitiveType": "Circle",
            "centerX": float(center_x),
            "centerY": float(center_y),
            "radius": float(radius),
            "color": color,
            "fillColor": fill_color,
            "lineWidth": line_width,
            "lineType": line_type,
            "fillStyle": fill_style,
        }
        self.active_sch_page.circles[pid] = item
        return dict(item)

    def _sch_arc_create(
        self,
        start_x: float,
        start_y: float,
        ref_x: float,
        ref_y: float,
        end_x: float,
        end_y: float,
        color: str | None = None,
        fill_color: str | None = None,
        line_width: float | None = None,
        line_type: int | None = None,
    ) -> dict[str, Any]:
        pid = self._next_id("sch-arc")
        item = {
            "primitiveId": pid,
            "primitiveType": "Arc",
            "startX": float(start_x),
            "startY": float(start_y),
            "referenceX": float(ref_x),
            "referenceY": float(ref_y),
            "endX": float(end_x),
            "endY": float(end_y),
            "color": color,
            "fillColor": fill_color,
            "lineWidth": line_width,
            "lineType": line_type,
        }
        self.active_sch_page.arcs[pid] = item
        return dict(item)

    def _sch_polygon_create(
        self,
        line: list[float],
        color: str | None = None,
        fill_color: str | None = None,
        line_width: float | None = None,
        line_type: int | None = None,
    ) -> dict[str, Any]:
        pid = self._next_id("sch-poly")
        item = {
            "primitiveId": pid,
            "primitiveType": "Polygon",
            "line": [float(v) for v in line],
            "color": color,
            "fillColor": fill_color,
            "lineWidth": line_width,
            "lineType": line_type,
        }
        self.active_sch_page.polygons[pid] = item
        return dict(item)

    def _sch_bus_create(
        self,
        bus_name: str,
        line: Any,
        color: str | None = None,
        line_width: float | None = None,
        line_type: int | None = None,
    ) -> dict[str, Any]:
        pid = self._next_id("sch-bus")
        item = {
            "primitiveId": pid,
            "primitiveType": "Bus",
            "busName": str(bus_name),
            "line": line,
            "color": color,
            "lineWidth": line_width,
            "lineType": line_type,
        }
        self.active_sch_page.buses[pid] = item
        return dict(item)

    def _sch_all_stores(self) -> list[dict[str, dict[str, Any]]]:
        pg = self.active_sch_page
        return [
            pg.components,
            pg.attributes,
            pg.wires,
            pg.texts,
            pg.rectangles,
            pg.circles,
            pg.arcs,
            pg.polygons,
            pg.buses,
        ]

    def _sch_find(self, pid: str) -> dict[str, Any] | None:
        for store in self._sch_all_stores():
            if pid in store:
                return dict(store[pid])
        return None

    def _sch_get_primitive_type(self, primitive_id: str) -> str | None:
        item = self._sch_find(str(primitive_id))
        if item is None:
            return None
        return str(item.get("primitiveType") or "")

    def _sch_cross_probe(
        self,
        components: list[str] | None = None,
        pins: list[str] | None = None,
        nets: list[str] | None = None,
        highlight: bool = True,
        select: bool = True,
    ) -> bool:
        if select and components:
            comp_set = set(components)
            self.active_sch_page.selected_ids = [
                c["primitiveId"]
                for c in self.active_sch_page.components.values()
                if c.get("designator") in comp_set or c.get("primitiveId") in comp_set
            ]
        return True

    def _sch_select(self, primitive_ids: Any) -> bool:
        ids = _normalize_id_list(primitive_ids)
        self.active_sch_page.selected_ids = [pid for pid in ids if self._sch_find(pid) is not None]
        return True

    def _sch_get_all_selected(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for pid in self.active_sch_page.selected_ids:
            item = self._sch_find(pid)
            if item is not None:
                out.append(item)
        return out

    def _sch_drc_check(
        self,
        strict: bool = True,
        user_interface: bool = False,
        include_verbose_error: bool = False,
    ) -> Any:
        if self.custom_sch_drc_errors is not None:
            errors = list(self.custom_sch_drc_errors)
        elif self.sch_drc_mode == "pass":
            errors = []
        elif self.sch_drc_mode == "warn":
            errors = [
                {
                    "type": "warn",
                    "rule": "ERC_SINGLE_NODE_NET",
                    "message": "Net N_WARN has only one pin",
                    "net": "N_WARN",
                    "primitives": [],
                }
            ]
        else:
            errors = [
                {
                    "type": "error",
                    "rule": "ERC_DUPLICATE_DESIGNATOR",
                    "message": "Duplicate designator R1",
                    "net": "",
                    "primitives": [{"primitiveId": "sch-comp-1", "designator": "R1"}],
                },
                {
                    "type": "warn",
                    "rule": "ERC_FLOATING_WIRE",
                    "message": "Wire endpoint is unconnected",
                    "net": "N_FLOAT",
                    "primitives": [],
                },
            ]
        if include_verbose_error:
            return errors
        has_err = any(e.get("type") in ("error", "fatalError") for e in errors)
        has_warn = any(e.get("type") == "warn" for e in errors)
        if has_err:
            return False
        if strict and has_warn:
            return False
        return True

    def _sch_get_netlist(self, netlist_type: str = "JLCEDA") -> str:
        comps = [c.get("designator") or c.get("name") for c in self.active_sch_page.components.values()]
        return json.dumps(
            {"format": netlist_type, "components": comps, "wires": len(self.active_sch_page.wires)},
            ensure_ascii=False,
        )

    def _sch_export_bom(self, file_name: str = "SCH_BOM", file_type: str = "xlsx", *_: Any) -> dict[str, Any]:
        csv_bytes = "Designator,Name,Value\n".encode("utf-8") + "".join(
            f"{c.get('designator','')},{c.get('name','')},{c.get('otherProperty',{}).get('Value','')}\n"
            for c in self.active_sch_page.components.values()
            if c.get("componentType") == "part"
        ).encode("utf-8")
        if str(file_type).lower() == "csv":
            raw = csv_bytes
            ext = "csv"
            mime = "text/csv"
        else:
            raw = _make_minimal_zip_bytes({"[Content_Types].xml": b"<Types/>", "bom.csv": csv_bytes})
            ext = "xlsx"
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return self._file_payload(f"{file_name}.{ext}", mime, raw)

    def _sch_export_netlist_file(self, file_name: str = "Netlist", netlist_type: str = "JLCEDA") -> dict[str, Any]:
        raw = self._sch_get_netlist(netlist_type).encode("utf-8")
        return self._file_payload(f"{file_name}.net", "text/plain", raw)

    def _sch_export_png(self, file_name: str = "Schematic", *_: Any) -> dict[str, Any]:
        return self._file_payload(f"{file_name}.png", "image/png", _MINIMAL_PNG_BYTES)

    def _sch_export_svg(self, file_name: str = "Schematic", *_: Any) -> dict[str, Any]:
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"></svg>'
        return self._file_payload(f"{file_name}.svg", "image/svg+xml", svg)

    def _sch_export_document_file(
        self, file_name: str = "Schematic", file_type: str = "PDF", *_: Any
    ) -> dict[str, Any]:
        if self.sch_pdf_unsupported:
            raise RuntimeError("getExportDocumentFile is deprecated/unsupported in this client build")
        return self._file_payload(
            f"{file_name}.{str(file_type).lower()}",
            "application/pdf",
            _make_minimal_pdf_bytes(file_name),
        )

    # ------------------------------------------------------------------
    # PCB APIs (mil coordinates)
    # ------------------------------------------------------------------
    def _pcb_create_polygon(self, source: list[Any]) -> dict[str, Any]:
        return {"__polygon__": True, "complex": False, "source": list(source)}

    def _pcb_create_complex_polygon(self, source: list[Any]) -> dict[str, Any]:
        return {"__polygon__": True, "complex": True, "source": list(source)}

    def _pcb_comp_create(
        self,
        component: dict[str, Any],
        layer: int,
        x: float,
        y: float,
        rotation: float = 0.0,
        primitive_lock: bool = False,
    ) -> dict[str, Any]:
        if (
            not isinstance(component, dict)
            or not component.get("libraryUuid")
            or not component.get("uuid")
        ):
            raise ValueError("pcb_PrimitiveComponent.create requires component with libraryUuid and uuid")
        pid = self._next_id("pcb-comp")
        item = {
            "primitiveId": pid,
            "primitiveType": "Component",
            "component": dict(component),
            "footprint": dict(component),
            "footprintName": str(component.get("footprintName") or component.get("name") or ""),
            "name": str(component.get("name", "")),
            "designator": str(component.get("designator", "")),
            "layer": int(layer),
            "x": float(x),
            "y": float(y),
            "rotation": float(rotation),
            "primitiveLock": bool(primitive_lock),
            "addIntoBom": True,
            "supplierId": component.get("supplierId") or component.get("lcscPart"),
            "pads": [],
            "otherProperty": dict(component.get("otherProperty") or {}),
        }
        self.active_pcb_doc.components[pid] = item
        return dict(item)

    def _pcb_line_create(
        self,
        net: str,
        layer: int,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        line_width: float = 10.0,
        primitive_lock: bool = False,
    ) -> dict[str, Any]:
        pid = self._next_id("pcb-line")
        item = {
            "primitiveId": pid,
            "primitiveType": "Line",
            "net": str(net),
            "layer": int(layer),
            "startX": float(start_x),
            "startY": float(start_y),
            "endX": float(end_x),
            "endY": float(end_y),
            "lineWidth": float(line_width),
            "primitiveLock": bool(primitive_lock),
        }
        self.active_pcb_doc.lines[pid] = item
        return dict(item)

    def _pcb_arc_create(
        self,
        net: str,
        layer: int,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        arc_angle: float,
        line_width: float = 10.0,
        interactive_mode: int = 0,
        primitive_lock: bool = False,
    ) -> dict[str, Any]:
        angle = float(arc_angle)
        if not (0.0 < abs(angle) < 360.0):
            raise ValueError(f"arcAngle must satisfy 0 < abs(arcAngle) < 360, got {angle}")
        pid = self._next_id("pcb-arc")
        item = {
            "primitiveId": pid,
            "primitiveType": "Arc",
            "net": str(net),
            "layer": int(layer),
            "startX": float(start_x),
            "startY": float(start_y),
            "endX": float(end_x),
            "endY": float(end_y),
            "arcAngle": angle,
            "lineWidth": float(line_width),
            "interactiveMode": int(interactive_mode),
            "primitiveLock": bool(primitive_lock),
        }
        self.active_pcb_doc.arcs[pid] = item
        return dict(item)

    def _pcb_pad_create(
        self,
        layer: int,
        pad_number: str,
        x: float,
        y: float,
        rotation: float = 0.0,
        pad: Any = None,
        net: str = "",
        hole: Any = None,
        hole_offset_x: float = 0.0,
        hole_offset_y: float = 0.0,
        hole_rotation: float = 0.0,
        metallization: bool = True,
        pad_type: Any = None,
        special_pad: Any = None,
        mask_expansion: Any = None,
        heat_welding: Any = None,
        primitive_lock: bool = False,
    ) -> dict[str, Any]:
        _validate_pad_shape(pad)
        has_drill = False
        if isinstance(hole, (list, tuple)) and len(hole) >= 2:
            if isinstance(hole[1], (int, float)) and float(hole[1]) > 0:
                has_drill = True
        if has_drill and int(layer) != 12:
            raise ValueError(f"Drilled pad must use MULTI_LAYER (12), got layer {layer}")
        pid = self._next_id("pcb-pad")
        item = {
            "primitiveId": pid,
            "primitiveType": "Pad",
            "layer": int(layer),
            "padNumber": str(pad_number),
            "x": float(x),
            "y": float(y),
            "rotation": float(rotation),
            "pad": list(pad) if isinstance(pad, (list, tuple)) else pad,
            "net": str(net),
            "hole": list(hole) if isinstance(hole, (list, tuple)) else hole,
            "holeOffsetX": float(hole_offset_x),
            "holeOffsetY": float(hole_offset_y),
            "holeRotation": float(hole_rotation),
            "metallization": bool(metallization),
            "padType": pad_type,
            "primitiveLock": bool(primitive_lock),
        }
        self.active_pcb_doc.pads[pid] = item
        return dict(item)

    def _pcb_via_create(
        self,
        net: str,
        x: float,
        y: float,
        hole_diameter: float,
        diameter: float,
        via_type: int = 0,
        blind_via_name: str | None = None,
        solder_mask_expansion: Any = None,
        primitive_lock: bool = False,
    ) -> dict[str, Any]:
        if float(hole_diameter) <= 0 or float(diameter) <= float(hole_diameter):
            raise ValueError("Via requires diameter > holeDiameter > 0")
        pid = self._next_id("pcb-via")
        item = {
            "primitiveId": pid,
            "primitiveType": "Via",
            "net": str(net),
            "x": float(x),
            "y": float(y),
            "holeDiameter": float(hole_diameter),
            "diameter": float(diameter),
            "viaType": int(via_type),
            "primitiveLock": bool(primitive_lock),
        }
        self.active_pcb_doc.vias[pid] = item
        return dict(item)

    def _pcb_polyline_create(
        self,
        net: str,
        layer: int,
        polygon: Any,
        line_width: float = 10.0,
        primitive_lock: bool = False,
    ) -> dict[str, Any]:
        source = _unwrap_polygon(polygon)
        pid = self._next_id("pcb-polyline")
        item = {
            "primitiveId": pid,
            "primitiveType": "Polyline",
            "net": str(net),
            "layer": int(layer),
            "polygon": {"__polygon__": True, "source": source},
            "source": source,
            "lineWidth": float(line_width),
            "primitiveLock": bool(primitive_lock),
        }
        self.active_pcb_doc.polylines[pid] = item
        return dict(item)

    def _pcb_pour_create(
        self,
        net: str,
        layer: int,
        complex_polygon: Any,
        pour_fill_method: str = "solid",
        preserve_silos: bool = False,
        pour_name: str = "",
        pour_priority: int = 0,
        line_width: float = 10.0,
        primitive_lock: bool = False,
    ) -> dict[str, Any]:
        source = _unwrap_polygon(complex_polygon)
        pid = self._next_id("pcb-pour")
        item = {
            "primitiveId": pid,
            "primitiveType": "Pour",
            "net": str(net),
            "layer": int(layer),
            "complexPolygon": {"__polygon__": True, "source": source},
            "source": source,
            "pourFillMethod": str(pour_fill_method),
            "preserveSilos": bool(preserve_silos),
            "pourName": str(pour_name),
            "pourPriority": int(pour_priority),
            "lineWidth": float(line_width),
            "primitiveLock": bool(primitive_lock),
        }
        self.active_pcb_doc.pours[pid] = item
        return dict(item)

    def _pcb_region_create(
        self,
        layer: int,
        complex_polygon: Any,
        rule_type: list[int] | None = None,
        region_name: str = "",
        line_width: float = 10.0,
        primitive_lock: bool = False,
    ) -> dict[str, Any]:
        layer_id = int(layer)
        if layer_id not in _VALID_REGION_LAYERS:
            raise ValueError(
                f"Invalid PCB region layer {layer_id}: expected copper layer or MULTI_LAYER (12), not {layer_id}"
            )
        source = _unwrap_polygon(complex_polygon)
        pid = self._next_id("pcb-region")
        item = {
            "primitiveId": pid,
            "primitiveType": "Region",
            "layer": layer_id,
            "complexPolygon": {"__polygon__": True, "source": source},
            "source": source,
            "ruleType": list(rule_type or []),
            "regionName": str(region_name),
            "lineWidth": float(line_width),
            "primitiveLock": bool(primitive_lock),
        }
        self.active_pcb_doc.regions[pid] = item
        return dict(item)

    def _pcb_string_create(
        self,
        layer: int,
        x: float,
        y: float,
        text: str,
        font_family: str = "",
        font_size: float = 40.0,
        line_width: float = 6.0,
        align_mode: int = 3,
        rotation: float = 0.0,
        reverse: bool = False,
        expansion: float = 0.0,
        mirror: bool = False,
        primitive_lock: bool = False,
    ) -> dict[str, Any]:
        pid = self._next_id("pcb-str")
        item = {
            "primitiveId": pid,
            "primitiveType": "String",
            "layer": int(layer),
            "x": float(x),
            "y": float(y),
            "text": str(text),
            "fontFamily": str(font_family),
            "fontSize": float(font_size),
            "lineWidth": float(line_width),
            "alignMode": int(align_mode),
            "rotation": float(rotation),
            "reverse": bool(reverse),
            "expansion": float(expansion),
            "mirror": bool(mirror),
            "primitiveLock": bool(primitive_lock),
        }
        self.active_pcb_doc.strings[pid] = item
        return dict(item)

    def _pcb_filter(
        self,
        store: dict[str, dict[str, Any]],
        *,
        net: Any = _UNSET,
        layer: Any = _UNSET,
        primitive_lock: Any = _UNSET,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in store.values():
            if net is not _UNSET:
                if net is None:
                    if item.get("net") is not None:
                        continue
                elif item.get("net") != net:
                    continue
            if layer is not _UNSET:
                if layer is None:
                    if item.get("layer") is not None:
                        continue
                elif item.get("layer") != int(layer):
                    continue
            if primitive_lock is not _UNSET:
                if primitive_lock is None:
                    if item.get("primitiveLock") is not None:
                        continue
                elif item.get("primitiveLock") != bool(primitive_lock):
                    continue
            out.append(dict(item))
        return out

    def _pcb_all_stores(self) -> list[dict[str, dict[str, Any]]]:
        brd = self.active_pcb_doc
        return [
            brd.components,
            brd.lines,
            brd.arcs,
            brd.pads,
            brd.vias,
            brd.polylines,
            brd.pours,
            brd.regions,
            brd.strings,
        ]

    def _pcb_find(self, pid: str) -> dict[str, Any] | None:
        for store in self._pcb_all_stores():
            if pid in store:
                return dict(store[pid])
        return None

    def _pcb_get_primitive_type(self, primitive_id: str) -> str | None:
        item = self._pcb_find(str(primitive_id))
        if item is None:
            return None
        return str(item.get("primitiveType") or "")

    def _pcb_cross_probe(
        self,
        components: list[str] | None = None,
        pins: list[str] | None = None,
        nets: list[str] | None = None,
        highlight: bool = True,
        select: bool = True,
    ) -> bool:
        if highlight and nets:
            self.active_pcb_doc.highlighted_nets.update(str(n) for n in nets)
        if select and components:
            comp_set = set(components)
            self.active_pcb_doc.selected_ids = [
                c["primitiveId"]
                for c in self.active_pcb_doc.components.values()
                if c.get("designator") in comp_set or c.get("primitiveId") in comp_set
            ]
        return True

    def _pcb_select(self, primitive_ids: Any) -> bool:
        ids = _normalize_id_list(primitive_ids)
        self.active_pcb_doc.selected_ids = [pid for pid in ids if self._pcb_find(pid) is not None]
        return True

    def _pcb_get_all_selected(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for pid in self.active_pcb_doc.selected_ids:
            item = self._pcb_find(pid)
            if item is not None:
                out.append(item)
        return out

    def _pcb_select_layer(self, layer: int) -> bool:
        lid = int(layer)
        if lid not in self.active_pcb_doc.layers:
            raise ValueError(f"Unknown PCB layer {lid}")
        self.active_pcb_doc.current_layer = lid
        return True

    def _pcb_set_layer_visible(
        self, layer: int | list[int] | None = None, solo: bool = False
    ) -> bool:
        brd = self.active_pcb_doc
        targets = (
            [int(x) for x in layer]
            if isinstance(layer, (list, tuple))
            else [int(layer)] if layer is not None else list(brd.layers.keys())
        )
        if solo:
            for lid, ldef in brd.layers.items():
                if lid in targets:
                    ldef["layerStatus"] = 1
                elif ldef["layerStatus"] != 0:
                    ldef["layerStatus"] = 2
        else:
            for lid in targets:
                if lid in brd.layers:
                    brd.layers[lid]["layerStatus"] = 1
        return True

    def _pcb_set_layer_invisible(
        self, layer: int | list[int] | None = None, other_visible: bool = False
    ) -> bool:
        brd = self.active_pcb_doc
        targets = (
            [int(x) for x in layer]
            if isinstance(layer, (list, tuple))
            else [int(layer)] if layer is not None else list(brd.layers.keys())
        )
        for lid, ldef in brd.layers.items():
            if lid in targets:
                if ldef["layerStatus"] != 0:
                    ldef["layerStatus"] = 2
            elif other_visible and ldef["layerStatus"] != 0:
                ldef["layerStatus"] = 1
        return True

    def _pcb_set_copper_layers(self, count: int) -> bool:
        cnt = int(count)
        if cnt not in _VALID_COPPER_COUNTS:
            raise ValueError(f"Invalid copper layer count {cnt}")
        brd = self.active_pcb_doc
        brd.copper_layers = cnt
        for idx, lid in enumerate((15, 16, 17, 18), start=1):
            if lid in brd.layers:
                brd.layers[lid]["layerStatus"] = 1 if (cnt - 2) >= idx else 0
        return True

    def _pcb_all_nets_map(self) -> dict[str, float]:
        brd = self.active_pcb_doc
        nets: dict[str, float] = {}
        for item in list(brd.pads.values()) + list(brd.vias.values()) + list(brd.pours.values()):
            n = str(item.get("net") or "")
            if n:
                nets.setdefault(n, 0.0)
        for line in brd.lines.values():
            n = str(line.get("net") or "")
            if n:
                dx = float(line["endX"]) - float(line["startX"])
                dy = float(line["endY"]) - float(line["startY"])
                nets[n] = nets.get(n, 0.0) + (dx * dx + dy * dy) ** 0.5
        return nets

    def _pcb_drc_check(
        self,
        strict: bool = True,
        user_interface: bool = False,
        include_verbose_error: bool = False,
    ) -> Any:
        if self.custom_pcb_drc_groups is not None:
            groups = list(self.custom_pcb_drc_groups)
        elif self.pcb_drc_mode == "pass":
            groups = []
        elif self.pcb_drc_mode == "warn":
            groups = [
                {
                    "name": "Silkscreen",
                    "list": [
                        {
                            "type": "warn",
                            "rule": "Silkscreen To Pad",
                            "message": "Silkscreen text overlaps solder mask opening",
                            "net": "",
                            "primitives": [],
                        }
                    ],
                }
            ]
        else:
            groups = [
                {
                    "name": "Clearance",
                    "list": [
                        {
                            "type": "error",
                            "rule": "Clearance",
                            "message": "Track to pad clearance below rule minimum",
                            "net": "VCC_3V3",
                            "primitives": [{"primitiveId": "pcb-line-1"}],
                        }
                    ],
                },
                {
                    "name": "Silkscreen",
                    "list": [
                        {
                            "type": "warn",
                            "rule": "Silkscreen To Pad",
                            "message": "Silkscreen text overlaps pad",
                            "net": "",
                            "primitives": [],
                        }
                    ],
                },
            ]
        if include_verbose_error:
            return groups
        flat = [
            entry
            for grp in groups
            for entry in (grp.get("list") or [])
            if isinstance(entry, dict)
        ]
        has_err = any(e.get("type") in ("error", "fatalError") for e in flat)
        has_warn = any(e.get("type") == "warn" for e in flat)
        if has_err:
            return False
        if strict and has_warn:
            return False
        return True

    def _pcb_export_gerber(self, file_name: str = "Gerber", *_: Any) -> dict[str, Any]:
        raw = _make_minimal_zip_bytes(
            {
                "Gerber_TopLayer.GTL": b"G04 EasyEDA Pro Stub TopLayer*\nM02*\n",
                "Gerber_BoardOutline.GKO": b"G04 EasyEDA Pro Stub Outline*\nM02*\n",
                "Drill_NPTH.DRL": b"M48\nMETRIC,TZ\nM30\n",
            }
        )
        return self._file_payload(f"{file_name}.zip", "application/zip", raw)

    def _pcb_export_bom(self, file_name: str = "BOM", file_type: str = "xlsx", *_: Any) -> dict[str, Any]:
        csv_bytes = "Designator,Footprint,Value\n".encode("utf-8") + "".join(
            f"{c.get('designator','')},{c.get('footprintName','')},{c.get('otherProperty',{}).get('Value','')}\n"
            for c in self.active_pcb_doc.components.values()
        ).encode("utf-8")
        if str(file_type).lower() == "csv":
            return self._file_payload(f"{file_name}.csv", "text/csv", csv_bytes)
        raw = _make_minimal_zip_bytes({"[Content_Types].xml": b"<Types/>", "bom.csv": csv_bytes})
        return self._file_payload(
            f"{file_name}.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            raw,
        )

    def _pcb_export_cpl(
        self, file_name: str = "PickAndPlace", file_type: str = "xlsx", unit: str = "mm"
    ) -> dict[str, Any]:
        csv_bytes = "Designator,Layer,Mid X,Mid Y,Rotation\n".encode("utf-8") + "".join(
            f"{c.get('designator','')},{c.get('layer',1)},{c.get('x',0)},{c.get('y',0)},{c.get('rotation',0)}\n"
            for c in self.active_pcb_doc.components.values()
        ).encode("utf-8")
        if str(file_type).lower() == "csv":
            return self._file_payload(f"{file_name}.csv", "text/csv", csv_bytes)
        raw = _make_minimal_zip_bytes({"[Content_Types].xml": b"<Types/>", "cpl.csv": csv_bytes})
        return self._file_payload(
            f"{file_name}.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            raw,
        )

    def _pcb_export_pdf(
        self, file_name: str = "PCB_Doc", output_method: str = "paged", *_: Any
    ) -> dict[str, Any]:
        pdf_bytes = _make_minimal_pdf_bytes(file_name)
        if str(output_method).lower() in ("separated", "merged"):
            raw = _make_minimal_zip_bytes({f"{file_name}_TopLayer.pdf": pdf_bytes})
            return self._file_payload(f"{file_name}.zip", "application/zip", raw)
        return self._file_payload(f"{file_name}.pdf", "application/pdf", pdf_bytes)

    def _pcb_export_ipc(self, file_name: str = "IPC_D356A") -> dict[str, Any]:
        raw = b"C  EasyEDA Pro Stub IPC-D-356A\nP  UNITS CUST 0\n999\n"
        return self._file_payload(f"{file_name}.ipc", "text/plain", raw)

    def _pcb_export_dxf(self, file_name: str = "Board.dxf", *_: Any) -> dict[str, Any]:
        name = file_name if file_name.lower().endswith(".dxf") else f"{file_name}.dxf"
        raw = b"0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n"
        return self._file_payload(name, "application/dxf", raw)

    def _pcb_export_3d(self, file_name: str = "Board_3D", file_type: str = "step", *_: Any) -> dict[str, Any]:
        ext = str(file_type).lower()
        raw = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"
        return self._file_payload(f"{file_name}.{ext}", "application/step", raw)

    @staticmethod
    def _file_payload(name: str, mime_type: str, data: bytes) -> dict[str, Any]:
        return {
            "__jlceda_file__": True,
            "name": name,
            "mimeType": mime_type,
            "size": len(data),
            "base64": base64.b64encode(data).decode("ascii"),
        }

    # ------------------------------------------------------------------
    # Build mock eda.* namespace tree
    # ------------------------------------------------------------------
    def _build_api_root(self) -> _ApiNamespace:
        return _ApiNamespace(
            {
                "dmt_Project": _ApiNamespace(
                    {
                        "getCurrentProjectInfo": self._dmt_get_current_project_info,
                        "waitForReady": lambda *_: True,
                    }
                ),
                "dmt_Schematic": _ApiNamespace(
                    {
                        "createSchematic": self._dmt_create_schematic,
                        "createSchematicPage": self._dmt_create_schematic_page,
                        "getSchematicInfo": lambda uuid_str: self.schematics.get(uuid_str),
                        "getAllSchematicsInfo": lambda: list(self.schematics.values()),
                        "getSchematicPageInfo": lambda pid: (
                            {"uuid": pid, "name": self.sch_pages[pid].name}
                            if pid in self.sch_pages
                            else None
                        ),
                    }
                ),
                "dmt_Pcb": _ApiNamespace(
                    {
                        "createPcb": self._dmt_create_pcb,
                        "getPcbInfo": lambda pid: (
                            {
                                "itemType": "PCB",
                                "uuid": pid,
                                "name": self.pcbs[pid].name,
                                "parentProjectUuid": self.project_uuid,
                            }
                            if pid in self.pcbs
                            else None
                        ),
                        "getAllPcbsInfo": lambda: [
                            {
                                "itemType": "PCB",
                                "uuid": b.uuid,
                                "name": b.name,
                                "parentProjectUuid": self.project_uuid,
                            }
                            for b in self.pcbs.values()
                        ],
                    }
                ),
                "dmt_Board": _ApiNamespace(
                    {
                        "createBoard": self._dmt_create_board,
                        "getAllBoardsInfo": lambda: list(self.boards.values()),
                        "getBoardInfo": lambda name: self.boards.get(name),
                    }
                ),
                "dmt_EditorControl": _ApiNamespace(
                    {
                        "openDocument": self._dmt_open_document,
                        "waitForDocumentReady": self._dmt_wait_for_document_ready,
                        "activateDocument": self._dmt_activate_document,
                        "getCurrentDocumentInfo": self._dmt_get_current_document_info,
                    }
                ),
                "dmt_SelectControl": _ApiNamespace(
                    {
                        "getCurrentDocumentInfo": self._dmt_get_current_document_info,
                    }
                ),
                "lib_LibrariesList": _ApiNamespace(
                    {
                        "getSystemLibraryUuid": lambda: self.system_library_uuid,
                        "getAllLibrariesList": lambda: [
                            {"uuid": self.system_library_uuid, "name": "System Library"}
                        ],
                    }
                ),
                "lib_Device": _ApiNamespace(
                    {
                        "getByLcscIds": self._lib_get_by_lcsc_ids,
                        "search": self._lib_search,
                        "batchSearchDevices": self._lib_batch_search_devices,
                    }
                ),
                "lib_Footprint": _ApiNamespace(
                    {
                        "search": self._lib_footprint_search,
                    }
                ),
                "lib_Symbol": _ApiNamespace(
                    {
                        "search": self._lib_symbol_search,
                    }
                ),
                "sch_PrimitiveComponent": _ApiNamespace(
                    {
                        "getAll": self._sch_comp_get_all,
                        "getAllPrimitiveId": lambda comp_type=_UNSET, all_pages=False: [
                            c["primitiveId"]
                            for c in self._sch_comp_get_all(comp_type, all_pages)
                        ],
                        "get": lambda ids: self._crud_get(self.active_sch_page.components, ids),
                        "create": self._sch_comp_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_sch_page.components, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(
                            self.active_sch_page.components, ids
                        ),
                        "createNetFlag": self._sch_comp_create_net_flag,
                        "createNetPort": self._sch_comp_create_net_port,
                    }
                ),
                "sch_PrimitiveAttribute": _ApiNamespace(
                    {
                        "createNetLabel": self._sch_attr_create_net_label,
                        "getAll": lambda *_: [
                            dict(a) for a in self.active_sch_page.attributes.values()
                        ],
                        "get": lambda ids: self._crud_get(self.active_sch_page.attributes, ids),
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_sch_page.attributes, pid, prop
                        ),
                        "delete": lambda ids: False,
                        "getAllPrimitiveId": lambda *_: list(
                            self.active_sch_page.attributes.keys()
                        ),
                    }
                ),
                "sch_SourcePrimitiveAttribute": _ApiNamespace(
                    {
                        "removeNetLabel": self._sch_source_remove_net_label,
                    }
                ),
                "sch_PrimitiveWire": _ApiNamespace(
                    {
                        "getAll": self._sch_wire_get_all,
                        "getAllPrimitiveId": lambda net=None: [
                            w["primitiveId"] for w in self._sch_wire_get_all(net)
                        ],
                        "get": lambda ids: self._crud_get(self.active_sch_page.wires, ids),
                        "create": self._sch_wire_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_sch_page.wires, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(self.active_sch_page.wires, ids),
                    }
                ),
                "sch_PrimitiveText": _ApiNamespace(
                    {
                        "getAll": lambda: [dict(x) for x in self.active_sch_page.texts.values()],
                        "getAllPrimitiveId": lambda: list(self.active_sch_page.texts.keys()),
                        "get": lambda ids: self._crud_get(self.active_sch_page.texts, ids),
                        "create": self._sch_text_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_sch_page.texts, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(self.active_sch_page.texts, ids),
                    }
                ),
                "sch_PrimitiveRectangle": _ApiNamespace(
                    {
                        "getAll": lambda: [
                            dict(x) for x in self.active_sch_page.rectangles.values()
                        ],
                        "getAllPrimitiveId": lambda: list(self.active_sch_page.rectangles.keys()),
                        "get": lambda ids: self._crud_get(self.active_sch_page.rectangles, ids),
                        "create": self._sch_rect_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_sch_page.rectangles, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(
                            self.active_sch_page.rectangles, ids
                        ),
                    }
                ),
                "sch_PrimitiveCircle": _ApiNamespace(
                    {
                        "getAll": lambda: [dict(x) for x in self.active_sch_page.circles.values()],
                        "getAllPrimitiveId": lambda: list(self.active_sch_page.circles.keys()),
                        "get": lambda ids: self._crud_get(self.active_sch_page.circles, ids),
                        "create": self._sch_circle_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_sch_page.circles, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(self.active_sch_page.circles, ids),
                    }
                ),
                "sch_PrimitiveArc": _ApiNamespace(
                    {
                        "getAll": lambda: [dict(x) for x in self.active_sch_page.arcs.values()],
                        "getAllPrimitiveId": lambda: list(self.active_sch_page.arcs.keys()),
                        "get": lambda ids: self._crud_get(self.active_sch_page.arcs, ids),
                        "create": self._sch_arc_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_sch_page.arcs, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(self.active_sch_page.arcs, ids),
                    }
                ),
                "sch_PrimitivePolygon": _ApiNamespace(
                    {
                        "getAll": lambda: [dict(x) for x in self.active_sch_page.polygons.values()],
                        "getAllPrimitiveId": lambda: list(self.active_sch_page.polygons.keys()),
                        "get": lambda ids: self._crud_get(self.active_sch_page.polygons, ids),
                        "create": self._sch_polygon_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_sch_page.polygons, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(
                            self.active_sch_page.polygons, ids
                        ),
                    }
                ),
                "sch_PrimitiveBus": _ApiNamespace(
                    {
                        "getAll": lambda: [dict(x) for x in self.active_sch_page.buses.values()],
                        "getAllPrimitiveId": lambda: list(self.active_sch_page.buses.keys()),
                        "get": lambda ids: self._crud_get(self.active_sch_page.buses, ids),
                        "create": self._sch_bus_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_sch_page.buses, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(self.active_sch_page.buses, ids),
                    }
                ),
                "sch_Primitive": _ApiNamespace(
                    {"getPrimitiveTypeByPrimitiveId": self._sch_get_primitive_type}
                ),
                "sch_SelectControl": _ApiNamespace(
                    {
                        "getAllSelectedPrimitives": self._sch_get_all_selected,
                        "getAllSelectedPrimitives_PrimitiveId": lambda: list(
                            self.active_sch_page.selected_ids
                        ),
                        "doSelectPrimitives": self._sch_select,
                        "clearSelected": lambda: (
                            self.active_sch_page.selected_ids.clear() or True
                        ),
                        "doCrossProbeSelect": self._sch_cross_probe,
                    }
                ),
                "sch_Drc": _ApiNamespace({"check": self._sch_drc_check}),
                "sch_Document": _ApiNamespace(
                    {
                        "save": lambda: (
                            setattr(
                                self.active_sch_page,
                                "save_count",
                                self.active_sch_page.save_count + 1,
                            )
                            or True
                        ),
                        "navigateToCoordinates": lambda x, y: (
                            setattr(self.active_sch_page, "last_navigation", (float(x), float(y)))
                            or True
                        ),
                        "navigateToCoordinate": lambda x, y: (
                            setattr(self.active_sch_page, "last_navigation", (float(x), float(y)))
                            or True
                        ),
                        "waitForAllDocsConsistent": lambda *_: True,
                    }
                ),
                "sch_Netlist": _ApiNamespace({"getNetlist": self._sch_get_netlist}),
                "sch_ManufactureData": _ApiNamespace(
                    {
                        "getNetlist": self._sch_get_netlist,
                        "getBomFile": self._sch_export_bom,
                        "getNetlistFile": self._sch_export_netlist_file,
                        "getPngFile": self._sch_export_png,
                        "getSvgFile": self._sch_export_svg,
                        "getExportDocumentFile": self._sch_export_document_file,
                    }
                ),
                "pcb_MathPolygon": _ApiNamespace(
                    {
                        "createPolygon": self._pcb_create_polygon,
                        "createComplexPolygon": self._pcb_create_complex_polygon,
                    }
                ),
                "pcb_PrimitiveComponent": _ApiNamespace(
                    {
                        "getAll": lambda layer=_UNSET, lock=_UNSET: self._pcb_filter(
                            self.active_pcb_doc.components, layer=layer, primitive_lock=lock
                        ),
                        "getAllPrimitiveId": lambda layer=_UNSET, lock=_UNSET: [
                            x["primitiveId"]
                            for x in self._pcb_filter(
                                self.active_pcb_doc.components, layer=layer, primitive_lock=lock
                            )
                        ],
                        "get": lambda ids: self._crud_get(self.active_pcb_doc.components, ids),
                        "create": self._pcb_comp_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_pcb_doc.components, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(
                            self.active_pcb_doc.components, ids
                        ),
                    }
                ),
                "pcb_PrimitiveLine": _ApiNamespace(
                    {
                        "getAll": lambda net=_UNSET, layer=_UNSET, lock=_UNSET: self._pcb_filter(
                            self.active_pcb_doc.lines, net=net, layer=layer, primitive_lock=lock
                        ),
                        "getAllPrimitiveId": lambda net=_UNSET, layer=_UNSET, lock=_UNSET: [
                            x["primitiveId"]
                            for x in self._pcb_filter(
                                self.active_pcb_doc.lines, net=net, layer=layer, primitive_lock=lock
                            )
                        ],
                        "get": lambda ids: self._crud_get(self.active_pcb_doc.lines, ids),
                        "create": self._pcb_line_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_pcb_doc.lines, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(self.active_pcb_doc.lines, ids),
                    }
                ),
                "pcb_PrimitiveArc": _ApiNamespace(
                    {
                        "getAll": lambda net=_UNSET, layer=_UNSET, lock=_UNSET: self._pcb_filter(
                            self.active_pcb_doc.arcs, net=net, layer=layer, primitive_lock=lock
                        ),
                        "getAllPrimitiveId": lambda net=_UNSET, layer=_UNSET, lock=_UNSET: [
                            x["primitiveId"]
                            for x in self._pcb_filter(
                                self.active_pcb_doc.arcs, net=net, layer=layer, primitive_lock=lock
                            )
                        ],
                        "get": lambda ids: self._crud_get(self.active_pcb_doc.arcs, ids),
                        "create": self._pcb_arc_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_pcb_doc.arcs, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(self.active_pcb_doc.arcs, ids),
                    }
                ),
                "pcb_PrimitivePad": _ApiNamespace(
                    {
                        "getAll": lambda layer=_UNSET, net=_UNSET, lock=_UNSET, pad_type=_UNSET: self._pcb_filter(
                            self.active_pcb_doc.pads, net=net, layer=layer, primitive_lock=lock
                        ),
                        "getAllPrimitiveId": lambda layer=_UNSET, net=_UNSET, lock=_UNSET, pad_type=_UNSET: [
                            x["primitiveId"]
                            for x in self._pcb_filter(
                                self.active_pcb_doc.pads, net=net, layer=layer, primitive_lock=lock
                            )
                        ],
                        "get": lambda ids: self._crud_get(self.active_pcb_doc.pads, ids),
                        "create": self._pcb_pad_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_pcb_doc.pads, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(self.active_pcb_doc.pads, ids),
                    }
                ),
                "pcb_PrimitiveVia": _ApiNamespace(
                    {
                        "getAll": lambda net=_UNSET, lock=_UNSET: self._pcb_filter(
                            self.active_pcb_doc.vias, net=net, primitive_lock=lock
                        ),
                        "getAllPrimitiveId": lambda net=_UNSET, lock=_UNSET: [
                            x["primitiveId"]
                            for x in self._pcb_filter(
                                self.active_pcb_doc.vias, net=net, primitive_lock=lock
                            )
                        ],
                        "get": lambda ids: self._crud_get(self.active_pcb_doc.vias, ids),
                        "create": self._pcb_via_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_pcb_doc.vias, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(self.active_pcb_doc.vias, ids),
                    }
                ),
                "pcb_PrimitivePolyline": _ApiNamespace(
                    {
                        "getAll": lambda net=_UNSET, layer=_UNSET, lock=_UNSET: self._pcb_filter(
                            self.active_pcb_doc.polylines,
                            net=net,
                            layer=layer,
                            primitive_lock=lock,
                        ),
                        "getAllPrimitiveId": lambda net=_UNSET, layer=_UNSET, lock=_UNSET: [
                            x["primitiveId"]
                            for x in self._pcb_filter(
                                self.active_pcb_doc.polylines,
                                net=net,
                                layer=layer,
                                primitive_lock=lock,
                            )
                        ],
                        "get": lambda ids: self._crud_get(self.active_pcb_doc.polylines, ids),
                        "create": self._pcb_polyline_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_pcb_doc.polylines, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(
                            self.active_pcb_doc.polylines, ids
                        ),
                    }
                ),
                "pcb_PrimitivePour": _ApiNamespace(
                    {
                        "getAll": lambda net=_UNSET, layer=_UNSET, lock=_UNSET: self._pcb_filter(
                            self.active_pcb_doc.pours, net=net, layer=layer, primitive_lock=lock
                        ),
                        "getAllPrimitiveId": lambda net=_UNSET, layer=_UNSET, lock=_UNSET: [
                            x["primitiveId"]
                            for x in self._pcb_filter(
                                self.active_pcb_doc.pours, net=net, layer=layer, primitive_lock=lock
                            )
                        ],
                        "get": lambda ids: self._crud_get(self.active_pcb_doc.pours, ids),
                        "create": self._pcb_pour_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_pcb_doc.pours, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(self.active_pcb_doc.pours, ids),
                    }
                ),
                "pcb_PrimitiveRegion": _ApiNamespace(
                    {
                        "getAll": lambda layer=_UNSET, rule_type=_UNSET, lock=_UNSET: self._pcb_filter(
                            self.active_pcb_doc.regions, layer=layer, primitive_lock=lock
                        ),
                        "getAllPrimitiveId": lambda layer=_UNSET, rule_type=_UNSET, lock=_UNSET: [
                            x["primitiveId"]
                            for x in self._pcb_filter(
                                self.active_pcb_doc.regions, layer=layer, primitive_lock=lock
                            )
                        ],
                        "get": lambda ids: self._crud_get(self.active_pcb_doc.regions, ids),
                        "create": self._pcb_region_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_pcb_doc.regions, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(self.active_pcb_doc.regions, ids),
                    }
                ),
                "pcb_PrimitiveString": _ApiNamespace(
                    {
                        "getAll": lambda layer=_UNSET, lock=_UNSET: self._pcb_filter(
                            self.active_pcb_doc.strings, layer=layer, primitive_lock=lock
                        ),
                        "getAllPrimitiveId": lambda layer=_UNSET, lock=_UNSET: [
                            x["primitiveId"]
                            for x in self._pcb_filter(
                                self.active_pcb_doc.strings, layer=layer, primitive_lock=lock
                            )
                        ],
                        "get": lambda ids: self._crud_get(self.active_pcb_doc.strings, ids),
                        "create": self._pcb_string_create,
                        "modify": lambda pid, prop: self._crud_modify(
                            self.active_pcb_doc.strings, pid, prop
                        ),
                        "delete": lambda ids: self._crud_delete(self.active_pcb_doc.strings, ids),
                    }
                ),
                "pcb_Layer": _ApiNamespace(
                    {
                        "getAllLayers": lambda: [
                            dict(ld) for ld in self.active_pcb_doc.layers.values()
                        ],
                        "getCurrentLayer": lambda: dict(
                            self.active_pcb_doc.layers[self.active_pcb_doc.current_layer]
                        ),
                        "selectLayer": self._pcb_select_layer,
                        "setLayerVisible": self._pcb_set_layer_visible,
                        "setLayerInvisible": self._pcb_set_layer_invisible,
                        "setTheNumberOfCopperLayers": self._pcb_set_copper_layers,
                        "setCopperLayerCount": self._pcb_set_copper_layers,
                        "getTheNumberOfCopperLayers": lambda: self.active_pcb_doc.copper_layers,
                    }
                ),
                "pcb_Net": _ApiNamespace(
                    {
                        "getAllNets": lambda: [
                            {"net": n, "color": None, "length": length}
                            for n, length in sorted(self._pcb_all_nets_map().items())
                        ],
                        "getAllNetsName": lambda: sorted(self._pcb_all_nets_map().keys()),
                        "getAllNetName": lambda: sorted(self._pcb_all_nets_map().keys()),
                        "selectNet": lambda n: (
                            self.active_pcb_doc.selected_nets.add(str(n)) or True
                        ),
                        "unselectNet": lambda n: (
                            self.active_pcb_doc.selected_nets.discard(str(n)) or True
                        ),
                        "unselectAllNets": lambda: (
                            self.active_pcb_doc.selected_nets.clear() or True
                        ),
                        "highlightNet": lambda n: (
                            self.active_pcb_doc.highlighted_nets.add(str(n)) or True
                        ),
                        "unhighlightNet": lambda n: (
                            self.active_pcb_doc.highlighted_nets.discard(str(n)) or True
                        ),
                        "unhighlightAllNets": lambda: (
                            self.active_pcb_doc.highlighted_nets.clear() or True
                        ),
                    }
                ),
                "pcb_Primitive": _ApiNamespace(
                    {"getPrimitiveTypeByPrimitiveId": self._pcb_get_primitive_type}
                ),
                "pcb_SelectControl": _ApiNamespace(
                    {
                        "getAllSelectedPrimitives": self._pcb_get_all_selected,
                        "getAllSelectedPrimitives_PrimitiveId": lambda: list(
                            self.active_pcb_doc.selected_ids
                        ),
                        "doSelectPrimitives": self._pcb_select,
                        "clearSelected": lambda: (
                            self.active_pcb_doc.selected_ids.clear() or True
                        ),
                        "doCrossProbeSelect": self._pcb_cross_probe,
                    }
                ),
                "pcb_Drc": _ApiNamespace({"check": self._pcb_drc_check}),
                "pcb_Document": _ApiNamespace(
                    {
                        "save": lambda: (
                            setattr(
                                self.active_pcb_doc,
                                "save_count",
                                self.active_pcb_doc.save_count + 1,
                            )
                            or True
                        ),
                        "navigateToCoordinates": lambda x, y: (
                            setattr(self.active_pcb_doc, "last_navigation", (float(x), float(y)))
                            or True
                        ),
                        "navigateToCoordinate": lambda x, y: (
                            setattr(self.active_pcb_doc, "last_navigation", (float(x), float(y)))
                            or True
                        ),
                    }
                ),
                "pcb_ManufactureData": _ApiNamespace(
                    {
                        "getGerberFile": self._pcb_export_gerber,
                        "getBomFile": self._pcb_export_bom,
                        "getPickAndPlaceFile": self._pcb_export_cpl,
                        "getPdfFile": self._pcb_export_pdf,
                        "getIpcD356AFile": self._pcb_export_ipc,
                        "getDxfFile": self._pcb_export_dxf,
                        "get3DFile": self._pcb_export_3d,
                    }
                ),
            }
        )
