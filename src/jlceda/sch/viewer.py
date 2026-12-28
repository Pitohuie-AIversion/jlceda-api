"""Self-contained interactive offline HTML5 2D schematic viewer with cross-page nets and ERC overlay."""

from __future__ import annotations

import contextlib
import html
import json
import math
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import networkx as nx
from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.errors import ConflictError, ExportError, NotFoundError, ValidationError
from jlceda.core.geometry import Point2D, distance_point_to_segment, rotate_point
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import require_non_empty_str
from jlceda.lib.models import PinElectricalType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.sch.document import SCH_Document
from jlceda.sch.erc import ErcViolation, SCH_DRC
from jlceda.sch.netlist import CONNECTIVITY_TOL_MM, _is_power_net_name, build_connectivity_graph
from jlceda.sch.primitives import (
    SCH_PrimitiveArc,
    SCH_PrimitiveBus,
    SCH_PrimitiveCircle,
    SCH_PrimitiveComponent,
    SCH_PrimitiveJunction,
    SCH_PrimitiveLine,
    SCH_PrimitiveNetFlag,
    SCH_PrimitiveNetPort,
    SCH_PrimitivePolygon,
    SCH_PrimitiveRectangle,
    SCH_PrimitiveText,
    SCH_PrimitiveWire,
)

__all__ = [
    "SchematicViewerOptions",
    "SchematicViewerPageSummary",
    "SchematicViewerSummary",
    "build_schematic_viewer_data",
    "export_schematic_viewer",
]

_FALLBACK_BBOX: tuple[float, float, float, float] = (0.0, 0.0, 297.0, 210.0)
_SHEET_MARGIN_MM = 7.62
_MIN_SPAN_MM = 20.0
_SYNTHETIC_BODY_HALF_MM = 1.27
_ARC_SEGMENTS = 32
_POS_RE = re.compile(r"\((-?\d+(?:\.\d+)?), (-?\d+(?:\.\d+)?)\)")
_ERC_PIN_RE = re.compile(r"pin (\S+?)\.(\S+) \(")


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


class SchematicViewerOptions(JlcBaseModel):
    """Configuration for interactive schematic viewer generation."""

    title: str | None = None
    include_erc: bool = True
    include_net_labels: bool = True
    include_pin_numbers: bool = True
    include_grid: bool = True
    page_uuid: str | None = None

    @field_validator("title", "page_uuid", mode="before")
    @classmethod
    def _validate_optional_text(cls, value: Any, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        return require_non_empty_str(value, info.field_name or "value")

    @field_validator(
        "include_erc",
        "include_net_labels",
        "include_pin_numbers",
        "include_grid",
        mode="before",
    )
    @classmethod
    def _validate_flags(cls, value: Any, info: ValidationInfo) -> bool:
        if not isinstance(value, bool):
            raise ValidationError(
                f"{info.field_name} must be a bool, got {type(value).__name__}",
                details={"field": info.field_name},
            )
        return value


class SchematicViewerPageSummary(JlcBaseModel):
    """Per-page metrics for the interactive schematic viewer."""

    index: int
    uuid: str
    name: str
    sheet_number: int
    component_count: int = 0
    pin_count: int = 0
    wire_count: int = 0
    bus_count: int = 0
    net_flag_count: int = 0
    junction_count: int = 0
    no_connect_count: int = 0
    erc_errors: int = 0
    erc_warnings: int = 0


class SchematicViewerSummary(JlcBaseModel):
    """Summary metrics produced alongside interactive HTML5 schematic viewer data."""

    title: str
    project_name: str
    page_count: int
    pages: list[SchematicViewerPageSummary] = Field(default_factory=list)
    component_count: int = 0
    pin_count: int = 0
    wire_count: int = 0
    bus_count: int = 0
    net_flag_count: int = 0
    junction_count: int = 0
    no_connect_count: int = 0
    net_count: int = 0
    erc_errors: int = 0
    erc_warnings: int = 0
    erc_passed: bool | None = None
    output_path: str | None = None
    html_bytes: int = 0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _r(value: float) -> float:
    """Round to 4 decimals (0.1 micron) and normalize negative zero."""
    return round(float(value), 4) + 0.0


def _pt(x: float, y: float) -> list[float]:
    return [_r(x), _r(y)]


class _BBox:
    """Mutable axis-aligned bounding box accumulator (mm)."""

    def __init__(self) -> None:
        self.min_x = math.inf
        self.min_y = math.inf
        self.max_x = -math.inf
        self.max_y = -math.inf

    @property
    def valid(self) -> bool:
        return self.min_x <= self.max_x and self.min_y <= self.max_y

    def add(self, x: float, y: float) -> None:
        if not (math.isfinite(x) and math.isfinite(y)):
            return
        self.min_x = min(self.min_x, x)
        self.min_y = min(self.min_y, y)
        self.max_x = max(self.max_x, x)
        self.max_y = max(self.max_y, y)

    def add_points(self, pts: Sequence[Sequence[float]]) -> None:
        for p in pts:
            self.add(p[0], p[1])

    def add_circle(self, cx: float, cy: float, r: float) -> None:
        self.add(cx - r, cy - r)
        self.add(cx + r, cy + r)

    def merge(self, other: _BBox) -> None:
        if other.valid:
            self.add(other.min_x, other.min_y)
            self.add(other.max_x, other.max_y)

    def as_list(self) -> list[float]:
        return [_r(self.min_x), _r(self.min_y), _r(self.max_x), _r(self.max_y)]

    def padded_sheet(self) -> list[float]:
        """Return a padded bbox with a minimum span, or the fallback sheet when empty."""
        if not self.valid:
            return [_r(v) for v in _FALLBACK_BBOX]
        min_x = self.min_x - _SHEET_MARGIN_MM
        min_y = self.min_y - _SHEET_MARGIN_MM
        max_x = self.max_x + _SHEET_MARGIN_MM
        max_y = self.max_y + _SHEET_MARGIN_MM
        if max_x - min_x < _MIN_SPAN_MM:
            mid = (max_x + min_x) / 2.0
            min_x, max_x = mid - _MIN_SPAN_MM / 2.0, mid + _MIN_SPAN_MM / 2.0
        if max_y - min_y < _MIN_SPAN_MM:
            mid = (max_y + min_y) / 2.0
            min_y, max_y = mid - _MIN_SPAN_MM / 2.0, mid + _MIN_SPAN_MM / 2.0
        return [_r(min_x), _r(min_y), _r(max_x), _r(max_y)]


def _normalize_pages(
    sch_docs: SCH_Document | Sequence[SCH_Document] | Mapping[str, SCH_Document],
) -> list[tuple[str, SCH_Document]]:
    """Normalize a single doc, a sequence of docs, or a mapping into ordered (key, doc) pairs."""
    pages: list[tuple[str, SCH_Document]] = []
    if isinstance(sch_docs, SCH_Document):
        pages.append((sch_docs.doc_uuid, sch_docs))
    elif isinstance(sch_docs, Mapping):
        for key, doc in sch_docs.items():
            if not isinstance(key, str) or not key.strip():
                raise ValidationError(
                    f"Schematic mapping keys must be non-empty strings, got {key!r}"
                )
            if not isinstance(doc, SCH_Document):
                raise ValidationError(
                    f"Expected SCH_Document for page {key!r}, got {type(doc).__name__}"
                )
            pages.append((key, doc))
    elif isinstance(sch_docs, Sequence) and not isinstance(sch_docs, (str, bytes)):
        for doc in sch_docs:
            if not isinstance(doc, SCH_Document):
                raise ValidationError(
                    f"Expected SCH_Document instances, got {type(doc).__name__}"
                )
            pages.append((doc.doc_uuid, doc))
    else:
        raise ValidationError(
            "sch_docs must be a SCH_Document, a sequence of SCH_Document, "
            f"or a mapping of page key to SCH_Document, got {type(sch_docs).__name__}"
        )
    if not pages:
        raise ValidationError("At least one schematic page is required to build the viewer")
    return pages


def _transform_point(
    comp: SCH_PrimitiveComponent, x: float, y: float
) -> tuple[float, float]:
    """Apply component mirror + rotation + translation (identical to world_pin_position)."""
    rotated = rotate_point(
        Point2D(x=x, y=y),
        Point2D(x=0.0, y=0.0),
        comp.rotation,
        mirrored=comp.mirrored,
    )
    return comp.x + rotated.x, comp.y + rotated.y


def _num(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    value = float(value)
    return value if math.isfinite(value) else default


def _xy(value: Any) -> tuple[float, float] | None:
    if isinstance(value, Mapping):
        if "x" in value and "y" in value:
            return _num(value["x"]), _num(value["y"])
        return None
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        if isinstance(value[0], bool) or isinstance(value[1], bool):
            return None
        if isinstance(value[0], (int, float)) and isinstance(value[1], (int, float)):
            return _num(value[0]), _num(value[1])
    return None


def _points_of(value: Any) -> list[tuple[float, float]]:
    if not isinstance(value, (list, tuple)):
        return []
    pts: list[tuple[float, float]] = []
    for item in value:
        xy = _xy(item)
        if xy is not None:
            pts.append(xy)
    return pts


def _arc_points(
    start: tuple[float, float],
    refer: tuple[float, float],
    end: tuple[float, float],
) -> list[tuple[float, float]]:
    """Sample the circular arc through three points (falls back to a polyline when collinear)."""
    ax, ay = start
    bx, by = refer
    cx, cy = end
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return [start, refer, end]
    ux = (
        (ax * ax + ay * ay) * (by - cy)
        + (bx * bx + by * by) * (cy - ay)
        + (cx * cx + cy * cy) * (ay - by)
    ) / d
    uy = (
        (ax * ax + ay * ay) * (cx - bx)
        + (bx * bx + by * by) * (ax - cx)
        + (cx * cx + cy * cy) * (bx - ax)
    ) / d
    radius = math.hypot(ax - ux, ay - uy)
    a1 = math.atan2(ay - uy, ax - ux)
    am = math.atan2(by - uy, bx - ux)
    a2 = math.atan2(cy - uy, cx - ux)
    two_pi = 2.0 * math.pi
    ccw_sweep = (a2 - a1) % two_pi
    mid_off = (am - a1) % two_pi
    sweep = ccw_sweep if mid_off <= ccw_sweep else ccw_sweep - two_pi
    pts = [
        (
            ux + radius * math.cos(a1 + sweep * i / _ARC_SEGMENTS),
            uy + radius * math.sin(a1 + sweep * i / _ARC_SEGMENTS),
        )
        for i in range(_ARC_SEGMENTS + 1)
    ]
    pts[0] = start
    pts[-1] = end
    return pts


def _arc_points_center(
    center: tuple[float, float], radius: float, start_deg: float, end_deg: float
) -> list[tuple[float, float]]:
    """Sample a CCW circular arc from start_deg to end_deg."""
    sweep = (end_deg - start_deg) % 360.0
    if sweep == 0.0 and end_deg != start_deg:
        sweep = 360.0
    return [
        (
            center[0] + radius * math.cos(math.radians(start_deg + sweep * i / _ARC_SEGMENTS)),
            center[1] + radius * math.sin(math.radians(start_deg + sweep * i / _ARC_SEGMENTS)),
        )
        for i in range(_ARC_SEGMENTS + 1)
    ]


def _symbol_graphics_local(
    graphics: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize LIB_Symbol graphics into local-space records.

    Each record has ``type`` (rect, line, polyline, polygon, arc, circle, text), ``points``
    (local coordinates; circle uses one centre point) and optional ``r``, ``text``, ``filled``.
    """
    out: list[dict[str, Any]] = []
    for g in graphics:
        if not isinstance(g, Mapping):
            continue
        gtype = str(g.get("type", "")).lower()
        filled = bool(g.get("filled", g.get("fill", False)))
        if gtype in ("rect", "rectangle"):
            x1, y1 = _num(g.get("x1")), _num(g.get("y1"))
            x2, y2 = _num(g.get("x2")), _num(g.get("y2"))
            corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
            rot = _num(g.get("rotation"))
            if rot % 360.0 != 0.0:
                mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
                c, s = math.cos(math.radians(rot)), math.sin(math.radians(rot))
                corners = [
                    (mx + (px - mx) * c - (py - my) * s, my + (px - mx) * s + (py - my) * c)
                    for px, py in corners
                ]
            out.append({"type": "rect", "points": corners, "filled": filled})
        elif gtype in ("line", "polyline", "poly", "polygon"):
            pts = _points_of(g.get("points"))
            if len(pts) < 2:
                a = _xy(g.get("start", [g.get("x1"), g.get("y1")]))
                b = _xy(g.get("end", [g.get("x2"), g.get("y2")]))
                pts = [p for p in (a, b) if p is not None]
            if len(pts) < 2:
                continue
            closed = gtype == "polygon" or bool(g.get("closed", False))
            norm_type = "polygon" if closed else ("line" if len(pts) == 2 else "polyline")
            out.append({"type": norm_type, "points": pts, "filled": filled and closed})
        elif gtype == "circle":
            r = abs(_num(g.get("r", g.get("radius"))))
            if r <= 0.0:
                continue
            out.append(
                {
                    "type": "circle",
                    "points": [(_num(g.get("cx")), _num(g.get("cy")))],
                    "r": r,
                    "filled": filled,
                }
            )
        elif gtype == "arc":
            start, refer, end = _xy(g.get("start")), _xy(g.get("refer")), _xy(g.get("end"))
            if start is not None and refer is not None and end is not None:
                pts = _arc_points(start, refer, end)
            else:
                center = _xy(g.get("center"))
                radius = abs(_num(g.get("radius")))
                if center is None or radius <= 0.0:
                    continue
                pts = _arc_points_center(
                    center,
                    radius,
                    _num(g.get("start_deg", g.get("start_angle"))),
                    _num(g.get("end_deg", g.get("end_angle"))),
                )
            out.append({"type": "arc", "points": pts, "filled": False})
        elif gtype == "text":
            text = str(g.get("text", ""))
            if not text.strip():
                continue
            out.append(
                {
                    "type": "text",
                    "points": [(_num(g.get("x")), _num(g.get("y")))],
                    "text": text,
                    "size": max(0.5, _num(g.get("size", g.get("font_size")), 1.27)),
                    "rotation": _num(g.get("rotation")),
                }
            )
    return out


def _pin_local_segment(pin: Any) -> tuple[tuple[float, float], tuple[float, float]]:
    """Return (connection point, body-side end) of a pin in component-local coordinates."""
    theta = math.radians(pin.rotation)
    ex = pin.x + pin.length * math.cos(theta)
    ey = pin.y + pin.length * math.sin(theta)
    return (pin.x, pin.y), (ex, ey)


def _synthetic_body(comp: SCH_PrimitiveComponent) -> list[dict[str, Any]]:
    """Infer a body rectangle from pin inner ends when a symbol has no graphics."""
    pts: list[tuple[float, float]] = []
    for pin in comp.pins:
        pts.append(_pin_local_segment(pin)[1])
    if not pts:
        h = _SYNTHETIC_BODY_HALF_MM * 2.0
        return [
            {
                "type": "rect",
                "points": [(-h, -h), (h, -h), (h, h), (-h, h)],
                "filled": False,
                "synthetic": True,
            }
        ]
    min_x = min(p[0] for p in pts)
    max_x = max(p[0] for p in pts)
    min_y = min(p[1] for p in pts)
    max_y = max(p[1] for p in pts)
    if max_x - min_x < 1e-6:
        min_x -= _SYNTHETIC_BODY_HALF_MM
        max_x += _SYNTHETIC_BODY_HALF_MM
    if max_y - min_y < 1e-6:
        min_y -= _SYNTHETIC_BODY_HALF_MM
        max_y += _SYNTHETIC_BODY_HALF_MM
    return [
        {
            "type": "rect",
            "points": [(min_x, min_y), (max_x, min_y), (max_x, max_y), (min_x, max_y)],
            "filled": False,
            "synthetic": True,
        }
    ]


# ---------------------------------------------------------------------------
# Connectivity: node -> net name across all pages
# ---------------------------------------------------------------------------


class _NetInfo:
    """Resolved electrical net (one connected component of the full connectivity graph)."""

    __slots__ = ("id", "is_power", "name")

    def __init__(self, net_id: int, name: str | None, is_power: bool) -> None:
        self.id = net_id
        self.name = name
        self.is_power = is_power


def _resolve_node_nets(docs: Sequence[SCH_Document]) -> dict[Any, _NetInfo]:
    """Map every connectivity-graph node id to its resolved net (same naming as SCH_Netlist)."""
    _, full = build_connectivity_graph(docs, tol=CONNECTIVITY_TOL_MM)
    node_net: dict[Any, _NetInfo] = {}
    next_id = 0
    for component_nodes in nx.connected_components(full):
        explicit: set[str] = set()
        physical: list[tuple[str, str, str]] = []
        is_power = False
        for nid in component_nodes:
            attrs = full.nodes[nid]
            kind = attrs.get("kind")
            if kind == "flag":
                flag: SCH_PrimitiveNetFlag = attrs["flag"]
                explicit.add(flag.net_name)
                if flag.flag_type in ("POWER", "GND"):
                    is_power = True
            elif kind == "port":
                explicit.add(attrs["port"].net_name)
            elif kind == "wire_pt":
                wire: SCH_PrimitiveWire = attrs["wire"]
                if wire.net_name:
                    explicit.add(wire.net_name)
            elif kind == "pin":
                comp: SCH_PrimitiveComponent = attrs["component"]
                pin = attrs["pin"]
                if pin.net_override:
                    explicit.add(pin.net_override)
                if comp.is_virtual:
                    is_power = True
                    continue
                physical.append((attrs["sheet_name"], comp.designator, pin.pin_number))
        name: str | None
        if explicit:
            name = sorted(explicit)[0]
        elif physical:
            first = sorted(physical)[0]
            name = f"NET_{first[1]}_{first[2]}"
        else:
            name = None
        if name is not None and _is_power_net_name(name):
            is_power = True
        info = _NetInfo(next_id, name, is_power)
        next_id += 1
        for nid in component_nodes:
            node_net[nid] = info
    return node_net


# ---------------------------------------------------------------------------
# Payload builder
# ---------------------------------------------------------------------------


def _lookup_component_metadata(
    comp: SCH_PrimitiveComponent,
    lib_registry: LIB_LibrariesList | None,
) -> dict[str, Any]:
    attrs = comp.attributes

    def _attr(*keys: str) -> str:
        for key in keys:
            for k, v in attrs.items():
                if str(k).strip().lower().replace(" ", "_") == key and v not in (None, ""):
                    return str(v)
        return ""

    lcsc = _attr("lcsc_part", "lcsc", "supplier_part", "lcsc_part_number")
    mpn = _attr("mpn", "manufacturer_part")
    manufacturer = _attr("manufacturer")
    footprint = _attr("footprint", "footprint_name")
    symbol_name = ""
    if lib_registry is not None:
        try:
            device = lib_registry.get_device(comp.device_uuid)
        except NotFoundError:
            device = None
        if device is not None:
            lcsc = lcsc or (device.lcsc_part or "")
            mpn = mpn or (device.mpn or "")
            manufacturer = manufacturer or (device.manufacturer or "")
        try:
            symbol_name = lib_registry.get_symbol(comp.symbol_uuid).name
        except NotFoundError:
            symbol_name = ""
        if not footprint and comp.footprint_uuid:
            try:
                footprint = lib_registry.get_footprint(comp.footprint_uuid).name
            except NotFoundError:
                footprint = ""
    if not footprint and comp.footprint_uuid:
        footprint = comp.footprint_uuid
    return {
        "lcsc_part": lcsc,
        "mpn": mpn,
        "manufacturer": manufacturer,
        "footprint": footprint,
        "symbol": symbol_name,
    }


def _text_world_rotation(comp: SCH_PrimitiveComponent, local_rotation: float) -> float:
    """World text angle (deg CCW): mirror about the vertical axis, then rotate with the component."""
    angle = 180.0 - local_rotation if comp.mirrored else local_rotation
    return (angle + comp.rotation) % 360.0


def _build_component_record(
    comp: SCH_PrimitiveComponent,
    page_index: int,
    lib_registry: LIB_LibrariesList | None,
    node_net: Mapping[Any, _NetInfo],
    bbox: _BBox,
) -> dict[str, Any]:
    local_graphics: list[dict[str, Any]] = []
    if lib_registry is not None:
        try:
            symbol = lib_registry.get_symbol(comp.symbol_uuid)
            local_graphics = _symbol_graphics_local(symbol.graphics)
        except NotFoundError:
            local_graphics = []
    if not local_graphics:
        local_graphics = _synthetic_body(comp)

    comp_bbox = _BBox()
    graphics_out: list[dict[str, Any]] = []
    for g in local_graphics:
        world = [_transform_point(comp, px, py) for px, py in g["points"]]
        rec: dict[str, Any] = {"type": g["type"], "points": [_pt(x, y) for x, y in world]}
        if g["type"] == "circle":
            rec["r"] = _r(g["r"])
            comp_bbox.add_circle(world[0][0], world[0][1], g["r"])
        elif g["type"] == "text":
            rec["text"] = g["text"]
            rec["size"] = _r(g["size"])
            rec["rotation"] = _r(_text_world_rotation(comp, g["rotation"]))
        else:
            comp_bbox.add_points(rec["points"])
        if g.get("filled"):
            rec["filled"] = True
        if g.get("synthetic"):
            rec["synthetic"] = True
        graphics_out.append(rec)

    pins_out: list[dict[str, Any]] = []
    for pin in comp.pins:
        (lx, ly), (ex, ey) = _pin_local_segment(pin)
        wx, wy = _transform_point(comp, lx, ly)
        bx, by = _transform_point(comp, ex, ey)
        comp_bbox.add(wx, wy)
        comp_bbox.add(bx, by)
        net = node_net.get(("pin", page_index, comp.uuid, pin.uuid))
        angle = math.degrees(math.atan2(by - wy, bx - wx)) if pin.length > 0 else 0.0
        pins_out.append(
            {
                "uuid": pin.uuid,
                "number": pin.pin_number,
                "name": pin.pin_name,
                "type": pin.electrical_type.value,
                "x": _r(wx),
                "y": _r(wy),
                "x2": _r(bx),
                "y2": _r(by),
                "angle": _r(angle),
                "length": _r(pin.length),
                "net": net.name if net is not None and net.name is not None else "",
                "net_id": net.id if net is not None and net.name is not None else -1,
                "nc": pin.electrical_type == PinElectricalType.NC,
            }
        )

    if not comp_bbox.valid:
        comp_bbox.add(comp.x, comp.y)
    bbox.merge(comp_bbox)
    meta = _lookup_component_metadata(comp, lib_registry)
    return {
        "uuid": comp.uuid,
        "designator": comp.designator,
        "name": comp.name,
        "value": comp.value,
        "x": _r(comp.x),
        "y": _r(comp.y),
        "rotation": _r(comp.rotation),
        "mirrored": comp.mirrored,
        "is_virtual": comp.is_virtual,
        "bom_exclude": comp.bom_exclude,
        "device_uuid": comp.device_uuid,
        "symbol_uuid": comp.symbol_uuid,
        "footprint_uuid": comp.footprint_uuid or "",
        "lcsc_part": meta["lcsc_part"],
        "mpn": meta["mpn"],
        "manufacturer": meta["manufacturer"],
        "footprint": meta["footprint"],
        "symbol": meta["symbol"],
        "attributes": {str(k): _json_scalar(v) for k, v in comp.attributes.items()},
        "bbox": comp_bbox.as_list(),
        "graphics": graphics_out,
        "pins": pins_out,
    }


def _json_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    return str(value)


def _build_shape(prim: Any, bbox: _BBox) -> dict[str, Any] | None:
    """Convert a non-electrical graphic primitive to a viewer shape record."""
    if isinstance(prim, SCH_PrimitiveLine):
        pts = [_pt(prim.start.x, prim.start.y), _pt(prim.end.x, prim.end.y)]
        bbox.add_points(pts)
        return {"uuid": prim.uuid, "type": "line", "points": pts, "width": _r(prim.width)}
    if isinstance(prim, SCH_PrimitiveRectangle):
        x1, y1 = prim.x, prim.y
        x2, y2 = prim.x + prim.width, prim.y + prim.height
        pts = [_pt(x1, y1), _pt(x2, y1), _pt(x2, y2), _pt(x1, y2)]
        bbox.add_points(pts)
        return {
            "uuid": prim.uuid,
            "type": "rect",
            "points": pts,
            "width": _r(prim.stroke_width),
            "filled": prim.filled,
        }
    if isinstance(prim, SCH_PrimitivePolygon):
        pts = [_pt(p.x, p.y) for p in prim.points]
        bbox.add_points(pts)
        return {
            "uuid": prim.uuid,
            "type": "polygon",
            "points": pts,
            "width": _r(prim.stroke_width),
            "filled": prim.filled,
        }
    if isinstance(prim, SCH_PrimitiveCircle):
        bbox.add_circle(prim.center.x, prim.center.y, prim.radius)
        return {
            "uuid": prim.uuid,
            "type": "circle",
            "points": [_pt(prim.center.x, prim.center.y)],
            "r": _r(prim.radius),
            "width": _r(prim.width),
            "filled": prim.filled,
        }
    if isinstance(prim, SCH_PrimitiveArc):
        pts = [
            _pt(x, y)
            for x, y in _arc_points_center(
                (prim.center.x, prim.center.y),
                prim.radius,
                prim.start_angle,
                prim.end_angle,
            )
        ]
        bbox.add_points(pts)
        return {"uuid": prim.uuid, "type": "arc", "points": pts, "width": _r(prim.width)}
    return None


def _locate_violation(
    violation: ErcViolation,
    pages: Sequence[dict[str, Any]],
    primitive_index: Mapping[str, tuple[int, float, float]],
    comp_pin_index: Mapping[tuple[str, str], tuple[int, float, float]],
    name_to_page: Mapping[str, int],
) -> list[dict[str, Any]]:
    """Resolve world coordinates and page references for an ERC violation."""
    locations: list[dict[str, Any]] = []
    pin_match = _ERC_PIN_RE.search(violation.message) if violation.rule_id == "ERC005" else None
    if pin_match is not None:
        found = comp_pin_index.get((pin_match.group(1), pin_match.group(2)))
        if found is not None:
            locations.append({"page": found[0], "x": _r(found[1]), "y": _r(found[2])})
    elif violation.rule_id == "ERC008":
        page_idx = name_to_page.get(violation.sheet_name)
        coords = [(float(a), float(b)) for a, b in _POS_RE.findall(violation.message)]
        if page_idx is None and violation.primitive_uuids:
            hit = primitive_index.get(violation.primitive_uuids[0])
            page_idx = hit[0] if hit is not None else None
        if page_idx is not None:
            for cx, cy in coords:
                locations.append({"page": page_idx, "x": _r(cx), "y": _r(cy)})
    if not locations:
        for uid in violation.primitive_uuids:
            hit = primitive_index.get(uid)
            if hit is not None:
                locations.append({"page": hit[0], "x": _r(hit[1]), "y": _r(hit[2])})
    if not locations:
        page_idx = name_to_page.get(violation.sheet_name, 0)
        bb = pages[page_idx]["bbox"] if pages else list(_FALLBACK_BBOX)
        locations.append(
            {
                "page": page_idx,
                "x": _r((bb[0] + bb[2]) / 2.0),
                "y": _r((bb[1] + bb[3]) / 2.0),
                "approximate": True,
            }
        )
    seen: set[tuple[int, float, float]] = set()
    unique: list[dict[str, Any]] = []
    for loc in locations:
        key = (loc["page"], loc["x"], loc["y"])
        if key not in seen:
            seen.add(key)
            unique.append(loc)
    return unique


def build_schematic_viewer_data(
    sch_docs: SCH_Document | Sequence[SCH_Document] | Mapping[str, SCH_Document],
    *,
    lib_registry: LIB_LibrariesList | None = None,
    project_name: str | None = None,
    options: SchematicViewerOptions | None = None,
) -> dict[str, Any]:
    """Build a JSON-serializable payload for the interactive 2D schematic viewer."""
    opts = options if options is not None else SchematicViewerOptions()
    if not isinstance(opts, SchematicViewerOptions):
        raise ValidationError("options must be a SchematicViewerOptions instance or None")
    if project_name is not None:
        project_name = require_non_empty_str(project_name, "project_name")
    pages_in = _normalize_pages(sch_docs)
    docs = [doc for _, doc in pages_in]

    initial_page = 0
    if opts.page_uuid is not None:
        matches = [
            i
            for i, (key, doc) in enumerate(pages_in)
            if opts.page_uuid in (doc.doc_uuid, key)
        ] or [i for i, (_, doc) in enumerate(pages_in) if doc.name == opts.page_uuid]
        if not matches:
            raise NotFoundError(
                f"Schematic page not found: {opts.page_uuid!r}",
                details={"page_uuid": opts.page_uuid},
            )
        initial_page = matches[0]

    resolved_project = project_name if project_name is not None else "Schematic"
    title = opts.title if opts.title is not None else f"{resolved_project} - Schematic Viewer"

    node_net = _resolve_node_nets(docs)

    pages_out: list[dict[str, Any]] = []
    page_summaries: list[SchematicViewerPageSummary] = []
    primitive_index: dict[str, tuple[int, float, float]] = {}
    comp_pin_index: dict[tuple[str, str], tuple[int, float, float]] = {}
    name_to_page: dict[str, int] = {}
    net_dir: dict[int, dict[str, Any]] = {}

    def _net_entry(info: _NetInfo, name: str) -> dict[str, Any]:
        entry = net_dir.get(info.id)
        if entry is None:
            entry = {"name": name, "is_power": info.is_power, "pages": set(), "pins": []}
            net_dir[info.id] = entry
        elif info.is_power:
            entry["is_power"] = True
        return entry

    for page_idx, (key, doc) in enumerate(pages_in):
        name_to_page.setdefault(doc.name, page_idx)
        bbox = _BBox()
        components: list[dict[str, Any]] = []
        wires: list[dict[str, Any]] = []
        buses: list[dict[str, Any]] = []
        junctions: list[dict[str, Any]] = []
        net_flags: list[dict[str, Any]] = []
        texts: list[dict[str, Any]] = []
        shapes: list[dict[str, Any]] = []
        no_connects: list[dict[str, Any]] = []
        raw_buses: list[SCH_PrimitiveBus] = []

        for prim in doc.list_primitives():
            if isinstance(prim, SCH_PrimitiveComponent):
                rec = _build_component_record(prim, page_idx, lib_registry, node_net, bbox)
                components.append(rec)
                primitive_index[prim.uuid] = (page_idx, prim.x, prim.y)
                for pin_rec in rec["pins"]:
                    primitive_index[pin_rec["uuid"]] = (page_idx, pin_rec["x"], pin_rec["y"])
                    comp_pin_index[(prim.designator, pin_rec["number"])] = (
                        page_idx,
                        pin_rec["x"],
                        pin_rec["y"],
                    )
                    if pin_rec["nc"]:
                        no_connects.append(
                            {
                                "x": pin_rec["x"],
                                "y": pin_rec["y"],
                                "designator": prim.designator,
                                "pin": pin_rec["number"],
                            }
                        )
                    if pin_rec["net"]:
                        info = node_net[("pin", page_idx, prim.uuid, pin_rec["uuid"])]
                        entry = _net_entry(info, pin_rec["net"])
                        entry["pages"].add(page_idx)
                        if not prim.is_virtual:
                            entry["pins"].append(
                                {
                                    "designator": prim.designator,
                                    "pin": pin_rec["number"],
                                    "pin_name": pin_rec["name"],
                                    "page": page_idx,
                                    "component": prim.uuid,
                                }
                            )
            elif isinstance(prim, SCH_PrimitiveWire):
                info = node_net[("wire_pt", page_idx, prim.uuid, 0)]
                net_name = info.name or ""
                pts = [_pt(p.x, p.y) for p in prim.points]
                bbox.add_points(pts)
                wires.append(
                    {
                        "uuid": prim.uuid,
                        "points": pts,
                        "net": net_name,
                        "net_id": info.id if net_name else -1,
                    }
                )
                primitive_index[prim.uuid] = (page_idx, pts[0][0], pts[0][1])
                if net_name:
                    _net_entry(info, net_name)["pages"].add(page_idx)
            elif isinstance(prim, SCH_PrimitiveBus):
                raw_buses.append(prim)
                pts = [_pt(p.x, p.y) for p in prim.points]
                bbox.add_points(pts)
                buses.append(
                    {
                        "uuid": prim.uuid,
                        "points": pts,
                        "name": prim.bus_name,
                        "members": list(prim.members),
                    }
                )
                primitive_index[prim.uuid] = (page_idx, pts[0][0], pts[0][1])
            elif isinstance(prim, SCH_PrimitiveNetFlag):
                info = node_net[("flag", page_idx, prim.uuid)]
                bbox.add(prim.x, prim.y)
                resolved = info.name or prim.net_name
                net_flags.append(
                    {
                        "uuid": prim.uuid,
                        "net": resolved,
                        "net_id": info.id,
                        "label": prim.net_name,
                        "type": prim.flag_type,
                        "x": _r(prim.x),
                        "y": _r(prim.y),
                        "rotation": _r(prim.rotation),
                    }
                )
                primitive_index[prim.uuid] = (page_idx, prim.x, prim.y)
                _net_entry(info, resolved)["pages"].add(page_idx)
            elif isinstance(prim, SCH_PrimitiveNetPort):
                info = node_net[("port", page_idx, prim.uuid)]
                bbox.add(prim.x, prim.y)
                resolved = info.name or prim.net_name
                net_flags.append(
                    {
                        "uuid": prim.uuid,
                        "net": resolved,
                        "net_id": info.id,
                        "label": prim.net_name,
                        "type": "NET_PORT",
                        "direction": prim.direction,
                        "sheet_link": prim.sheet_link or "",
                        "x": _r(prim.x),
                        "y": _r(prim.y),
                        "rotation": 0.0,
                    }
                )
                primitive_index[prim.uuid] = (page_idx, prim.x, prim.y)
                _net_entry(info, resolved)["pages"].add(page_idx)
            elif isinstance(prim, SCH_PrimitiveJunction):
                bbox.add(prim.x, prim.y)
                junctions.append({"uuid": prim.uuid, "x": _r(prim.x), "y": _r(prim.y)})
                primitive_index[prim.uuid] = (page_idx, prim.x, prim.y)
            elif isinstance(prim, SCH_PrimitiveText):
                bbox.add(prim.x, prim.y)
                texts.append(
                    {
                        "uuid": prim.uuid,
                        "text": prim.text,
                        "x": _r(prim.x),
                        "y": _r(prim.y),
                        "size": _r(prim.font_size),
                        "rotation": _r(prim.rotation),
                    }
                )
                primitive_index[prim.uuid] = (page_idx, prim.x, prim.y)
            else:
                shape = _build_shape(prim, bbox)
                if shape is not None:
                    shapes.append(shape)

        # Bus entries: net-named wire endpoints that touch a bus segment.
        bus_entries: list[dict[str, Any]] = []
        for bus in raw_buses:
            segs = [(bus.points[i - 1], bus.points[i]) for i in range(1, len(bus.points))]
            for wire in wires:
                if not wire["net"]:
                    continue
                for end_pt in (wire["points"][0], wire["points"][-1]):
                    p = Point2D(x=end_pt[0], y=end_pt[1])
                    if any(distance_point_to_segment(p, a, b) <= CONNECTIVITY_TOL_MM for a, b in segs):
                        bus_entries.append(
                            {
                                "bus": bus.bus_name,
                                "bus_uuid": bus.uuid,
                                "wire": wire["uuid"],
                                "net": wire["net"],
                                "x": end_pt[0],
                                "y": end_pt[1],
                            }
                        )

        pins_total = sum(len(c["pins"]) for c in components)
        page_summaries.append(
            SchematicViewerPageSummary(
                index=page_idx,
                uuid=doc.doc_uuid,
                name=doc.name,
                sheet_number=doc.sheet_number,
                component_count=len(components),
                pin_count=pins_total,
                wire_count=len(wires),
                bus_count=len(buses),
                net_flag_count=len(net_flags),
                junction_count=len(junctions),
                no_connect_count=len(no_connects),
            )
        )
        pages_out.append(
            {
                "index": page_idx,
                "key": key,
                "uuid": doc.doc_uuid,
                "name": doc.name,
                "sheet_number": doc.sheet_number,
                "bbox": bbox.padded_sheet(),
                "has_content": bbox.valid,
                "components": components,
                "wires": wires,
                "buses": buses,
                "bus_entries": bus_entries,
                "junctions": junctions,
                "net_flags": net_flags,
                "no_connects": no_connects,
                "texts": texts,
                "shapes": shapes,
                "erc": [],
            }
        )

    # ERC overlay
    erc_block: dict[str, Any] = {
        "enabled": opts.include_erc,
        "passed": None,
        "errors": 0,
        "warnings": 0,
        "issues": [],
    }
    if opts.include_erc:
        report = SCH_DRC().check(docs, lib_registry=lib_registry)
        erc_block["passed"] = report.passed
        erc_block["errors"] = report.error_count
        erc_block["warnings"] = report.warning_count
        for n, violation in enumerate(report.violations):
            locations = _locate_violation(
                violation, pages_out, primitive_index, comp_pin_index, name_to_page
            )
            issue = {
                "id": n,
                "rule_id": violation.rule_id,
                "severity": violation.severity.value,
                "message": violation.message,
                "sheet_name": violation.sheet_name,
                "designators": list(violation.designators),
                "net": violation.net_name or "",
                "page": locations[0]["page"],
                "x": locations[0]["x"],
                "y": locations[0]["y"],
                "locations": locations,
            }
            erc_block["issues"].append(issue)
            for loc in locations:
                pages_out[loc["page"]]["erc"].append(
                    {
                        "issue": n,
                        "rule_id": violation.rule_id,
                        "severity": violation.severity.value,
                        "x": loc["x"],
                        "y": loc["y"],
                    }
                )
            first_page = page_summaries[locations[0]["page"]]
            if violation.severity.value == "ERROR":
                first_page.erc_errors += 1
            elif violation.severity.value == "WARNING":
                first_page.erc_warnings += 1

    nets_out: list[dict[str, Any]] = []
    ordered: list[tuple[int, dict[str, Any]]] = []
    for raw_id, entry in net_dir.items():
        entry["pins"].sort(key=lambda p: (p["page"], p["designator"], p["pin"]))
        ordered.append((raw_id, entry))
    ordered.sort(
        key=lambda item: (
            item[1]["name"],
            min(item[1]["pages"]),
            [(p["page"], p["designator"], p["pin"]) for p in item[1]["pins"]],
            item[0],
        )
    )
    raw_to_final: dict[int, int] = {}
    for final_id, (raw_id, entry) in enumerate(ordered):
        raw_to_final[raw_id] = final_id
        pin_list = entry["pins"]
        for pin in pin_list:
            pin["page_name"] = pages_out[pin["page"]]["name"]
        page_indexes = sorted(entry["pages"])
        nets_out.append(
            {
                "id": final_id,
                "name": entry["name"],
                "is_power": bool(entry["is_power"]),
                "pages": page_indexes,
                "page_names": [pages_out[i]["name"] for i in page_indexes],
                "cross_page": len(page_indexes) > 1,
                "pin_count": len(pin_list),
                "pins": pin_list,
            }
        )
    # Rewrite the raw connectivity-component ids to the final directory ids.
    for page_out in pages_out:
        records: list[dict[str, Any]] = list(page_out["wires"]) + list(page_out["net_flags"])
        for comp_rec in page_out["components"]:
            records.extend(comp_rec["pins"])
        for rec in records:
            if rec["net_id"] >= 0:
                rec["net_id"] = raw_to_final[rec["net_id"]]

    summary = SchematicViewerSummary(
        title=title,
        project_name=resolved_project,
        page_count=len(pages_out),
        pages=page_summaries,
        component_count=sum(p.component_count for p in page_summaries),
        pin_count=sum(p.pin_count for p in page_summaries),
        wire_count=sum(p.wire_count for p in page_summaries),
        bus_count=sum(p.bus_count for p in page_summaries),
        net_flag_count=sum(p.net_flag_count for p in page_summaries),
        junction_count=sum(p.junction_count for p in page_summaries),
        no_connect_count=sum(p.no_connect_count for p in page_summaries),
        net_count=len(nets_out),
        erc_errors=int(erc_block["errors"]),
        erc_warnings=int(erc_block["warnings"]),
        erc_passed=erc_block["passed"],
    )

    payload: dict[str, Any] = {
        "schema": "jlceda.sch.viewer/1",
        "title": title,
        "project_name": resolved_project,
        "grid_mm": 2.54,
        "initial_page": initial_page,
        "options": {
            "include_erc": opts.include_erc,
            "include_net_labels": opts.include_net_labels,
            "include_pin_numbers": opts.include_pin_numbers,
            "include_grid": opts.include_grid,
        },
        "pages": pages_out,
        "nets": nets_out,
        "erc": erc_block,
        "summary": summary.model_dump(mode="json"),
    }
    try:
        json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ExportError(
            f"Schematic viewer payload contains non-JSON-serializable or non-finite values: {exc}"
        ) from exc
    return payload


# ---------------------------------------------------------------------------
# HTML rendering
# ---------------------------------------------------------------------------


def _safe_json_for_script(payload: Mapping[str, Any], *, ensure_ascii: bool = False) -> str:
    """Serialize payload and escape characters that are unsafe inside a <script> block."""
    raw = json.dumps(
        payload,
        ensure_ascii=ensure_ascii,
        allow_nan=False,
        separators=(",", ":"),
    )
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__</title>
<style>
  :root {
    --bg: #0b0f17; --panel: #111827; --panel-alt: #161f30; --border: #243044;
    --text: #e5e7eb; --muted: #9ca3af; --accent: #38bdf8; --accent-bg: rgba(56,189,248,0.14);
    --ok: #10b981; --warn: #f59e0b; --err: #ef4444;
    --font-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --font-sans: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; width: 100%; height: 100%; background: var(--bg);
    color: var(--text); font-family: var(--font-sans); font-size: 13px; overflow: hidden; }
  .app { display: grid; grid-template-rows: 48px 34px 1fr; height: 100vh; width: 100vw; }
  .topbar { display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 0 14px; background: var(--panel); border-bottom: 1px solid var(--border); overflow-x: auto; }
  .brand { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .brand-tag { background: var(--accent-bg); color: var(--accent); border: 1px solid rgba(56,189,248,0.35);
    padding: 2px 7px; border-radius: 4px; font-family: var(--font-mono); font-size: 11px; font-weight: 700;
    letter-spacing: 0.04em; flex-shrink: 0; }
  .brand-title { font-weight: 600; font-size: 14px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .toolbar-controls { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
  .btn { background: var(--panel-alt); color: var(--text); border: 1px solid var(--border); border-radius: 5px;
    padding: 5px 10px; font-size: 12px; cursor: pointer; display: inline-flex; align-items: center; gap: 5px;
    white-space: nowrap; font-family: inherit; }
  .btn:hover:not(:disabled) { border-color: var(--accent); color: #fff; }
  .btn.active { background: var(--accent-bg); border-color: var(--accent); color: var(--accent); }
  .pill { padding: 3px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; font-family: var(--font-mono);
    border: 1px solid var(--border); background: var(--panel-alt); white-space: nowrap; }
  .pill.ok { color: var(--ok); border-color: rgba(16,185,129,0.4); }
  .pill.warn { color: var(--warn); border-color: rgba(245,158,11,0.4); }
  .pill.err { color: var(--err); border-color: rgba(239,68,68,0.4); }
  .pagebar { display: flex; align-items: center; gap: 4px; padding: 0 10px; background: var(--panel);
    border-bottom: 1px solid var(--border); overflow-x: auto; }
  .page-tab { background: var(--panel-alt); border: 1px solid var(--border); color: var(--muted); border-radius: 4px 4px 0 0;
    padding: 4px 10px; font-size: 12px; cursor: pointer; white-space: nowrap; font-family: inherit; }
  .page-tab.active { background: var(--accent-bg); border-color: var(--accent); color: var(--accent); }
  .page-tab .dot { display: inline-block; width: 7px; height: 7px; border-radius: 50%; margin-left: 6px; }
  .workspace { display: grid; grid-template-columns: 290px 1fr 340px; min-height: 0; min-width: 0; }
  .sidebar { background: var(--panel); border-right: 1px solid var(--border); display: flex; flex-direction: column;
    min-height: 0; overflow: hidden; }
  .sidebar.right { border-right: none; border-left: 1px solid var(--border); }
  .section { display: flex; flex-direction: column; min-height: 0; border-bottom: 1px solid var(--border); }
  .section.grow { flex: 1 1 0; }
  .section-head { padding: 9px 12px; background: var(--panel-alt); border-bottom: 1px solid var(--border); font-size: 11px;
    font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); display: flex;
    align-items: center; justify-content: space-between; gap: 8px; }
  .section-body { padding: 8px 10px; overflow-y: auto; min-height: 0; }
  .overlay-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 5px 8px; font-size: 12px; }
  .overlay-grid label { display: flex; align-items: center; gap: 5px; cursor: pointer; }
  .search-input { width: 100%; background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 5px; padding: 6px 8px; font-size: 12px; outline: none; }
  .search-input:focus { border-color: var(--accent); }
  .tabs { display: flex; gap: 4px; padding: 6px 10px; border-bottom: 1px solid var(--border); background: var(--panel); }
  .tab { background: var(--panel-alt); border: 1px solid var(--border); color: var(--muted); border-radius: 4px;
    padding: 3px 8px; font-size: 11px; cursor: pointer; font-family: inherit; }
  .tab.active { background: var(--accent-bg); border-color: var(--accent); color: var(--accent); }
  .list-item { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 5px 7px;
    border-radius: 4px; cursor: pointer; font-family: var(--font-mono); font-size: 11px; border: 1px solid transparent; }
  .list-item:hover { background: var(--panel-alt); }
  .list-item.active { background: var(--accent-bg); border-color: rgba(56,189,248,0.45); color: #fff; }
  .list-item .meta { color: var(--muted); font-size: 10px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .canvas-stage { position: relative; background: radial-gradient(circle at center, #111927 0%, #070b12 100%);
    min-width: 0; min-height: 0; overflow: hidden; }
  canvas { display: block; width: 100%; height: 100%; cursor: grab; }
  canvas.panning { cursor: grabbing; }
  .hud-bottom { position: absolute; left: 12px; right: 12px; bottom: 10px; display: flex; align-items: center;
    justify-content: space-between; gap: 10px; pointer-events: none; }
  .hud-card { background: rgba(17,24,39,0.88); border: 1px solid var(--border); padding: 5px 10px; border-radius: 6px;
    font-family: var(--font-mono); font-size: 11px; color: var(--text); pointer-events: auto; display: flex;
    align-items: center; gap: 12px; }
  #jl-error { display: none; position: absolute; top: 8px; left: 8px; right: 8px; z-index: 5; background: #7f1d1d;
    color: #fff; padding: 8px 12px; border-radius: 6px; font-family: var(--font-mono); font-size: 12px; white-space: pre-wrap; }
  .kv { display: grid; grid-template-columns: 96px 1fr; gap: 4px 8px; font-size: 12px; margin-bottom: 10px; }
  .kv .k { color: var(--muted); font-family: var(--font-mono); font-size: 11px; }
  .kv .v { word-break: break-word; font-family: var(--font-mono); font-size: 11px; }
  .card-title { font-size: 15px; font-weight: 700; margin: 2px 0 8px 0; word-break: break-word; }
  table.grid { width: 100%; border-collapse: collapse; font-family: var(--font-mono); font-size: 11px; margin-bottom: 10px; }
  table.grid th { text-align: left; color: var(--muted); font-weight: 600; padding: 3px 4px; border-bottom: 1px solid var(--border); }
  table.grid td { padding: 3px 4px; border-bottom: 1px solid rgba(36,48,68,0.6); word-break: break-word; }
  table.grid tr.hl td { background: var(--accent-bg); }
  .link { color: var(--accent); cursor: pointer; text-decoration: underline; background: none; border: none; padding: 0;
    font: inherit; }
  .badge { display: inline-block; margin: 0 4px 4px 0; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--accent);
    color: var(--accent); background: var(--accent-bg); cursor: pointer; font-family: var(--font-mono); font-size: 11px; }
  .sev { font-weight: 700; font-family: var(--font-mono); font-size: 10px; padding: 1px 6px; border-radius: 3px; }
  .sev.ERROR { background: rgba(239,68,68,0.2); color: var(--err); }
  .sev.WARNING { background: rgba(245,158,11,0.2); color: var(--warn); }
  .sev.INFO { background: rgba(56,189,248,0.2); color: var(--accent); }
  .erc-item { padding: 6px 8px; border: 1px solid var(--border); border-radius: 5px; margin-bottom: 6px; cursor: pointer;
    background: var(--panel-alt); }
  .erc-item:hover { border-color: var(--accent); }
  .erc-item.active { border-color: var(--accent); background: var(--accent-bg); }
  .erc-msg { margin-top: 4px; font-size: 11px; word-break: break-word; }
  .muted { color: var(--muted); }
  .empty { color: var(--muted); font-size: 12px; padding: 8px 2px; }
</style>
</head>
<body>
<noscript>This schematic viewer requires JavaScript (fully offline, no network access is used).</noscript>
<div class="app">
  <div class="topbar">
    <div class="brand">
      <span class="brand-tag">SCH</span>
      <span class="brand-title" id="brand-title"></span>
    </div>
    <div class="toolbar-controls">
      <span class="pill" id="pill-stats"></span>
      <span class="pill" id="pill-erc"></span>
      <button class="btn" id="btn-zoom-in" type="button" title="Zoom in (+)">+</button>
      <button class="btn" id="btn-zoom-out" type="button" title="Zoom out (-)">&minus;</button>
      <button class="btn" id="btn-fit" type="button" title="Fit to sheet (F)">Fit</button>
      <button class="btn" id="btn-grid" type="button" title="Toggle 2.54 mm grid (G)">Grid 2.54</button>
    </div>
  </div>
  <div class="pagebar" id="pagebar"></div>
  <div class="workspace">
    <aside class="sidebar">
      <div class="section">
        <div class="section-head"><span>Search</span><span class="muted" id="search-count"></span></div>
        <div class="section-body">
          <input class="search-input" id="search" type="search" autocomplete="off"
            placeholder="Designator, value, LCSC part, net...">
        </div>
      </div>
      <div class="section">
        <div class="section-head"><span>Overlays</span></div>
        <div class="section-body">
          <div class="overlay-grid" id="overlays"></div>
        </div>
      </div>
      <div class="tabs" id="left-tabs"></div>
      <div class="section grow"><div class="section-body" id="left-list"></div></div>
    </aside>
    <main class="canvas-stage" id="stage">
      <div id="jl-error"></div>
      <canvas id="cv"></canvas>
      <div class="hud-bottom">
        <div class="hud-card"><span id="hud-coord">x 0.00  y 0.00 mm</span><span id="hud-mil"></span></div>
        <div class="hud-card"><span id="hud-zoom"></span><span id="hud-page"></span></div>
      </div>
    </main>
    <aside class="sidebar right">
      <div class="tabs" id="right-tabs"></div>
      <div class="section grow"><div class="section-body" id="right-body"></div></div>
    </aside>
  </div>
</div>
<script id="jlceda-viewer-data" type="application/json">__VIEWER_DATA_JSON__</script>
<script>
(function () {
"use strict";

const DATA = JSON.parse(document.getElementById("jlceda-viewer-data").textContent);
const PAGES = DATA.pages;
const NETS = DATA.nets;
const ERC = DATA.erc;
function netById(id) { return typeof id === "number" && id >= 0 && id < NETS.length ? NETS[id] : null; }

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined && text !== null) n.textContent = String(text);
  return n;
}
function clearNode(n) { while (n.firstChild) n.removeChild(n.firstChild); }
function $(id) { return document.getElementById(id); }
function fmt(v, d) { return Number(v).toFixed(d === undefined ? 2 : d); }

window.addEventListener("error", function (ev) {
  const box = $("jl-error");
  box.style.display = "block";
  box.textContent = "Viewer error: " + (ev && ev.message ? ev.message : "unknown");
});

const canvas = $("cv");
const ctx = canvas.getContext("2d");
const stage = $("stage");

const S = {
  page: DATA.initial_page || 0,
  net: null,
  comp: null,
  pin: null,
  issue: null,
  query: "",
  leftTab: "components",
  rightTab: "inspector",
  show: {
    wires: true, buses: true, pinNums: !!DATA.options.include_pin_numbers, pinNames: true,
    labels: !!DATA.options.include_net_labels, erc: !!ERC.enabled, grid: !!DATA.options.include_grid,
    graphics: true
  },
  view: { s: 4, ox: 0, oy: 0 },
  drag: null,
  hover: { x: 0, y: 0 },
  badges: [],
  w: 1, h: 1, dpr: 1
};

const COLORS = {
  wire: "#4ade80", bus: "#60a5fa", body: "#fcd34d", bodyFill: "rgba(252,211,77,0.06)", pin: "#cbd5e1",
  pinNum: "#67e8f9", pinName: "#94a3b8", des: "#f9a8d4", val: "#a7f3d0", label: "#fde68a",
  power: "#f87171", gnd: "#a78bfa", port: "#fb923c", junction: "#4ade80", nc: "#f87171",
  text: "#e5e7eb", shape: "#a1a1aa", sel: "#38bdf8", err: "#ef4444", warn: "#f59e0b", info: "#38bdf8",
  grid: "rgba(148,163,184,0.28)", gridMajor: "rgba(148,163,184,0.5)", sheet: "rgba(148,163,184,0.35)"
};

function curPage() { return PAGES[S.page]; }

// ---------------------------------------------------------------- transforms
function X(x) { return x * S.view.s + S.view.ox; }
function Y(y) { return -y * S.view.s + S.view.oy; }
function WX(px) { return (px - S.view.ox) / S.view.s; }
function WY(py) { return (S.view.oy - py) / S.view.s; }

function fitBox(bb, pad) {
  const w = Math.max(S.w, 50), h = Math.max(S.h, 50);
  const bw = Math.max(bb[2] - bb[0], 1e-3), bh = Math.max(bb[3] - bb[1], 1e-3);
  const p = pad === undefined ? 24 : pad;
  const s = Math.min((w - 2 * p) / bw, (h - 2 * p) / bh);
  S.view.s = Math.max(0.2, Math.min(s, 400));
  S.view.ox = w / 2 - ((bb[0] + bb[2]) / 2) * S.view.s;
  S.view.oy = h / 2 + ((bb[1] + bb[3]) / 2) * S.view.s;
}
function fitSheet() { fitBox(curPage().bbox, 16); }
function centerOn(x, y, scale) {
  if (scale) S.view.s = Math.max(0.2, Math.min(scale, 400));
  S.view.ox = S.w / 2 - x * S.view.s;
  S.view.oy = S.h / 2 + y * S.view.s;
}
function zoomAt(px, py, factor) {
  const wx = WX(px), wy = WY(py);
  const ns = Math.max(0.2, Math.min(S.view.s * factor, 400));
  S.view.s = ns;
  S.view.ox = px - wx * ns;
  S.view.oy = py + wy * ns;
}

// ---------------------------------------------------------------- derived data
function netExtent(netId, pageIdx) {
  const page = PAGES[pageIdx];
  let mnx = Infinity, mny = Infinity, mxx = -Infinity, mxy = -Infinity;
  function add(x, y) { mnx = Math.min(mnx, x); mny = Math.min(mny, y); mxx = Math.max(mxx, x); mxy = Math.max(mxy, y); }
  page.wires.forEach(function (w) { if (w.net_id === netId) w.points.forEach(function (p) { add(p[0], p[1]); }); });
  page.net_flags.forEach(function (f) { if (f.net_id === netId) add(f.x, f.y); });
  page.components.forEach(function (c) { c.pins.forEach(function (p) { if (p.net_id === netId) add(p.x, p.y); }); });
  if (mnx === Infinity) return null;
  return [mnx - 5.08, mny - 5.08, mxx + 5.08, mxy + 5.08];
}

function compMatches(c, q) {
  if (!q) return true;
  const hay = [c.designator, c.value, c.name, c.lcsc_part, c.mpn, c.footprint, c.manufacturer, c.symbol]
    .join("\u0001").toLowerCase();
  return q.split(/\s+/).every(function (tok) { return hay.indexOf(tok) >= 0; });
}
function netMatches(n, q) {
  if (!q) return true;
  const name = n.name.toLowerCase();
  return q.split(/\s+/).every(function (tok) { return name.indexOf(tok) >= 0; });
}
function queryNorm() { return S.query.trim().toLowerCase(); }

function matchedCompSet(pageIdx) {
  const q = queryNorm();
  if (!q) return null;
  const set = new Set();
  PAGES[pageIdx].components.forEach(function (c) { if (compMatches(c, q)) set.add(c.uuid); });
  return set;
}

// ---------------------------------------------------------------- drawing helpers
function rotv(dx, dy, deg) {
  const a = deg * Math.PI / 180, c = Math.cos(a), s = Math.sin(a);
  return [dx * c - dy * s, dx * s + dy * c];
}
function lw(mm, min) { return Math.max(min === undefined ? 1 : min, mm * S.view.s); }
function polyPath(points, closed) {
  ctx.beginPath();
  for (let i = 0; i < points.length; i++) {
    const px = X(points[i][0]), py = Y(points[i][1]);
    if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
  }
  if (closed) ctx.closePath();
}
function drawText(text, wx, wy, sizeMm, color, align, base, minPx) {
  const px = sizeMm * S.view.s;
  if (px < (minPx === undefined ? 4 : minPx)) return;
  ctx.font = Math.round(px) + "px " + "ui-monospace, Consolas, monospace";
  ctx.fillStyle = color;
  ctx.textAlign = align || "center";
  ctx.textBaseline = base || "middle";
  ctx.fillText(text, X(wx), Y(wy));
}
function inView(bb) {
  const x0 = X(bb[0]), x1 = X(bb[2]), y0 = Y(bb[3]), y1 = Y(bb[1]);
  return !(x1 < -40 || x0 > S.w + 40 || y1 < -40 || y0 > S.h + 40);
}

function drawGrid() {
  const g = DATA.grid_mm, step = g * S.view.s;
  if (!S.show.grid || step < 6) return;
  const ix0 = Math.floor(WX(0) / g), ix1 = Math.ceil(WX(S.w) / g);
  const iy0 = Math.floor(WY(S.h) / g), iy1 = Math.ceil(WY(0) / g);
  for (let ix = ix0; ix <= ix1; ix++) {
    for (let iy = iy0; iy <= iy1; iy++) {
      const major = (ix % 10 === 0) && (iy % 10 === 0);
      ctx.fillStyle = major ? COLORS.gridMajor : COLORS.grid;
      const r = major ? 2 : 1.2;
      ctx.fillRect(X(ix * g) - r / 2, Y(iy * g) - r / 2, r, r);
    }
  }
}

function drawRotatedText(text, wx, wy, sizeMm, color, rotDeg) {
  const px = sizeMm * S.view.s;
  if (px < 4) return;
  let a = ((rotDeg % 360) + 360) % 360;
  if (a > 90 && a <= 270) a -= 180; // keep text readable (never upside-down)
  ctx.save();
  ctx.translate(X(wx), Y(wy));
  ctx.rotate(-a * Math.PI / 180);
  ctx.font = Math.round(px) + "px ui-monospace, Consolas, monospace";
  ctx.fillStyle = color;
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText(text, 0, 0);
  ctx.restore();
}

function drawSymbolGraphics(c, alpha) {
  ctx.lineJoin = "round";
  ctx.lineCap = "round";
  c.graphics.forEach(function (g) {
    ctx.strokeStyle = COLORS.body;
    ctx.fillStyle = COLORS.bodyFill;
    ctx.lineWidth = lw(0.25, 1.2);
    if (g.type === "circle") {
      ctx.beginPath();
      ctx.arc(X(g.points[0][0]), Y(g.points[0][1]), Math.max(g.r * S.view.s, 0.5), 0, Math.PI * 2);
      if (g.filled) { ctx.fillStyle = COLORS.body; ctx.fill(); } else ctx.fill();
      ctx.stroke();
    } else if (g.type === "text") {
      drawRotatedText(g.text, g.points[0][0], g.points[0][1], g.size, COLORS.text, g.rotation || 0);
    } else {
      const closed = g.type === "rect" || g.type === "polygon";
      polyPath(g.points, closed);
      if (closed) { if (g.filled) ctx.fillStyle = COLORS.body; ctx.fill(); }
      ctx.stroke();
    }
  });
}

function drawComponent(c, dim) {
  if (!inView(c.bbox)) return;
  ctx.globalAlpha = dim ? 0.25 : 1;
  const selected = S.comp === c.uuid;
  if (S.show.graphics) drawSymbolGraphics(c);
  if (selected) {
    ctx.strokeStyle = COLORS.sel;
    ctx.lineWidth = 1.5;
    ctx.setLineDash([5, 3]);
    const b = c.bbox;
    ctx.strokeRect(X(b[0]) - 4, Y(b[3]) - 4, (b[2] - b[0]) * S.view.s + 8, (b[3] - b[1]) * S.view.s + 8);
    ctx.setLineDash([]);
  }
  c.pins.forEach(function (p) {
    const hl = S.net !== null && p.net_id === S.net;
    ctx.strokeStyle = hl ? COLORS.sel : COLORS.pin;
    ctx.lineWidth = lw(0.2, hl ? 2 : 1.2);
    ctx.beginPath();
    ctx.moveTo(X(p.x), Y(p.y));
    ctx.lineTo(X(p.x2), Y(p.y2));
    ctx.stroke();
    ctx.fillStyle = hl ? COLORS.sel : (p.net ? COLORS.wire : COLORS.warn);
    ctx.beginPath();
    ctx.arc(X(p.x), Y(p.y), hl ? 3.2 : 2, 0, Math.PI * 2);
    ctx.fill();
    if (S.pin && S.pin.comp === c.uuid && S.pin.num === p.number) {
      ctx.strokeStyle = COLORS.sel;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.arc(X(p.x), Y(p.y), 7, 0, Math.PI * 2);
      ctx.stroke();
    }
    const ux = p.x2 - p.x, uy = p.y2 - p.y, len = Math.hypot(ux, uy) || 1;
    if (S.show.pinNums) {
      const nx = -uy / len, ny = ux / len;
      const sgn = (ny < 0 || (Math.abs(ny) < 1e-6 && nx < 0)) ? -1 : 1;
      drawText(p.number, (p.x + p.x2) / 2 + sgn * nx * 0.7, (p.y + p.y2) / 2 + sgn * ny * 0.7, 1.0,
        COLORS.pinNum, "center", "middle", 5);
    }
    if (S.show.pinNames && len > 0) {
      const ax = p.x2 + ux / len * 0.4, ay = p.y2 + uy / len * 0.4;
      const al = ux > 0.3 * len ? "left" : (ux < -0.3 * len ? "right" : "center");
      drawText(p.name, ax, ay, 1.0, COLORS.pinName, al, "middle", 5);
    }
  });
  if (!c.is_virtual) {
    const b = c.bbox, cx = (b[0] + b[2]) / 2;
    drawText(c.designator, cx, b[3] + 1.4, 1.5, COLORS.des, "center", "middle", 5);
    if (c.value) drawText(c.value, cx, b[1] - 1.4, 1.3, COLORS.val, "center", "middle", 5);
  }
  ctx.globalAlpha = 1;
}

function drawPolyline(points, color, widthMm, minPx) {
  ctx.strokeStyle = color;
  ctx.lineWidth = lw(widthMm, minPx);
  ctx.lineJoin = "round";
  ctx.lineCap = "round";
  polyPath(points, false);
  ctx.stroke();
}

function badgeForNet(netId, x, y) {
  const n = netById(netId);
  if (!n || !n.cross_page) return;
  const others = n.pages.filter(function (i) { return i !== S.page; });
  if (!others.length) return;
  const label = "P" + others.map(function (i) { return PAGES[i].sheet_number; }).join(",");
  ctx.font = "10px ui-monospace, Consolas, monospace";
  const w = ctx.measureText(label).width + 10, h = 14;
  const bx = X(x) + 6, by = Y(y) - 20;
  ctx.fillStyle = "rgba(56,189,248,0.2)";
  ctx.strokeStyle = COLORS.sel;
  ctx.lineWidth = 1;
  ctx.fillRect(bx, by, w, h);
  ctx.strokeRect(bx, by, w, h);
  ctx.fillStyle = COLORS.sel;
  ctx.textAlign = "left";
  ctx.textBaseline = "middle";
  ctx.fillText(label, bx + 5, by + h / 2);
  S.badges.push({ x: bx, y: by, w: w, h: h, net: netId, targets: others });
}

function drawFlag(f) {
  const hl = S.net !== null && f.net_id === S.net;
  const col = f.type === "GND" ? COLORS.gnd : (f.type === "POWER" ? COLORS.power : (f.type === "NET_PORT" ? COLORS.port : COLORS.label));
  const color = hl ? COLORS.sel : col;
  const u = S.view.s;
  ctx.strokeStyle = color;
  ctx.fillStyle = color;
  ctx.lineWidth = lw(0.2, 1.2);
  const px = X(f.x), py = Y(f.y);
  ctx.save();
  ctx.translate(px, py);
  ctx.rotate(-f.rotation * Math.PI / 180);
  if (f.type === "GND") {
    ctx.beginPath();
    ctx.moveTo(0, 0); ctx.lineTo(0, 1.0 * u);
    ctx.moveTo(-0.9 * u, 1.0 * u); ctx.lineTo(0.9 * u, 1.0 * u);
    ctx.moveTo(-0.55 * u, 1.45 * u); ctx.lineTo(0.55 * u, 1.45 * u);
    ctx.moveTo(-0.2 * u, 1.9 * u); ctx.lineTo(0.2 * u, 1.9 * u);
    ctx.stroke();
  } else if (f.type === "POWER") {
    ctx.beginPath();
    ctx.moveTo(0, 0); ctx.lineTo(0, -1.27 * u);
    ctx.moveTo(-0.9 * u, -1.27 * u); ctx.lineTo(0.9 * u, -1.27 * u);
    ctx.stroke();
  } else {
    ctx.beginPath();
    ctx.arc(0, 0, Math.max(0.3 * u, 2), 0, Math.PI * 2);
    ctx.fill();
  }
  ctx.restore();
  if (!S.show.labels) return;
  let dir;
  if (f.type === "GND") dir = rotv(0, -2.9, f.rotation);
  else if (f.type === "POWER") dir = rotv(0, 2.7, f.rotation);
  else dir = rotv(1, 0, f.rotation);
  const lx = f.x + dir[0] * (f.type === "GND" || f.type === "POWER" ? 1 : 0.6);
  const ly = f.y + dir[1] * (f.type === "GND" || f.type === "POWER" ? 1 : 0.6);
  let align = "center";
  if (f.type !== "GND" && f.type !== "POWER") align = dir[0] > 0.3 ? "left" : (dir[0] < -0.3 ? "right" : "center");
  const text = (f.type === "NET_PORT" ? (f.direction === "INPUT" ? "> " : (f.direction === "OUTPUT" ? "< " : "<> ")) : "") + (f.label || f.net);
  drawText(text, lx, ly, 1.5, color, align, "middle", 5);
  badgeForNet(f.net_id, f.x, f.y);
}

function drawErcMarkers() {
  const page = curPage();
  page.erc.forEach(function (m) {
    const sel = S.issue === m.issue;
    const col = m.severity === "ERROR" ? COLORS.err : (m.severity === "WARNING" ? COLORS.warn : COLORS.info);
    const r = Math.max(1.8 * S.view.s, 9) * (sel ? 1.5 : 1);
    ctx.strokeStyle = col;
    ctx.lineWidth = sel ? 3 : 2;
    ctx.beginPath();
    ctx.arc(X(m.x), Y(m.y), r, 0, Math.PI * 2);
    ctx.stroke();
    ctx.fillStyle = col;
    ctx.globalAlpha = sel ? 0.28 : 0.14;
    ctx.fill();
    ctx.globalAlpha = 1;
    if (S.view.s > 3 || sel) {
      ctx.font = "10px ui-monospace, Consolas, monospace";
      ctx.fillStyle = col;
      ctx.textAlign = "left";
      ctx.textBaseline = "bottom";
      ctx.fillText(m.rule_id, X(m.x) + r + 2, Y(m.y) - r * 0.4);
    }
  });
}

function draw() {
  S.badges = [];
  ctx.setTransform(S.dpr, 0, 0, S.dpr, 0, 0);
  ctx.clearRect(0, 0, S.w, S.h);
  if (!PAGES.length) return;
  const page = curPage();
  const bb = page.bbox;
  ctx.strokeStyle = COLORS.sheet;
  ctx.lineWidth = 1;
  ctx.setLineDash([6, 4]);
  ctx.strokeRect(X(bb[0]), Y(bb[3]), (bb[2] - bb[0]) * S.view.s, (bb[3] - bb[1]) * S.view.s);
  ctx.setLineDash([]);
  drawGrid();

  page.shapes.forEach(function (sh) {
    ctx.strokeStyle = COLORS.shape;
    ctx.fillStyle = "rgba(161,161,170,0.12)";
    ctx.lineWidth = lw(sh.width, 1);
    if (sh.type === "circle") {
      ctx.beginPath();
      ctx.arc(X(sh.points[0][0]), Y(sh.points[0][1]), Math.max(sh.r * S.view.s, 0.5), 0, Math.PI * 2);
      if (sh.filled) ctx.fill();
      ctx.stroke();
    } else {
      const closed = sh.type === "rect" || sh.type === "polygon";
      polyPath(sh.points, closed);
      if (closed && sh.filled) ctx.fill();
      ctx.stroke();
    }
  });
  page.texts.forEach(function (t) {
    ctx.save();
    ctx.translate(X(t.x), Y(t.y));
    ctx.rotate(-t.rotation * Math.PI / 180);
    const px = t.size * S.view.s;
    if (px >= 4) {
      ctx.font = Math.round(px) + "px ui-monospace, Consolas, monospace";
      ctx.fillStyle = COLORS.text;
      ctx.textAlign = "left";
      ctx.textBaseline = "alphabetic";
      ctx.fillText(t.text, 0, 0);
    }
    ctx.restore();
  });

  const matched = matchedCompSet(S.page);
  const netSel = S.net !== null;
  if (S.show.buses) {
    page.buses.forEach(function (b) {
      drawPolyline(b.points, COLORS.bus, 0.6, 3);
      const mid = b.points[Math.floor(b.points.length / 2)];
      drawText(b.name, mid[0], mid[1] + 1.2, 1.4, COLORS.bus, "center", "middle", 5);
    });
    page.bus_entries.forEach(function (e) {
      ctx.strokeStyle = COLORS.bus;
      ctx.lineWidth = lw(0.25, 1.5);
      ctx.beginPath();
      ctx.moveTo(X(e.x) - 5, Y(e.y) + 5);
      ctx.lineTo(X(e.x) + 5, Y(e.y) - 5);
      ctx.stroke();
    });
  }
  page.components.forEach(function (c) {
    drawComponent(c, matched !== null && !matched.has(c.uuid));
  });
  if (S.show.wires) {
    page.wires.forEach(function (w) {
      const hl = netSel && w.net_id === S.net;
      ctx.globalAlpha = netSel && !hl ? 0.5 : 1;
      drawPolyline(w.points, hl ? COLORS.sel : COLORS.wire, hl ? 0.45 : 0.25, hl ? 2.5 : 1.3);
    });
    ctx.globalAlpha = 1;
  }
  page.junctions.forEach(function (j) {
    ctx.fillStyle = COLORS.junction;
    ctx.beginPath();
    ctx.arc(X(j.x), Y(j.y), Math.max(0.45 * S.view.s, 2.5), 0, Math.PI * 2);
    ctx.fill();
  });
  page.no_connects.forEach(function (n) {
    const r = Math.max(0.6 * S.view.s, 4);
    ctx.strokeStyle = COLORS.nc;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(X(n.x) - r, Y(n.y) - r); ctx.lineTo(X(n.x) + r, Y(n.y) + r);
    ctx.moveTo(X(n.x) - r, Y(n.y) + r); ctx.lineTo(X(n.x) + r, Y(n.y) - r);
    ctx.stroke();
  });
  page.net_flags.forEach(drawFlag);
  if (S.show.erc && ERC.enabled) drawErcMarkers();
  updateHud();
}

// ---------------------------------------------------------------- hit testing
function distSeg(px, py, a, b) {
  const dx = b[0] - a[0], dy = b[1] - a[1];
  const l2 = dx * dx + dy * dy;
  let t = l2 === 0 ? 0 : ((px - a[0]) * dx + (py - a[1]) * dy) / l2;
  t = Math.max(0, Math.min(1, t));
  return Math.hypot(px - (a[0] + t * dx), py - (a[1] + t * dy));
}
function hitTest(sx, sy) {
  const page = curPage();
  const wx = WX(sx), wy = WY(sy);
  const tol = Math.max(0.8, 6 / S.view.s);
  if (S.show.erc && ERC.enabled) {
    for (let i = 0; i < page.erc.length; i++) {
      const m = page.erc[i];
      if (Math.hypot(X(m.x) - sx, Y(m.y) - sy) <= Math.max(1.8 * S.view.s, 9) + 3) return { kind: "erc", issue: m.issue };
    }
  }
  for (let i = 0; i < S.badges.length; i++) {
    const b = S.badges[i];
    if (sx >= b.x && sx <= b.x + b.w && sy >= b.y && sy <= b.y + b.h) return { kind: "badge", badge: b };
  }
  for (let i = 0; i < page.components.length; i++) {
    const c = page.components[i];
    for (let j = 0; j < c.pins.length; j++) {
      const p = c.pins[j];
      if (Math.hypot(p.x - wx, p.y - wy) <= tol) return { kind: "pin", comp: c, pin: p };
    }
  }
  for (let i = 0; i < page.net_flags.length; i++) {
    const f = page.net_flags[i];
    if (Math.hypot(f.x - wx, f.y - wy) <= tol * 1.6) return { kind: "net", net: f.net_id };
  }
  if (S.show.wires) {
    for (let i = 0; i < page.wires.length; i++) {
      const w = page.wires[i];
      for (let j = 1; j < w.points.length; j++) {
        if (distSeg(wx, wy, w.points[j - 1], w.points[j]) <= tol * 0.75) {
          return w.net_id >= 0 ? { kind: "net", net: w.net_id } : { kind: "none" };
        }
      }
    }
  }
  let best = null, bestArea = Infinity;
  page.components.forEach(function (c) {
    const b = c.bbox;
    if (wx >= b[0] - 0.5 && wx <= b[2] + 0.5 && wy >= b[1] - 0.5 && wy <= b[3] + 0.5) {
      const a = (b[2] - b[0]) * (b[3] - b[1]);
      if (a < bestArea) { bestArea = a; best = c; }
    }
  });
  if (best) return { kind: "comp", comp: best };
  return { kind: "none" };
}

// ---------------------------------------------------------------- selection + navigation
function gotoPage(idx) {
  if (idx < 0 || idx >= PAGES.length) return;
  S.page = idx;
  renderPageBar();
  renderLeft();
}
function selectNet(name, opts) {
  S.net = name;
  if (!opts || !opts.keepComp) { S.comp = null; S.pin = null; }
  S.rightTab = "inspector";
  renderRight();
  renderLeft();
  requestDraw();
}
function selectComponent(uuid, pageIdx, pinNum, zoom) {
  if (pageIdx !== undefined && pageIdx !== S.page) gotoPage(pageIdx);
  S.comp = uuid;
  S.pin = pinNum ? { comp: uuid, num: pinNum } : null;
  const c = findComp(uuid);
  S.net = null;
  if (c && pinNum) {
    const p = c.pins.filter(function (q) { return q.number === pinNum; })[0];
    if (p && p.net_id >= 0) S.net = p.net_id;
  }
  S.rightTab = "inspector";
  if (c && zoom) {
    const b = c.bbox;
    centerOn((b[0] + b[2]) / 2, (b[1] + b[3]) / 2, Math.min(Math.max(S.view.s, 6), 12));
  }
  renderRight();
  renderLeft();
  requestDraw();
}
function findComp(uuid) {
  const comps = curPage().components;
  for (let i = 0; i < comps.length; i++) if (comps[i].uuid === uuid) return comps[i];
  return null;
}
function jumpToNet(net, pageIdx) {
  if (pageIdx !== S.page) gotoPage(pageIdx);
  S.net = net;
  S.comp = null;
  S.pin = null;
  const ext = netExtent(net, pageIdx);
  if (ext) fitBox(ext, 60);
  S.rightTab = "inspector";
  renderRight();
  renderLeft();
  requestDraw();
}
function selectIssue(id) {
  const issue = ERC.issues[id];
  if (!issue) return;
  S.issue = id;
  S.net = null; S.comp = null; S.pin = null;
  if (issue.page !== S.page) gotoPage(issue.page);
  centerOn(issue.x, issue.y, Math.max(S.view.s, 8));
  S.rightTab = "erc";
  renderRight();
  requestDraw();
}
function clearSelection() {
  S.net = null; S.comp = null; S.pin = null; S.issue = null;
  renderRight();
  renderLeft();
  requestDraw();
}

// ---------------------------------------------------------------- UI: page bar, overlays, lists
function renderPageBar() {
  const bar = $("pagebar");
  clearNode(bar);
  PAGES.forEach(function (p, i) {
    const b = el("button", "page-tab" + (i === S.page ? " active" : ""), p.sheet_number + " " + p.name);
    b.type = "button";
    const errs = ERC.issues.filter(function (iss) { return iss.page === i && iss.severity === "ERROR"; }).length;
    const warns = ERC.issues.filter(function (iss) { return iss.page === i && iss.severity === "WARNING"; }).length;
    if (ERC.enabled && (errs || warns)) {
      const dot = el("span", "dot");
      dot.style.background = errs ? "#ef4444" : "#f59e0b";
      b.appendChild(dot);
    }
    b.addEventListener("click", function () { gotoPage(i); fitSheet(); requestDraw(); updateHud(); });
    bar.appendChild(b);
  });
}

function renderOverlays() {
  const host = $("overlays");
  clearNode(host);
  [
    ["wires", "Wires"], ["buses", "Buses"], ["pinNums", "Pin numbers"], ["pinNames", "Pin names"],
    ["labels", "Net labels"], ["erc", "ERC markers"], ["graphics", "Symbols"], ["grid", "Grid 2.54"]
  ].forEach(function (pair) {
    const lab = el("label");
    const cb = el("input");
    cb.type = "checkbox";
    cb.checked = !!S.show[pair[0]];
    if (pair[0] === "erc" && !ERC.enabled) cb.disabled = true;
    cb.addEventListener("change", function () { S.show[pair[0]] = cb.checked; syncGridBtn(); requestDraw(); });
    lab.appendChild(cb);
    lab.appendChild(el("span", null, pair[1]));
    host.appendChild(lab);
  });
}
function syncGridBtn() { $("btn-grid").classList.toggle("active", S.show.grid); }

function renderTabs(hostId, tabs, current, onPick) {
  const host = $(hostId);
  clearNode(host);
  tabs.forEach(function (t) {
    const b = el("button", "tab" + (t[0] === current ? " active" : ""), t[1]);
    b.type = "button";
    b.addEventListener("click", function () { onPick(t[0]); });
    host.appendChild(b);
  });
}

const LIST_CAP = 400;
function renderLeft() {
  renderTabs("left-tabs", [["components", "Components"], ["nets", "Nets"]], S.leftTab, function (t) {
    S.leftTab = t; renderLeft();
  });
  const host = $("left-list");
  clearNode(host);
  const q = queryNorm();
  let shown = 0, total = 0;
  if (S.leftTab === "components") {
    const rows = [];
    PAGES.forEach(function (p, pi) {
      p.components.forEach(function (c) {
        if (c.is_virtual) return;
        if (compMatches(c, q)) rows.push([c, pi]);
      });
    });
    total = rows.length;
    rows.sort(function (a, b) {
      return a[0].designator.localeCompare(b[0].designator, undefined, { numeric: true });
    });
    rows.slice(0, LIST_CAP).forEach(function (r) {
      const c = r[0], pi = r[1];
      const item = el("div", "list-item" + (S.comp === c.uuid ? " active" : ""));
      item.appendChild(el("span", null, c.designator));
      item.appendChild(el("span", "meta", (c.value || c.name) + (PAGES.length > 1 ? "  [" + PAGES[pi].sheet_number + "]" : "")));
      item.addEventListener("click", function () { selectComponent(c.uuid, pi, null, true); });
      host.appendChild(item);
      shown++;
    });
  } else {
    const rows = NETS.filter(function (n) { return netMatches(n, q); });
    total = rows.length;
    rows.slice(0, LIST_CAP).forEach(function (n) {
      const item = el("div", "list-item" + (S.net === n.id ? " active" : ""));
      item.appendChild(el("span", null, n.name));
      item.appendChild(el("span", "meta", n.pin_count + " pins" + (n.cross_page ? " | " + n.pages.length + " pages" : "")));
      item.addEventListener("click", function () {
        const pg = n.pages.indexOf(S.page) >= 0 ? S.page : (n.pages[0] === undefined ? S.page : n.pages[0]);
        jumpToNet(n.id, pg);
      });
      host.appendChild(item);
      shown++;
    });
  }
  if (!shown) host.appendChild(el("div", "empty", "No matches"));
  if (total > shown) host.appendChild(el("div", "empty", "... " + (total - shown) + " more (refine the search)"));
  $("search-count").textContent = q ? String(total) + " match" + (total === 1 ? "" : "es") : "";
}

function kvRow(host, k, v) {
  host.appendChild(el("div", "k", k));
  host.appendChild(el("div", "v", v === undefined || v === null || v === "" ? "-" : v));
}

function renderComponentCard(host, c) {
  host.appendChild(el("div", "card-title", c.designator));
  const kv = el("div", "kv");
  kvRow(kv, "Value", c.value);
  kvRow(kv, "Part / Device", c.name);
  kvRow(kv, "Symbol", c.symbol);
  kvRow(kv, "Footprint", c.footprint);
  kvRow(kv, "LCSC Part", c.lcsc_part);
  kvRow(kv, "MPN", c.mpn);
  kvRow(kv, "Manufacturer", c.manufacturer);
  kvRow(kv, "Page", curPage().sheet_number + " " + curPage().name);
  kvRow(kv, "Position", fmt(c.x) + ", " + fmt(c.y) + " mm");
  kvRow(kv, "Rotation", fmt(c.rotation, 0) + " deg" + (c.mirrored ? " (mirrored)" : ""));
  if (c.is_virtual) kvRow(kv, "Virtual", "yes");
  if (c.bom_exclude) kvRow(kv, "BOM", "excluded");
  host.appendChild(kv);
  host.appendChild(el("div", "section-head", "Pins (" + c.pins.length + ")"));
  const tbl = el("table", "grid");
  const hr = el("tr");
  ["Pin", "Name", "Type", "Net"].forEach(function (h) { hr.appendChild(el("th", null, h)); });
  tbl.appendChild(hr);
  c.pins.forEach(function (p) {
    const tr = el("tr", S.pin && S.pin.comp === c.uuid && S.pin.num === p.number ? "hl" : "");
    tr.appendChild(el("td", null, p.number));
    tr.appendChild(el("td", null, p.name));
    tr.appendChild(el("td", null, p.type));
    const td = el("td");
    if (p.net_id >= 0) {
      const a = el("button", "link", p.net);
      a.type = "button";
      a.addEventListener("click", function () { selectNet(p.net_id, { keepComp: true }); });
      td.appendChild(a);
    } else {
      td.appendChild(el("span", "muted", p.nc ? "NC" : "unconnected"));
    }
    tr.appendChild(td);
    tbl.appendChild(tr);
  });
  host.appendChild(tbl);
  const keys = Object.keys(c.attributes || {});
  if (keys.length) {
    host.appendChild(el("div", "section-head", "Attributes (" + keys.length + ")"));
    const kv2 = el("div", "kv");
    keys.forEach(function (k) { kvRow(kv2, k, String(c.attributes[k])); });
    host.appendChild(kv2);
  }
}

function renderNetCard(host, netId) {
  const n = netById(netId);
  const name = n ? n.name : "";
  host.appendChild(el("div", "card-title", name));
  const kv = el("div", "kv");
  kvRow(kv, "Type", n ? (n.is_power ? "power / ground" : "signal") : "-");
  kvRow(kv, "Pins", n ? n.pin_count : 0);
  kvRow(kv, "Pages", n ? n.page_names.join(", ") : "-");
  host.appendChild(kv);
  if (n && n.cross_page) {
    host.appendChild(el("div", "section-head", "Spans " + n.pages.length + " pages - jump"));
    const wrap = el("div");
    wrap.style.padding = "6px 0";
    n.pages.forEach(function (pi) {
      const b = el("button", "badge", PAGES[pi].sheet_number + " " + PAGES[pi].name + (pi === S.page ? " (here)" : ""));
      b.type = "button";
      b.addEventListener("click", function () { jumpToNet(netId, pi); });
      wrap.appendChild(b);
    });
    host.appendChild(wrap);
  }
  if (n && n.pins.length) {
    host.appendChild(el("div", "section-head", "Connected pins"));
    const tbl = el("table", "grid");
    const hr = el("tr");
    ["Pin", "Name", "Page"].forEach(function (h) { hr.appendChild(el("th", null, h)); });
    tbl.appendChild(hr);
    n.pins.forEach(function (p) {
      const tr = el("tr");
      const td = el("td");
      const a = el("button", "link", p.designator + "." + p.pin);
      a.type = "button";
      a.addEventListener("click", function () { selectComponent(p.component, p.page, p.pin, true); });
      td.appendChild(a);
      tr.appendChild(td);
      tr.appendChild(el("td", null, p.pin_name));
      tr.appendChild(el("td", null, p.page_name));
      tbl.appendChild(tr);
    });
    host.appendChild(tbl);
  }
}

function renderErcList(host) {
  if (!ERC.enabled) {
    host.appendChild(el("div", "empty", "ERC was not included in this viewer."));
    return;
  }
  const head = el("div", "kv");
  kvRow(head, "Result", ERC.passed ? "PASSED" : "FAILED");
  kvRow(head, "Errors", ERC.errors);
  kvRow(head, "Warnings", ERC.warnings);
  host.appendChild(head);
  if (!ERC.issues.length) {
    host.appendChild(el("div", "empty", "No ERC violations."));
    return;
  }
  ERC.issues.forEach(function (iss) {
    const item = el("div", "erc-item" + (S.issue === iss.id ? " active" : ""));
    const top = el("div");
    top.appendChild(el("span", "sev " + iss.severity, iss.severity));
    top.appendChild(document.createTextNode(" " + iss.rule_id + "  "));
    top.appendChild(el("span", "muted", PAGES[iss.page].sheet_number + " " + PAGES[iss.page].name +
      "  @ " + fmt(iss.x) + ", " + fmt(iss.y)));
    item.appendChild(top);
    item.appendChild(el("div", "erc-msg", iss.message));
    item.addEventListener("click", function () { selectIssue(iss.id); });
    host.appendChild(item);
  });
}

function renderRight() {
  renderTabs("right-tabs", [["inspector", "Inspector"], ["erc", "ERC (" + (ERC.enabled ? ERC.issues.length : "off") + ")"]],
    S.rightTab, function (t) { S.rightTab = t; renderRight(); });
  const host = $("right-body");
  clearNode(host);
  if (S.rightTab === "erc") { renderErcList(host); return; }
  const c = S.comp ? findComp(S.comp) : null;
  if (c) {
    renderComponentCard(host, c);
    return;
  }
  if (S.net !== null) { renderNetCard(host, S.net); return; }
  host.appendChild(el("div", "empty", "Click a component, pin, wire or net label to inspect it. Use the search box to filter designators, values, LCSC parts and nets."));
  const kv = el("div", "kv");
  const s = DATA.summary;
  kvRow(kv, "Project", DATA.project_name);
  kvRow(kv, "Pages", s.page_count);
  kvRow(kv, "Components", s.component_count);
  kvRow(kv, "Pins", s.pin_count);
  kvRow(kv, "Wires", s.wire_count);
  kvRow(kv, "Buses", s.bus_count);
  kvRow(kv, "Net flags", s.net_flag_count);
  kvRow(kv, "Junctions", s.junction_count);
  kvRow(kv, "No-connects", s.no_connect_count);
  kvRow(kv, "Nets", s.net_count);
  host.appendChild(kv);
}

function updateHud() {
  const x = S.hover.x, y = S.hover.y, g = DATA.grid_mm;
  $("hud-coord").textContent = "x " + fmt(x) + "  y " + fmt(y) + " mm";
  $("hud-mil").textContent = "grid " + fmt(Math.round(x / g) * g) + ", " + fmt(Math.round(y / g) * g);
  $("hud-zoom").textContent = "zoom " + fmt(S.view.s / 4 * 100, 0) + "%";
  const p = PAGES.length ? curPage() : null;
  $("hud-page").textContent = p ? "page " + p.sheet_number + "/" + PAGES.length + "  " + p.name : "no pages";
}

// ---------------------------------------------------------------- events
let rafPending = false;
function requestDraw() {
  if (rafPending) return;
  rafPending = true;
  window.requestAnimationFrame(function () { rafPending = false; draw(); });
}
function resize() {
  const r = stage.getBoundingClientRect();
  S.dpr = window.devicePixelRatio || 1;
  S.w = Math.max(1, Math.floor(r.width));
  S.h = Math.max(1, Math.floor(r.height));
  canvas.width = Math.floor(S.w * S.dpr);
  canvas.height = Math.floor(S.h * S.dpr);
  requestDraw();
}

canvas.addEventListener("wheel", function (ev) {
  ev.preventDefault();
  const r = canvas.getBoundingClientRect();
  zoomAt(ev.clientX - r.left, ev.clientY - r.top, ev.deltaY < 0 ? 1.15 : 1 / 1.15);
  requestDraw();
}, { passive: false });
canvas.addEventListener("pointerdown", function (ev) {
  const r = canvas.getBoundingClientRect();
  S.drag = { x: ev.clientX, y: ev.clientY, ox: S.view.ox, oy: S.view.oy, moved: false, sx: ev.clientX - r.left, sy: ev.clientY - r.top };
  canvas.setPointerCapture(ev.pointerId);
});
canvas.addEventListener("pointermove", function (ev) {
  const r = canvas.getBoundingClientRect();
  const sx = ev.clientX - r.left, sy = ev.clientY - r.top;
  S.hover.x = WX(sx); S.hover.y = WY(sy);
  if (S.drag) {
    const dx = ev.clientX - S.drag.x, dy = ev.clientY - S.drag.y;
    if (Math.abs(dx) + Math.abs(dy) > 3) { S.drag.moved = true; canvas.classList.add("panning"); }
    if (S.drag.moved) { S.view.ox = S.drag.ox + dx; S.view.oy = S.drag.oy + dy; requestDraw(); }
  }
  updateHud();
});
function endDrag(ev) {
  if (!S.drag) return;
  const d = S.drag;
  S.drag = null;
  canvas.classList.remove("panning");
  if (d.moved || ev.type === "pointercancel") return;
  const hit = hitTest(d.sx, d.sy);
  if (hit.kind === "erc") selectIssue(hit.issue);
  else if (hit.kind === "badge") {
    const b = hit.badge;
    jumpToNet(b.net, b.targets[0]);
  } else if (hit.kind === "pin") selectComponent(hit.comp.uuid, undefined, hit.pin.number, false);
  else if (hit.kind === "net") selectNet(hit.net);
  else if (hit.kind === "comp") selectComponent(hit.comp.uuid, undefined, null, false);
  else clearSelection();
}
canvas.addEventListener("pointerup", endDrag);
canvas.addEventListener("pointercancel", endDrag);

$("btn-zoom-in").addEventListener("click", function () { zoomAt(S.w / 2, S.h / 2, 1.3); requestDraw(); });
$("btn-zoom-out").addEventListener("click", function () { zoomAt(S.w / 2, S.h / 2, 1 / 1.3); requestDraw(); });
$("btn-fit").addEventListener("click", function () { fitSheet(); requestDraw(); });
$("btn-grid").addEventListener("click", function () { S.show.grid = !S.show.grid; syncGridBtn(); renderOverlays(); requestDraw(); });

const searchBox = $("search");
searchBox.addEventListener("input", function () {
  S.query = searchBox.value;
  renderLeft();
  requestDraw();
});
searchBox.addEventListener("keydown", function (ev) {
  if (ev.key !== "Enter") return;
  const q = queryNorm();
  if (!q) return;
  for (let pi = 0; pi < PAGES.length; pi++) {
    const idx = (S.page + pi) % PAGES.length;
    const hit = PAGES[idx].components.filter(function (c) { return !c.is_virtual && compMatches(c, q); })[0];
    if (hit) { selectComponent(hit.uuid, idx, null, true); return; }
  }
  const net = NETS.filter(function (n) { return netMatches(n, q); })[0];
  if (net) jumpToNet(net.id, net.pages.indexOf(S.page) >= 0 ? S.page : (net.pages[0] === undefined ? S.page : net.pages[0]));
});
window.addEventListener("keydown", function (ev) {
  if (ev.target === searchBox) { if (ev.key === "Escape") { searchBox.blur(); } return; }
  if (ev.key === "f" || ev.key === "F") { fitSheet(); requestDraw(); }
  else if (ev.key === "g" || ev.key === "G") { S.show.grid = !S.show.grid; syncGridBtn(); renderOverlays(); requestDraw(); }
  else if (ev.key === "+" || ev.key === "=") { zoomAt(S.w / 2, S.h / 2, 1.3); requestDraw(); }
  else if (ev.key === "-" || ev.key === "_") { zoomAt(S.w / 2, S.h / 2, 1 / 1.3); requestDraw(); }
  else if (ev.key === "Escape") clearSelection();
});
window.addEventListener("resize", resize);

// ---------------------------------------------------------------- init
(function init() {
  $("brand-title").textContent = DATA.title;
  const s = DATA.summary;
  $("pill-stats").textContent = s.page_count + " pg | " + s.component_count + " comp | " + s.net_count + " nets";
  const pe = $("pill-erc");
  if (ERC.enabled) {
    pe.textContent = "ERC " + (ERC.passed ? "PASS" : "FAIL") + " " + ERC.errors + "E/" + ERC.warnings + "W";
    pe.className = "pill " + (ERC.errors ? "err" : (ERC.warnings ? "warn" : "ok"));
    pe.style.cursor = "pointer";
    pe.addEventListener("click", function () { S.rightTab = "erc"; renderRight(); });
  } else {
    pe.textContent = "ERC off";
  }
  renderPageBar();
  renderOverlays();
  syncGridBtn();
  renderLeft();
  renderRight();
  resize();
  if (PAGES.length) fitSheet();
  draw();
})();
})();
</script>
</body>
</html>
"""


def _render_html(title: str, safe_json: str) -> str:
    """Single-pass template fill so user data can never be re-substituted as a placeholder."""
    head, tail = _HTML_TEMPLATE.split("__VIEWER_DATA_JSON__", 1)
    head = head.replace("__TITLE__", html.escape(title, quote=True))
    return head + safe_json + tail


def _write_text_atomic(out_path: Path, text: str, shown: str) -> None:
    """Write UTF-8 text via a same-directory temp file and atomic replace."""
    tmp_name: str | None = None
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{out_path.name}.", suffix=".tmp", dir=str(out_path.parent)
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        if os.name == "posix":
            # mkstemp creates 0600 files; keep an existing file's mode, else use a normal 0644.
            mode = out_path.stat().st_mode & 0o777 if out_path.exists() else 0o644
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, out_path)
        tmp_name = None
    except OSError as exc:
        raise ExportError(
            f"Failed to write HTML viewer to {shown}: {exc}",
            details={"output_path": shown},
        ) from exc
    finally:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


def _validate_output_path(output_path: str | Path) -> Path:
    if isinstance(output_path, bool) or not isinstance(output_path, (str, Path)):
        raise ValidationError(
            f"output_path must be a str or Path, got {type(output_path).__name__}",
            details={"field": "output_path"},
        )
    text = str(output_path)
    if "\x00" in text:
        raise ValidationError(
            "output_path cannot contain null bytes", details={"field": "output_path"}
        )
    require_non_empty_str(text, "output_path")
    out_path = Path(text)
    if out_path.suffix.lower() not in (".html", ".htm"):
        raise ValidationError(
            f"output_path must end with .html or .htm, got {text!r}",
            details={"output_path": text},
        )
    if out_path.is_symlink():
        raise ConflictError(
            f"Refusing to write to symlink output_path: {text}",
            details={"output_path": text},
        )
    if out_path.is_dir():
        raise ValidationError(
            f"output_path must be a file path, not a directory: {text}",
            details={"output_path": text},
        )
    return out_path


def export_schematic_viewer(
    sch_docs: SCH_Document | Sequence[SCH_Document] | Mapping[str, SCH_Document],
    output_path: str | Path | None = None,
    *,
    lib_registry: LIB_LibrariesList | None = None,
    project_name: str | None = None,
    options: SchematicViewerOptions | None = None,
) -> tuple[str, SchematicViewerSummary]:
    """Render a 100% self-contained offline HTML5 viewer; optionally write it atomically."""
    out_path = _validate_output_path(output_path) if output_path is not None else None
    data = build_schematic_viewer_data(
        sch_docs,
        lib_registry=lib_registry,
        project_name=project_name,
        options=options,
    )
    html_text = _render_html(str(data["title"]), _safe_json_for_script(data))
    try:
        html_bytes = len(html_text.encode("utf-8"))
    except UnicodeEncodeError:
        html_text = _render_html(
            str(data["title"]), _safe_json_for_script(data, ensure_ascii=True)
        )
        html_bytes = len(html_text.encode("utf-8"))

    summary = SchematicViewerSummary.model_validate(data["summary"])
    summary.html_bytes = html_bytes
    if out_path is not None:
        _write_text_atomic(out_path, html_text, str(output_path))
        summary.output_path = str(out_path.resolve())
    return html_text, summary
