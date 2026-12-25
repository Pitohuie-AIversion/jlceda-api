"""Bidirectional EasyEDA Pro V2 (.esch) and V3 (.epru/.esch2) schematic sheet mappers."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Sequence
from typing import Any

from jlceda.core.errors import NotFoundError
from jlceda.core.geometry import (
    Point2D,
    distance_point_to_point,
    distance_point_to_segment,
    rotate_point,
)
from jlceda.dmt.native.models import (
    NativeConversionWarning,
    arc_from_three_points,
    mm_to_sch,
    mm_to_sch_y,
    sanitize_uuid,
    sch_to_mm,
    sch_y_to_mm,
)
from jlceda.lib.models import LIB_Classification, LIB_Device, LIB_Symbol, LIB_SymbolPin, PinElectricalType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.sch.document import SCH_Document
from jlceda.sch.primitives import (
    SCH_PrimitiveArc,
    SCH_PrimitiveBus,
    SCH_PrimitiveCircle,
    SCH_PrimitiveComponent,
    SCH_PrimitiveJunction,
    SCH_PrimitiveLine,
    SCH_PrimitiveNetFlag,
    SCH_PrimitiveNetPort,
    SCH_PrimitivePin,
    SCH_PrimitivePolygon,
    SCH_PrimitiveRectangle,
    SCH_PrimitiveText,
    SCH_PrimitiveWire,
)

_DEFAULT_STROKE_WIDTH_MM = 0.25
_DEFAULT_FONT_SIZE_MM = 1.8
_DEGENERATE_LEN_TOL = 1e-12
_JUNCTION_TOL_MM = 1e-3
_DEFAULT_V2_VERSION = "2.1.20.89e71804"
_DEFAULT_V3_CLIENT = "0000000000000001"
_FRAME_ATTR_KEYS = frozenset(
    {
        "Page Size",
        "Title Block",
        "Title Block Position",
        "@Project Name",
        "@Page No",
        "@Page Count",
        "@Schematic Name",
        "@Page Name",
        "SheetNumber",
        "SheetTotal",
    }
)
_BUS_RANGE_RE = re.compile(r"^([A-Za-z0-9_/\-.]+)\[(\d+)\s*(?::|\.\.)\s*(\d+)\]$")
_SYNTHETIC_ATTR_MIRROR_MAP: dict[str, str] = {
    "Supplier Part": "lcsc_part",
    "Manufacturer Part": "mpn",
    "Manufacturer": "manufacturer",
}
_RESERVED_EXPORT_ATTR_KEYS = frozenset(
    {
        "Symbol",
        "Device",
        "Footprint",
        "Designator",
        "Value",
        "Add into BOM",
        "Convert to PCB",
        "_native_part_name",
        "_native_symbol_type",
    }
)


def _as_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            num = float(stripped)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _as_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return False


def _round_coord(value: float) -> float:
    rounded = round(float(value), 6)
    return 0.0 if rounded == 0.0 else rounded


def _alloc_unique_uuid(raw_id: str, prefix: str, used: set[str]) -> str:
    base = sanitize_uuid(raw_id, prefix=prefix)
    if base not in used:
        used.add(base)
        return base
    counter = 1
    while True:
        suffix = f"_{counter}"
        trimmed = base[: max(1, 128 - len(suffix))]
        candidate = f"{trimmed}{suffix}"
        if candidate not in used:
            used.add(candidate)
            return candidate
        counter += 1


def _deterministic_hex16(seed: str) -> str:
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]


def _quant_key(pt: Point2D) -> tuple[int, int]:
    return (round(pt.x * 1_000_000), round(pt.y * 1_000_000))


def _is_filled_style(fill_color: Any, fill_style: Any) -> bool:
    if isinstance(fill_style, str) and fill_style.strip().upper() not in {"", "NONE", "0"}:
        return True
    if isinstance(fill_style, (int, float)) and not isinstance(fill_style, bool) and fill_style != 0:
        return True
    if isinstance(fill_color, str):
        cleaned = fill_color.strip().lower()
        if cleaned and cleaned not in {"none", "transparent"}:
            return True
    return False


def _parse_bus_members(bus_name: str) -> list[str]:
    stripped = bus_name.strip()
    if not stripped:
        return []
    match = _BUS_RANGE_RE.match(stripped)
    if match:
        prefix, start_s, end_s = match.group(1), match.group(2), match.group(3)
        start_idx = int(start_s)
        end_idx = int(end_s)
        if abs(end_idx - start_idx) <= 512:
            step = 1 if end_idx >= start_idx else -1
            return [f"{prefix}{idx}" for idx in range(start_idx, end_idx + step, step)]
    if "," in stripped:
        parts = [item.strip() for item in stripped.split(",") if item.strip()]
        if len(parts) >= 2:
            return parts
    return []


def _chain_segments_to_polylines(
    segments: Sequence[tuple[Point2D, Point2D]],
) -> list[list[Point2D]]:
    """Decompose an arbitrary segment graph into maximal non-branching polylines."""
    unique_edges: list[tuple[tuple[int, int], tuple[int, int], Point2D, Point2D]] = []
    seen_undirected: set[tuple[tuple[int, int], tuple[int, int]]] = set()
    for p1, p2 in segments:
        if distance_point_to_point(p1, p2) <= _DEGENERATE_LEN_TOL:
            continue
        k1 = _quant_key(p1)
        k2 = _quant_key(p2)
        if k1 == k2:
            continue
        undir = (k1, k2) if k1 < k2 else (k2, k1)
        if undir in seen_undirected:
            continue
        seen_undirected.add(undir)
        unique_edges.append((k1, k2, p1, p2))

    if not unique_edges:
        return []

    adj: dict[tuple[int, int], list[int]] = {}
    point_for_key: dict[tuple[int, int], Point2D] = {}
    for idx, (k1, k2, p1, p2) in enumerate(unique_edges):
        adj.setdefault(k1, []).append(idx)
        adj.setdefault(k2, []).append(idx)
        point_for_key.setdefault(k1, p1)
        point_for_key.setdefault(k2, p2)

    used_edge = [False] * len(unique_edges)
    polylines: list[list[Point2D]] = []

    def _other_end(edge_idx: int, curr_key: tuple[int, int]) -> tuple[tuple[int, int], Point2D]:
        k1, k2, p1, p2 = unique_edges[edge_idx]
        if curr_key == k1:
            return (k2, p2)
        return (k1, p1)

    # First trace maximal non-branching chains starting from degree != 2 vertices
    for start_key, incident in adj.items():
        if len(incident) == 2:
            continue
        for edge_idx in incident:
            if used_edge[edge_idx]:
                continue
            used_edge[edge_idx] = True
            next_key, next_pt = _other_end(edge_idx, start_key)
            chain: list[Point2D] = [point_for_key[start_key], next_pt]
            curr_key = next_key
            while len(adj[curr_key]) == 2:
                next_edge = next((e for e in adj[curr_key] if not used_edge[e]), None)
                if next_edge is None:
                    break
                used_edge[next_edge] = True
                curr_key, pt = _other_end(next_edge, curr_key)
                chain.append(pt)
            polylines.append(chain)

    # Remaining edges belong to pure cycles where every vertex has degree == 2
    for edge_idx in range(len(unique_edges)):
        if used_edge[edge_idx]:
            continue
        used_edge[edge_idx] = True
        k1, k2, p1, p2 = unique_edges[edge_idx]
        chain = [p1, p2]
        curr_key = k2
        while curr_key != k1:
            next_edge = next((e for e in adj[curr_key] if not used_edge[e]), None)
            if next_edge is None:
                break
            used_edge[next_edge] = True
            curr_key, pt = _other_end(next_edge, curr_key)
            chain.append(pt)
        polylines.append(chain)

    return polylines


def _infer_junction_points(doc: SCH_Document) -> list[Point2D]:
    """Identify points where >= 3 distinct wire segments meet or a wire endpoint tees onto a segment."""
    wires = [p for p in doc.list_primitives("wire") if isinstance(p, SCH_PrimitiveWire)]
    if not wires:
        return []

    existing_juncs = [
        Point2D(x=p.x, y=p.y)
        for p in doc.list_primitives("junction")
        if isinstance(p, SCH_PrimitiveJunction)
    ]

    # Collect all atomic wire segments and count incident segment degree per vertex
    all_segments: list[tuple[str, Point2D, Point2D]] = []
    vertex_degree: dict[tuple[int, int], int] = {}
    vertex_point: dict[tuple[int, int], Point2D] = {}
    endpoints: list[tuple[str, Point2D]] = []

    for wire in wires:
        pts = wire.points
        endpoints.append((wire.uuid, pts[0]))
        endpoints.append((wire.uuid, pts[-1]))
        for idx in range(len(pts) - 1):
            a = pts[idx]
            b = pts[idx + 1]
            if distance_point_to_point(a, b) <= _DEGENERATE_LEN_TOL:
                continue
            all_segments.append((wire.uuid, a, b))
            ka = _quant_key(a)
            kb = _quant_key(b)
            vertex_degree[ka] = vertex_degree.get(ka, 0) + 1
            vertex_degree[kb] = vertex_degree.get(kb, 0) + 1
            vertex_point.setdefault(ka, a)
            vertex_point.setdefault(kb, b)

    candidates: list[Point2D] = []
    seen_keys: set[tuple[int, int]] = set()

    def _add_candidate(pt: Point2D) -> None:
        if any(distance_point_to_point(pt, ej) <= _JUNCTION_TOL_MM for ej in existing_juncs):
            return
        k = _quant_key(pt)
        if k in seen_keys:
            return
        if any(distance_point_to_point(pt, prev) <= _JUNCTION_TOL_MM for prev in candidates):
            return
        seen_keys.add(k)
        candidates.append(pt)

    for key, deg in vertex_degree.items():
        if deg >= 3:
            _add_candidate(vertex_point[key])

    # Also detect T-junctions where a wire endpoint touches the strict interior of another wire segment
    for ep_wire_uuid, ep in endpoints:
        for seg_wire_uuid, a, b in all_segments:
            if ep_wire_uuid == seg_wire_uuid:
                continue
            if (
                distance_point_to_point(ep, a) > _JUNCTION_TOL_MM
                and distance_point_to_point(ep, b) > _JUNCTION_TOL_MM
                and distance_point_to_segment(ep, a, b) <= _JUNCTION_TOL_MM
            ):
                _add_candidate(ep)
                break

    return candidates


def _split_segments_at_junctions(
    segments: Sequence[tuple[Point2D, Point2D]],
    junctions: Sequence[Point2D],
) -> list[tuple[Point2D, Point2D]]:
    """Split straight wire segments at explicit interior junction points so EasyEDA Pro infers junctions."""
    if not junctions:
        return list(segments)

    result: list[tuple[Point2D, Point2D]] = []
    for a, b in segments:
        dx = b.x - a.x
        dy = b.y - a.y
        seg_len_sq = dx * dx + dy * dy
        if seg_len_sq <= _DEGENERATE_LEN_TOL:
            continue
        splits: list[tuple[float, Point2D]] = []
        for jpt in junctions:
            if (
                distance_point_to_point(jpt, a) > _JUNCTION_TOL_MM
                and distance_point_to_point(jpt, b) > _JUNCTION_TOL_MM
                and distance_point_to_segment(jpt, a, b) <= _JUNCTION_TOL_MM
            ):
                t = ((jpt.x - a.x) * dx + (jpt.y - a.y) * dy) / seg_len_sq
                if 0.0 < t < 1.0:
                    splits.append((t, jpt))
        if not splits:
            result.append((a, b))
            continue
        splits.sort(key=lambda item: item[0])
        ordered_pts = [a] + [pt for _, pt in splits] + [b]
        for idx in range(len(ordered_pts) - 1):
            if distance_point_to_point(ordered_pts[idx], ordered_pts[idx + 1]) > _DEGENERATE_LEN_TOL:
                result.append((ordered_pts[idx], ordered_pts[idx + 1]))
    return result


def _arc_to_three_points_mm(arc: SCH_PrimitiveArc) -> tuple[Point2D, Point2D, Point2D]:
    """Convert center/radius/start_angle/end_angle arc to 3 points (start, mid, end) in mm."""
    start_deg = float(arc.start_angle)
    end_deg = float(arc.end_angle)
    sweep = end_deg - start_deg
    if abs(sweep) < 1e-6:
        end_deg = start_deg + 1.0
        sweep = 1.0
    elif abs(sweep) >= 359.999:
        sweep = math.copysign(359.0, sweep)
        end_deg = start_deg + sweep
    mid_deg = start_deg + sweep * 0.5

    def _pt_at(deg: float) -> Point2D:
        rad = math.radians(deg)
        return Point2D(
            x=arc.center.x + arc.radius * math.cos(rad),
            y=arc.center.y + arc.radius * math.sin(rad),
        )

    return (_pt_at(start_deg), _pt_at(mid_deg), _pt_at(end_deg))


def _lookup_symbol(
    lib_registry: LIB_LibrariesList | None,
    sym_uuid_raw: str | None,
) -> LIB_Symbol | None:
    if lib_registry is None or not sym_uuid_raw or not sym_uuid_raw.strip():
        return None
    for candidate in (sym_uuid_raw.strip(), sanitize_uuid(sym_uuid_raw.strip(), prefix="sym")):
        try:
            return lib_registry.get_symbol(candidate)
        except NotFoundError:
            continue
    return None


def _lookup_device(
    lib_registry: LIB_LibrariesList | None,
    dev_uuid_raw: str | None,
) -> LIB_Device | None:
    if lib_registry is None or not dev_uuid_raw or not dev_uuid_raw.strip():
        return None
    for candidate in (dev_uuid_raw.strip(), sanitize_uuid(dev_uuid_raw.strip(), prefix="dev")):
        try:
            return lib_registry.get_device(candidate)
        except NotFoundError:
            continue
    return None


def _resolve_symbol_type(
    sym_uuid_raw: str | None,
    symbol: LIB_Symbol | None,
    symbol_types: dict[str, int] | None,
) -> int | None:
    if symbol_types and sym_uuid_raw:
        raw_clean = sym_uuid_raw.strip()
        if raw_clean in symbol_types:
            return int(symbol_types[raw_clean])
        sanitized = sanitize_uuid(raw_clean, prefix="sym")
        if sanitized in symbol_types:
            return int(symbol_types[sanitized])
    if symbol is not None:
        for prop_key in ("symbolType", "symbol_type", "native_symbol_type", "docType"):
            raw_val = symbol.properties.get(prop_key)
            if raw_val is not None and str(raw_val).strip():
                try:
                    return int(str(raw_val).strip())
                except ValueError:
                    continue
    return None


def _filter_symbol_pins(symbol: LIB_Symbol, part_name: str) -> list[LIB_SymbolPin]:
    """Return pins belonging to part_name for multi-part symbols when metadata or layout indicates sub-parts."""
    if not part_name or not symbol.pins:
        return list(symbol.pins)
    for prop_key in ("part_pins", "native_part_pins", "parts_pins"):
        raw_mapping = symbol.properties.get(prop_key)
        if not raw_mapping:
            continue
        try:
            parsed = json.loads(raw_mapping)
        except ValueError:
            continue
        if isinstance(parsed, dict) and part_name in parsed and isinstance(parsed[part_name], list):
            allowed = {str(pnum) for pnum in parsed[part_name]}
            filtered = [pin for pin in symbol.pins if pin.pin_number in allowed]
            if filtered:
                return filtered

    # Multi-part fallback (e.g. TL072CP.1 / TL072CP.2): when pins from sequential PART blocks
    # reuse identical local pin coordinates, partition into ordered sub-part buckets.
    part_match = re.search(r"\.(\d+)$", part_name.strip())
    if part_match:
        part_idx = int(part_match.group(1))
        buckets: list[list[LIB_SymbolPin]] = []
        current_bucket: list[LIB_SymbolPin] = []
        current_coords: set[tuple[int, int]] = set()
        overlap_count = 0
        for pin in symbol.pins:
            ckey = (round(pin.x * 1000), round(pin.y * 1000))
            if ckey in current_coords:
                overlap_count += 1
                buckets.append(current_bucket)
                current_bucket = [pin]
                current_coords = {ckey}
            else:
                current_bucket.append(pin)
                current_coords.add(ckey)
        if current_bucket:
            buckets.append(current_bucket)
        # Apply partition when >= 2 sub-part buckets are formed with at least 2 pins per bucket
        # or when explicitly referencing part_idx >= 2.
        if len(buckets) >= 2 and 1 <= part_idx <= len(buckets):
            if part_idx >= 2 or (overlap_count >= 1 and all(len(b) >= 2 for b in buckets)):
                return buckets[part_idx - 1]
    return list(symbol.pins)


def _classify_component_instance(
    *,
    attrs: dict[str, str],
    symbol: LIB_Symbol | None,
    sym_type: int | None,
) -> str:
    """Classify a native schematic COMPONENT into frame, net_flag, net_port, unmapped, or component."""
    if sym_type == 20:
        return "frame"
    if sym_type == 18:
        return "net_flag"
    if sym_type in (19, 25):
        return "net_port"

    has_designator = bool(attrs.get("Designator", "").strip())
    has_global_net = bool(attrs.get("Global Net Name", "").strip())
    has_device = bool(attrs.get("Device", "").strip())
    has_name = bool(attrs.get("Name", "").strip())
    sym_name_lower = (symbol.name if symbol is not None else "").strip().lower()
    sym_prefix_upper = (symbol.designator_prefix if symbol is not None else "").strip().upper()
    sym_has_net_override = symbol is not None and any(pin.net_override for pin in symbol.pins)

    if has_global_net and not has_designator:
        return "net_flag"

    if not has_designator and (
        any(key in attrs for key in _FRAME_ATTR_KEYS)
        or "sheet-symbol" in sym_name_lower
        or "sheet_symbol" in sym_name_lower
    ):
        return "frame"

    if not has_designator and (
        "netport" in sym_name_lower
        or "net_port" in sym_name_lower
        or "offpage" in sym_name_lower
        or sym_prefix_upper == "NET"
    ):
        return "net_port"

    if not has_designator and (
        sym_has_net_override
        or sym_prefix_upper == "PWR"
        or sym_name_lower.startswith(("power-", "power_", "ground-", "ground_", "gnd", "vcc"))
        or (symbol is not None and bool(symbol.properties.get("Global Net Name", "").strip()))
    ):
        return "net_flag"

    if has_name and not has_device and not has_designator:
        return "net_port"

    if sym_type in (21, 31) and not has_designator and (symbol is None or not symbol.pins):
        return "unmapped"

    return "component"


def _infer_flag_type(net_name: str, symbol: LIB_Symbol | None) -> str:
    upper_net = net_name.strip().upper()
    sym_upper = (symbol.name if symbol is not None else "").strip().upper()
    if (
        "GND" in upper_net
        or upper_net == "0"
        or "GROUND" in sym_upper
        or "GND" in sym_upper
    ):
        return "GND"
    return "POWER"


def _resolve_flag_lib_refs(
    prim: SCH_PrimitiveNetFlag,
    lib_registry: LIB_LibrariesList | None,
    fmeta: dict[str, Any] | None,
) -> tuple[str, str]:
    """Resolve (symbol_uuid, device_uuid) for a component-form schematic net flag."""
    sym_raw = str(fmeta.get("symbol_uuid_raw") or "").strip() if fmeta else ""
    dev_raw = str(fmeta.get("device_uuid_raw") or "").strip() if fmeta else ""
    if lib_registry is None:
        return (sym_raw, dev_raw)

    virtual_devs = [
        dev
        for dev in lib_registry.search(limit=10000)
        if dev.is_virtual or dev.classification == LIB_Classification.POWER
    ]

    if sym_raw and not dev_raw:
        sym_san = sanitize_uuid(sym_raw, prefix="sym")
        for dev in virtual_devs:
            if dev.symbol_uuid in (sym_raw, sym_san):
                dev_raw = dev.uuid
                break
        return (sym_raw, dev_raw)

    if sym_raw:
        return (sym_raw, dev_raw)

    if not virtual_devs:
        return ("", dev_raw)

    net_upper = prim.net_name.strip().upper()
    is_gnd = prim.flag_type == "GND" or "GND" in net_upper or net_upper == "0"

    # Pass 1: exact net name match on virtual device/symbol
    for dev in virtual_devs:
        dev_val = str(dev.attributes.get("value") or "").strip().upper()
        if dev_val == net_upper:
            return (dev.symbol_uuid, dev.uuid)
        try:
            sym = lib_registry.get_symbol(dev.symbol_uuid)
        except NotFoundError:
            continue
        sym_net = str(sym.properties.get("Global Net Name") or "").strip().upper()
        if sym_net == net_upper or any(
            (p.net_override or "").strip().upper() == net_upper for p in sym.pins
        ):
            return (dev.symbol_uuid, dev.uuid)

    # Pass 2: role fallback (GND vs POWER rail)
    if is_gnd:
        for dev in virtual_devs:
            hay = f"{dev.name} {dev.attributes.get('value', '')}".upper()
            if "GND" in hay or "GROUND" in hay:
                return (dev.symbol_uuid, dev.uuid)
    else:
        power_candidates = [
            dev
            for dev in virtual_devs
            if not any(tok in f"{dev.name} {dev.attributes.get('value', '')}".upper() for tok in ("GND", "GROUND"))
        ]
        preferred_tokens: tuple[str, ...] = ()
        if "3V3" in net_upper or "3.3" in net_upper:
            preferred_tokens = ("3V3", "3.3")
        elif "5V" in net_upper:
            preferred_tokens = ("5V",)
        for tok in preferred_tokens:
            for dev in power_candidates:
                if tok in f"{dev.name} {dev.attributes.get('value', '')}".upper():
                    return (dev.symbol_uuid, dev.uuid)
        if power_candidates:
            return (power_candidates[0].symbol_uuid, power_candidates[0].uuid)

    return ("", dev_raw)


def _infer_port_direction(attrs: dict[str, str], symbol: LIB_Symbol | None) -> str:
    explicit = attrs.get("Direction", "").strip().upper()
    if explicit in {"INPUT", "IN"}:
        return "INPUT"
    if explicit in {"OUTPUT", "OUT"}:
        return "OUTPUT"
    if explicit in {"BIDIRECTIONAL", "BI", "INOUT"}:
        return "BIDIRECTIONAL"

    sym_upper = (symbol.name if symbol is not None else "").strip().upper()
    if "OUT" in sym_upper and "INOUT" not in sym_upper:
        return "OUTPUT"
    if sym_upper.endswith("-IN") or sym_upper.endswith("_IN") or "INPUT" in sym_upper:
        return "INPUT"
    if "BI" in sym_upper or "INOUT" in sym_upper:
        return "BIDIRECTIONAL"

    if symbol is not None and len(symbol.pins) == 1:
        pin = symbol.pins[0]
        if pin.electrical_type == PinElectricalType.INPUT or pin.pin_name.strip().upper() == "IN":
            return "INPUT"
        if pin.electrical_type == PinElectricalType.OUTPUT or pin.pin_name.strip().upper() == "OUT":
            return "OUTPUT"
    return "BIDIRECTIONAL"


def _resolve_single_pin_world_pos(
    comp_x_mm: float,
    comp_y_mm: float,
    rotation: float,
    mirrored: bool,
    symbol: LIB_Symbol | None,
) -> tuple[float, float, tuple[float, float]]:
    """Compute world electrical connection point for a 1-pin flag/port symbol."""
    if symbol is not None and len(symbol.pins) == 1:
        pin = symbol.pins[0]
        if abs(pin.x) > 1e-9 or abs(pin.y) > 1e-9:
            rotated = rotate_point(
                Point2D(x=pin.x, y=pin.y),
                Point2D(x=0.0, y=0.0),
                rotation,
                mirrored=mirrored,
            )
            return (comp_x_mm + rotated.x, comp_y_mm + rotated.y, (pin.x, pin.y))
    return (comp_x_mm, comp_y_mm, (0.0, 0.0))


def _register_classified_component(
    *,
    doc: SCH_Document,
    raw_id: str,
    part_name: str,
    x_mm: float,
    y_mm: float,
    rotation: float,
    mirrored: bool,
    locked: bool,
    custom_attrs: dict[str, Any],
    attrs: dict[str, str],
    raw_comp_record: Any,
    raw_attr_records: list[Any],
    lib_registry: LIB_LibrariesList,
    symbol_types: dict[str, int] | None,
    used_uuids: set[str],
    sheet_meta: dict[str, Any],
    warnings: list[NativeConversionWarning],
    source_name: str,
    is_v3: bool,
) -> None:
    """Classify and insert one native V2/V3 COMPONENT instance into SCH_Document or sheet_meta."""
    sym_uuid_raw = attrs.get("Symbol", "").strip()
    dev_uuid_raw = attrs.get("Device", "").strip()
    fp_uuid_raw = attrs.get("Footprint", "").strip()

    device = _lookup_device(lib_registry, dev_uuid_raw)
    symbol = _lookup_symbol(lib_registry, sym_uuid_raw)
    if symbol is None and device is not None:
        symbol = _lookup_symbol(lib_registry, device.symbol_uuid)

    sym_type = _resolve_symbol_type(sym_uuid_raw, symbol, symbol_types)
    classification = _classify_component_instance(
        attrs=attrs,
        symbol=symbol,
        sym_type=sym_type,
    )

    frame_key = "v3_frame_records" if is_v3 else "frame_records"
    unmapped_key = "v3_unmapped_records" if is_v3 else "unmapped_records"

    if classification == "frame":
        sheet_meta[frame_key].append(
            {
                "component": copy.deepcopy(raw_comp_record),
                "attrs": copy.deepcopy(raw_attr_records),
            }
        )
        return

    if classification == "unmapped":
        warnings.append(
            NativeConversionWarning(
                code="SCH_UNMAPPED_COMPONENT",
                message=f"Stashed non-electrical schematic symbol component {raw_id!r} (symbolType={sym_type})",
                source=source_name,
                record_tag="COMPONENT",
                record_id=raw_id,
            )
        )
        sheet_meta[unmapped_key].append(copy.deepcopy(raw_comp_record))
        for arec in raw_attr_records:
            sheet_meta[unmapped_key].append(copy.deepcopy(arec))
        return

    if classification == "net_flag":
        net_name = (
            attrs.get("Global Net Name", "").strip()
            or attrs.get("Name", "").strip()
            or (symbol.properties.get("Global Net Name", "").strip() if symbol is not None else "")
            or (symbol.name.strip() if symbol is not None else "")
        )
        if not net_name:
            warnings.append(
                NativeConversionWarning(
                    code="SCH_EMPTY_NET_FLAG",
                    message=f"Skipped net flag {raw_id!r} with empty net name",
                    source=source_name,
                    record_tag="COMPONENT",
                    record_id=raw_id,
                )
            )
            sheet_meta["skipped_records"].append(copy.deepcopy(raw_comp_record))
            sheet_meta["skipped_records"].extend(copy.deepcopy(raw_attr_records))
            return

        flag_type = _infer_flag_type(net_name, symbol)
        wx, wy, pin_offset = _resolve_single_pin_world_pos(x_mm, y_mm, rotation, mirrored, symbol)
        flag_uuid = _alloc_unique_uuid(raw_id, "flag", used_uuids)
        flag = SCH_PrimitiveNetFlag(
            uuid=flag_uuid,
            net_name=net_name,
            flag_type=flag_type,
            x=wx,
            y=wy,
            rotation=rotation,
        )
        doc._register_primitive(flag)
        sheet_meta["id_map"][flag_uuid] = raw_id
        sheet_meta["flag_meta"][flag_uuid] = {
            "source_kind": "component",
            "raw_id": raw_id,
            "part_name": part_name,
            "mirrored": mirrored,
            "locked": locked,
            "custom_attrs": copy.deepcopy(custom_attrs),
            "pin_offset_mm": list(pin_offset),
            "symbol_uuid_raw": sym_uuid_raw,
            "device_uuid_raw": dev_uuid_raw,
            "raw_component": copy.deepcopy(raw_comp_record),
            "raw_attrs": copy.deepcopy(raw_attr_records),
        }
        return

    if classification == "net_port":
        net_name = (
            attrs.get("Name", "").strip()
            or attrs.get("Global Net Name", "").strip()
        )
        if not net_name:
            warnings.append(
                NativeConversionWarning(
                    code="SCH_EMPTY_NET_PORT",
                    message=f"Skipped net port {raw_id!r} with empty net name",
                    source=source_name,
                    record_tag="COMPONENT",
                    record_id=raw_id,
                )
            )
            sheet_meta["skipped_records"].append(copy.deepcopy(raw_comp_record))
            sheet_meta["skipped_records"].extend(copy.deepcopy(raw_attr_records))
            return

        direction = _infer_port_direction(attrs, symbol)
        wx, wy, pin_offset = _resolve_single_pin_world_pos(x_mm, y_mm, rotation, mirrored, symbol)
        port_uuid = _alloc_unique_uuid(raw_id, "port", used_uuids)
        port = SCH_PrimitiveNetPort(
            uuid=port_uuid,
            net_name=net_name,
            direction=direction,
            x=wx,
            y=wy,
            sheet_link=attrs.get("Sheet Link", "").strip() or None,
        )
        doc._register_primitive(port)
        sheet_meta["id_map"][port_uuid] = raw_id
        sheet_meta["port_meta"][port_uuid] = {
            "raw_id": raw_id,
            "part_name": part_name,
            "rotation": rotation,
            "mirrored": mirrored,
            "locked": locked,
            "custom_attrs": copy.deepcopy(custom_attrs),
            "pin_offset_mm": list(pin_offset),
            "symbol_uuid_raw": sym_uuid_raw,
            "device_uuid_raw": dev_uuid_raw,
            "raw_component": copy.deepcopy(raw_comp_record),
            "raw_attrs": copy.deepcopy(raw_attr_records),
        }
        return

    # Regular electrical device component
    if sym_uuid_raw and symbol is None:
        warnings.append(
            NativeConversionWarning(
                code="SCH_MISSING_SYMBOL",
                message=f"Symbol {sym_uuid_raw!r} referenced by component {raw_id!r} was not found in lib_registry",
                source=source_name,
                record_tag="COMPONENT",
                record_id=raw_id,
            )
        )
    if dev_uuid_raw and device is None:
        warnings.append(
            NativeConversionWarning(
                code="SCH_MISSING_DEVICE",
                message=f"Device {dev_uuid_raw!r} referenced by component {raw_id!r} was not found in lib_registry",
                source=source_name,
                record_tag="COMPONENT",
                record_id=raw_id,
            )
        )

    resolved_symbol_uuid = (
        symbol.uuid
        if symbol is not None
        else (
            device.symbol_uuid
            if device is not None
            else sanitize_uuid(sym_uuid_raw or raw_id, prefix="sym")
        )
    )
    resolved_device_uuid = (
        device.uuid
        if device is not None
        else sanitize_uuid(dev_uuid_raw or sym_uuid_raw or raw_id, prefix="dev")
    )
    resolved_footprint_uuid: str | None = None
    if fp_uuid_raw:
        try:
            resolved_footprint_uuid = lib_registry.get_footprint(fp_uuid_raw).uuid
        except NotFoundError:
            sanitized_fp = sanitize_uuid(fp_uuid_raw, prefix="fp")
            try:
                resolved_footprint_uuid = lib_registry.get_footprint(sanitized_fp).uuid
            except NotFoundError:
                resolved_footprint_uuid = sanitized_fp
    elif device is not None and device.footprint_uuid:
        resolved_footprint_uuid = device.footprint_uuid

    designator = attrs.get("Designator", "").strip()
    if not designator:
        prefix = symbol.designator_prefix if symbol is not None else "U"
        designator = f"{prefix}?"

    merged_attrs: dict[str, Any] = {}
    if device is not None:
        merged_attrs.update(copy.deepcopy(device.attributes))
        if device.lcsc_part and "lcsc_part" not in merged_attrs:
            merged_attrs["lcsc_part"] = device.lcsc_part
        if device.mpn and "mpn" not in merged_attrs:
            merged_attrs["mpn"] = device.mpn
        if device.manufacturer and "manufacturer" not in merged_attrs:
            merged_attrs["manufacturer"] = device.manufacturer

    for key, val in custom_attrs.items():
        merged_attrs[str(key)] = val
    for key, val in attrs.items():
        merged_attrs[key] = val
    for native_key, mirror_key in _SYNTHETIC_ATTR_MIRROR_MAP.items():
        native_val = str(merged_attrs.get(native_key, "")).strip()
        if native_val and not merged_attrs.get(mirror_key):
            merged_attrs[mirror_key] = native_val
    if part_name:
        merged_attrs["_native_part_name"] = part_name

    raw_name_attr = attrs.get("Name", "").strip()
    if raw_name_attr.startswith("={") and raw_name_attr.endswith("}"):
        raw_name_attr = ""
    part_base = part_name.rsplit(".", 1)[0].strip() if "." in part_name else part_name.strip()
    comp_name = (
        (device.name.strip() if device is not None else "")
        or raw_name_attr
        or (symbol.name.strip() if symbol is not None else "")
        or part_base
        or designator
    )

    comp_value = attrs.get("Value", "")
    if not comp_value and device is not None:
        comp_value = str(
            device.attributes.get("Value")
            or device.attributes.get("value")
            or ""
        )

    bom_attr = attrs.get("Add into BOM", "").strip().lower()
    bom_exclude = bom_attr in {"no", "false", "0"}
    pcb_attr = attrs.get("Convert to PCB", "").strip().lower()
    is_virtual = bool(device.is_virtual) if device is not None else (pcb_attr in {"no", "false", "0"})

    selected_pins = _filter_symbol_pins(symbol, part_name) if symbol is not None else []
    sch_pins = [
        SCH_PrimitivePin(
            pin_number=pin.pin_number,
            pin_name=pin.pin_name,
            electrical_type=pin.electrical_type,
            x=pin.x,
            y=pin.y,
            rotation=pin.rotation,
            length=pin.length,
            net_override=pin.net_override,
        )
        for pin in selected_pins
    ]

    comp_uuid = _alloc_unique_uuid(raw_id, "comp", used_uuids)
    component = SCH_PrimitiveComponent(
        uuid=comp_uuid,
        designator=designator,
        device_uuid=resolved_device_uuid,
        symbol_uuid=resolved_symbol_uuid,
        footprint_uuid=resolved_footprint_uuid,
        is_virtual=is_virtual,
        name=comp_name,
        value=str(comp_value),
        x=x_mm,
        y=y_mm,
        rotation=rotation,
        mirrored=mirrored,
        pins=sch_pins,
        attributes=merged_attrs,
        bom_exclude=bom_exclude,
    )
    doc.create_component(component)
    sheet_meta["id_map"][comp_uuid] = raw_id
    sheet_meta["component_meta"][comp_uuid] = {
        "raw_id": raw_id,
        "part_name": part_name,
        "locked": locked,
        "custom_attrs": copy.deepcopy(custom_attrs),
        "symbol_uuid_raw": sym_uuid_raw,
        "device_uuid_raw": dev_uuid_raw,
        "footprint_uuid_raw": fp_uuid_raw,
        "raw_component": copy.deepcopy(raw_comp_record),
        "raw_attrs": copy.deepcopy(raw_attr_records),
    }


def _create_empty_sheet_meta(source_format: str) -> dict[str, Any]:
    return {
        "source_format": source_format,
        "doctype": None,
        "head": None,
        "v2_linestyles": [],
        "v2_fontstyles": [],
        "frame_records": [],
        "v3_frame_records": [],
        "bus_entries": [],
        "unmapped_records": [],
        "v3_unmapped_records": [],
        "skipped_records": [],
        "id_map": {},
        "component_meta": {},
        "flag_meta": {},
        "port_meta": {},
        "wire_meta": {},
        "bus_meta": {},
        "poly_meta": {},
        "rect_meta": {},
        "circle_meta": {},
        "arc_meta": {},
        "text_meta": {},
        "v3_doc_head": None,
        "v3_meta": None,
        "v3_canvas": None,
        "v3_y_down": None,
    }


def _extract_v2_segments(
    raw_segments: Any,
    *,
    y_down: bool = False,
) -> list[tuple[Point2D, Point2D]]:
    segments: list[tuple[Point2D, Point2D]] = []
    if not isinstance(raw_segments, list):
        return segments
    for seg in raw_segments:
        if not isinstance(seg, list) or len(seg) < 4:
            continue
        coords: list[Point2D] = []
        for idx in range(0, len(seg) - 1, 2):
            sx = _as_finite_float(seg[idx])
            sy = _as_finite_float(seg[idx + 1])
            if sx is None or sy is None:
                coords = []
                break
            coords.append(Point2D(x=sch_to_mm(sx), y=sch_y_to_mm(sy, y_down=y_down)))
        for idx in range(len(coords) - 1):
            if distance_point_to_point(coords[idx], coords[idx + 1]) > _DEGENERATE_LEN_TOL:
                segments.append((coords[idx], coords[idx + 1]))
    return segments


# ---------------------------------------------------------------------------
# Public V2 Schematic Sheet Import / Export
# ---------------------------------------------------------------------------


def import_v2_schematic_sheet(
    records: Sequence[list[Any]],
    *,
    doc_uuid: str,
    name: str,
    sheet_number: int,
    lib_registry: LIB_LibrariesList,
    symbol_types: dict[str, int] | None = None,
    warnings: list[NativeConversionWarning],
) -> tuple[SCH_Document, dict[str, Any]]:
    """Import an EasyEDA Pro V2 `.esch` record list into an `SCH_Document` + lossless metadata."""
    clean_doc_uuid = sanitize_uuid(doc_uuid, prefix="sch")
    clean_name = name.strip() if isinstance(name, str) and name.strip() else f"Sheet{sheet_number}"
    doc = SCH_Document(doc_uuid=clean_doc_uuid, name=clean_name, sheet_number=sheet_number)
    sheet_meta = _create_empty_sheet_meta("v2")
    used_uuids: set[str] = set()

    line_styles: dict[str, dict[str, Any]] = {}
    font_styles: dict[str, dict[str, Any]] = {}
    attrs_by_parent: dict[str, list[list[Any]]] = {}
    parent_ids_known: set[str] = set()

    # Pass 1: collect headers, styles, parent IDs, and ATTR records
    for rec in records:
        if not isinstance(rec, list) or not rec:
            continue
        tag = str(rec[0])
        if tag == "DOCTYPE":
            sheet_meta["doctype"] = copy.deepcopy(rec)
        elif tag == "HEAD":
            sheet_meta["head"] = copy.deepcopy(rec)
        elif tag == "LINESTYLE" and len(rec) >= 2:
            sheet_meta["v2_linestyles"].append(copy.deepcopy(rec))
            style_id = str(rec[1])
            stroke_w = _as_finite_float(rec[5]) if len(rec) > 5 else None
            fill_color = rec[4] if len(rec) > 4 else None
            fill_style = rec[6] if len(rec) > 6 else None
            line_styles[style_id] = {
                "width_mm": sch_to_mm(stroke_w) if stroke_w is not None and stroke_w > 0.0 else _DEFAULT_STROKE_WIDTH_MM,
                "filled": _is_filled_style(fill_color, fill_style),
                "raw": copy.deepcopy(rec),
            }
        elif tag == "FONTSTYLE" and len(rec) >= 2:
            sheet_meta["v2_fontstyles"].append(copy.deepcopy(rec))
            style_id = str(rec[1])
            font_sz = _as_finite_float(rec[5]) if len(rec) > 5 else None
            font_styles[style_id] = {
                "font_size_mm": sch_to_mm(font_sz) if font_sz is not None and font_sz > 0.0 else _DEFAULT_FONT_SIZE_MM,
                "raw": copy.deepcopy(rec),
            }
        elif tag == "ATTR" and len(rec) >= 5:
            parent_id = str(rec[2]) if rec[2] is not None else ""
            attrs_by_parent.setdefault(parent_id, []).append(rec)
        elif tag in {"COMPONENT", "WIRE", "BUS"} and len(rec) >= 2:
            parent_ids_known.add(str(rec[1]))

    def _line_style_info(style_id: Any) -> tuple[float, bool]:
        info = line_styles.get(str(style_id)) if style_id is not None else None
        if info is None:
            return (_DEFAULT_STROKE_WIDTH_MM, False)
        return (float(info["width_mm"]), bool(info["filled"]))

    def _font_size_mm(style_id: Any) -> float:
        info = font_styles.get(str(style_id)) if style_id is not None else None
        if info is None:
            return _DEFAULT_FONT_SIZE_MM
        return float(info["font_size_mm"])

    # Pass 2: convert schematic primitives
    for rec in records:
        if not isinstance(rec, list) or not rec:
            continue
        tag = str(rec[0])
        if tag in {"DOCTYPE", "HEAD", "LINESTYLE", "FONTSTYLE", "ATTR"}:
            continue

        if tag == "COMPONENT":
            if len(rec) < 7:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_MALFORMED_COMPONENT",
                        message="Skipped malformed V2 COMPONENT record with insufficient fields",
                        source=clean_name,
                        record_tag="COMPONENT",
                        record_id=str(rec[1]) if len(rec) > 1 else "",
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue
            raw_id = str(rec[1])
            part_name = str(rec[2]) if rec[2] is not None else ""
            raw_x = _as_finite_float(rec[3])
            raw_y = _as_finite_float(rec[4])
            raw_rot = _as_finite_float(rec[5])
            if raw_x is None or raw_y is None or raw_rot is None:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_MALFORMED_COMPONENT",
                        message=f"Skipped V2 COMPONENT {raw_id!r} with non-finite coordinates",
                        source=clean_name,
                        record_tag="COMPONENT",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue
            mirrored = _as_bool_flag(rec[6])
            custom_attrs = dict(rec[7]) if len(rec) > 7 and isinstance(rec[7], dict) else {}
            locked = _as_bool_flag(rec[8]) if len(rec) > 8 else False

            raw_attr_records = attrs_by_parent.get(raw_id, [])
            attr_dict: dict[str, str] = {}
            for arec in raw_attr_records:
                akey = str(arec[3]) if len(arec) > 3 and arec[3] is not None else ""
                aval = "" if len(arec) <= 4 or arec[4] is None else str(arec[4])
                if akey:
                    attr_dict[akey] = aval

            _register_classified_component(
                doc=doc,
                raw_id=raw_id,
                part_name=part_name,
                x_mm=sch_to_mm(raw_x),
                y_mm=sch_y_to_mm(raw_y, y_down=False),
                rotation=raw_rot,
                mirrored=mirrored,
                locked=locked,
                custom_attrs=custom_attrs,
                attrs=attr_dict,
                raw_comp_record=rec,
                raw_attr_records=raw_attr_records,
                lib_registry=lib_registry,
                symbol_types=symbol_types,
                used_uuids=used_uuids,
                sheet_meta=sheet_meta,
                warnings=warnings,
                source_name=clean_name,
                is_v3=False,
            )
            continue

        if tag == "WIRE":
            raw_id = str(rec[1]) if len(rec) > 1 else ""
            raw_attr_records = attrs_by_parent.get(raw_id, [])
            segments = _extract_v2_segments(rec[2] if len(rec) > 2 else [], y_down=False)
            polylines = _chain_segments_to_polylines(segments)
            if not polylines:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_WIRE",
                        message=f"Skipped degenerate zero-length V2 WIRE {raw_id!r}",
                        source=clean_name,
                        record_tag="WIRE",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                sheet_meta["skipped_records"].extend(copy.deepcopy(raw_attr_records))
                continue

            net_names: list[tuple[str, list[Any]]] = []
            for arec in raw_attr_records:
                if len(arec) > 4 and str(arec[3]) == "NET" and arec[4] is not None:
                    nval = str(arec[4]).strip()
                    if nval:
                        net_names.append((nval, arec))
            primary_net = net_names[0][0] if net_names else None
            style_id = str(rec[3]) if len(rec) > 3 and rec[3] is not None else "st1"
            locked = _as_bool_flag(rec[4]) if len(rec) > 4 else False

            for idx, poly_pts in enumerate(polylines):
                seed = raw_id if idx == 0 else f"{raw_id}_b{idx}"
                w_uuid = _alloc_unique_uuid(seed, "wire", used_uuids)
                wire = SCH_PrimitiveWire(uuid=w_uuid, points=poly_pts, net_name=primary_net)
                doc._register_primitive(wire)
                sheet_meta["id_map"][w_uuid] = raw_id
                sheet_meta["wire_meta"][w_uuid] = {
                    "group_id": raw_id,
                    "branch_index": idx,
                    "style_id": style_id,
                    "locked": locked,
                    "raw_attrs": copy.deepcopy(raw_attr_records) if idx == 0 else [],
                }

            # If distinct secondary NET labels were attached to the same wire at coordinates, preserve them as NET_LABEL flags
            seen_extra_nets = {primary_net} if primary_net else set()
            for extra_net, arec in net_names[1:]:
                if extra_net in seen_extra_nets:
                    continue
                seen_extra_nets.add(extra_net)
                ax = _as_finite_float(arec[7]) if len(arec) > 7 else None
                ay = _as_finite_float(arec[8]) if len(arec) > 8 else None
                arot = _as_finite_float(arec[9]) if len(arec) > 9 else 0.0
                if ax is not None and ay is not None:
                    f_uuid = _alloc_unique_uuid(str(arec[1]), "nlab", used_uuids)
                    flag = SCH_PrimitiveNetFlag(
                        uuid=f_uuid,
                        net_name=extra_net,
                        flag_type="NET_LABEL",
                        x=sch_to_mm(ax),
                        y=sch_y_to_mm(ay, y_down=False),
                        rotation=arot if arot is not None else 0.0,
                    )
                    doc._register_primitive(flag)
                    sheet_meta["id_map"][f_uuid] = str(arec[1])
                    sheet_meta["flag_meta"][f_uuid] = {
                        "source_kind": "attr",
                        "raw_id": str(arec[1]),
                        "raw_attr": copy.deepcopy(arec),
                    }
            continue

        if tag == "BUS":
            raw_id = str(rec[1]) if len(rec) > 1 else ""
            raw_attr_records = attrs_by_parent.get(raw_id, [])
            segments = _extract_v2_segments(rec[2] if len(rec) > 2 else [], y_down=False)
            polylines = _chain_segments_to_polylines(segments)
            if not polylines:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_BUS",
                        message=f"Skipped degenerate zero-length V2 BUS {raw_id!r}",
                        source=clean_name,
                        record_tag="BUS",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                sheet_meta["skipped_records"].extend(copy.deepcopy(raw_attr_records))
                continue

            bus_name = ""
            for arec in raw_attr_records:
                if len(arec) > 4 and str(arec[3]) in {"NET", "Name"} and arec[4] is not None:
                    candidate = str(arec[4]).strip()
                    if candidate:
                        bus_name = candidate
                        break
            if not bus_name:
                bus_name = f"BUS_{raw_id}" if raw_id else "BUS"
            members = _parse_bus_members(bus_name)
            style_id = str(rec[3]) if len(rec) > 3 and rec[3] is not None else "st1"
            locked = _as_bool_flag(rec[4]) if len(rec) > 4 else False

            for idx, poly_pts in enumerate(polylines):
                seed = raw_id if idx == 0 else f"{raw_id}_b{idx}"
                b_uuid = _alloc_unique_uuid(seed, "bus", used_uuids)
                bus = SCH_PrimitiveBus(
                    uuid=b_uuid,
                    points=poly_pts,
                    bus_name=bus_name,
                    members=list(members),
                )
                doc._register_primitive(bus)
                sheet_meta["id_map"][b_uuid] = raw_id
                sheet_meta["bus_meta"][b_uuid] = {
                    "group_id": raw_id,
                    "branch_index": idx,
                    "style_id": style_id,
                    "locked": locked,
                    "raw_attrs": copy.deepcopy(raw_attr_records) if idx == 0 else [],
                }
            continue

        if tag == "BUSENTRY":
            sheet_meta["bus_entries"].append(copy.deepcopy(rec))
            continue

        if tag == "POLY":
            raw_id = str(rec[1]) if len(rec) > 1 else ""
            raw_coords = rec[2] if len(rec) > 2 and isinstance(rec[2], list) else []
            closed = _as_bool_flag(rec[3]) if len(rec) > 3 else False
            style_id = str(rec[4]) if len(rec) > 4 and rec[4] is not None else "st1"
            locked = _as_bool_flag(rec[5]) if len(rec) > 5 else False
            width_mm, filled = _line_style_info(style_id)

            pts: list[Point2D] = []
            valid_coords = len(raw_coords) >= 4 and len(raw_coords) % 2 == 0
            if valid_coords:
                for idx in range(0, len(raw_coords), 2):
                    px = _as_finite_float(raw_coords[idx])
                    py = _as_finite_float(raw_coords[idx + 1])
                    if px is None or py is None:
                        valid_coords = False
                        break
                    pts.append(Point2D(x=sch_to_mm(px), y=sch_y_to_mm(py, y_down=False)))

            if not valid_coords or len(pts) < 2:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_POLY",
                        message=f"Skipped degenerate V2 POLY {raw_id!r} with fewer than 2 valid points",
                        source=clean_name,
                        record_tag="POLY",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue

            if len(pts) == 2 and not closed:
                if distance_point_to_point(pts[0], pts[1]) <= _DEGENERATE_LEN_TOL:
                    warnings.append(
                        NativeConversionWarning(
                            code="SCH_DEGENERATE_POLY",
                            message=f"Skipped zero-length V2 POLY line {raw_id!r}",
                            source=clean_name,
                            record_tag="POLY",
                            record_id=raw_id,
                        )
                    )
                    sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                    continue
                l_uuid = _alloc_unique_uuid(raw_id, "line", used_uuids)
                line = SCH_PrimitiveLine(uuid=l_uuid, start=pts[0], end=pts[1], width=width_mm)
                doc._register_primitive(line)
                sheet_meta["id_map"][l_uuid] = raw_id
                sheet_meta["poly_meta"][l_uuid] = {
                    "raw_id": raw_id,
                    "closed": False,
                    "style_id": style_id,
                    "locked": locked,
                }
                continue

            if len(pts) < 3:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_POLY",
                        message=f"Skipped closed V2 POLY {raw_id!r} with fewer than 3 points",
                        source=clean_name,
                        record_tag="POLY",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue

            p_uuid = _alloc_unique_uuid(raw_id, "poly", used_uuids)
            poly = SCH_PrimitivePolygon(
                uuid=p_uuid,
                points=pts,
                stroke_width=width_mm,
                filled=filled,
            )
            doc._register_primitive(poly)
            sheet_meta["id_map"][p_uuid] = raw_id
            sheet_meta["poly_meta"][p_uuid] = {
                "raw_id": raw_id,
                "closed": closed,
                "style_id": style_id,
                "locked": locked,
            }
            continue

        if tag == "RECT":
            raw_id = str(rec[1]) if len(rec) > 1 else ""
            if len(rec) < 6:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_RECT",
                        message=f"Skipped malformed V2 RECT {raw_id!r}",
                        source=clean_name,
                        record_tag="RECT",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue
            x1 = _as_finite_float(rec[2])
            y1 = _as_finite_float(rec[3])
            x2 = _as_finite_float(rec[4])
            y2 = _as_finite_float(rec[5])
            if x1 is None or y1 is None or x2 is None or y2 is None:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_RECT",
                        message=f"Skipped V2 RECT {raw_id!r} with non-finite coordinates",
                        source=clean_name,
                        record_tag="RECT",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue
            x1_mm = sch_to_mm(x1)
            y1_mm = sch_y_to_mm(y1, y_down=False)
            x2_mm = sch_to_mm(x2)
            y2_mm = sch_y_to_mm(y2, y_down=False)
            w_mm = abs(x2_mm - x1_mm)
            h_mm = abs(y2_mm - y1_mm)
            if w_mm <= _DEGENERATE_LEN_TOL or h_mm <= _DEGENERATE_LEN_TOL:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_RECT",
                        message=f"Skipped zero-area V2 RECT {raw_id!r}",
                        source=clean_name,
                        record_tag="RECT",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue
            rx = _as_finite_float(rec[6]) if len(rec) > 6 else 0.0
            ry = _as_finite_float(rec[7]) if len(rec) > 7 else 0.0
            rot = _as_finite_float(rec[8]) if len(rec) > 8 else 0.0
            style_id = str(rec[9]) if len(rec) > 9 and rec[9] is not None else "st1"
            locked = _as_bool_flag(rec[10]) if len(rec) > 10 else False
            width_mm, filled = _line_style_info(style_id)

            r_uuid = _alloc_unique_uuid(raw_id, "rect", used_uuids)
            rect = SCH_PrimitiveRectangle(
                uuid=r_uuid,
                x=min(x1_mm, x2_mm),
                y=min(y1_mm, y2_mm),
                width=w_mm,
                height=h_mm,
                stroke_width=width_mm,
                filled=filled,
            )
            doc._register_primitive(rect)
            sheet_meta["id_map"][r_uuid] = raw_id
            sheet_meta["rect_meta"][r_uuid] = {
                "raw_id": raw_id,
                "rx": abs(rx) if rx is not None else 0.0,
                "ry": abs(ry) if ry is not None else 0.0,
                "rotation": rot if rot is not None else 0.0,
                "style_id": style_id,
                "locked": locked,
            }
            continue

        if tag == "CIRCLE":
            raw_id = str(rec[1]) if len(rec) > 1 else ""
            if len(rec) < 5:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_CIRCLE",
                        message=f"Skipped malformed V2 CIRCLE {raw_id!r}",
                        source=clean_name,
                        record_tag="CIRCLE",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue
            cx = _as_finite_float(rec[2])
            cy = _as_finite_float(rec[3])
            radius = _as_finite_float(rec[4])
            if cx is None or cy is None or radius is None or abs(radius) <= _DEGENERATE_LEN_TOL:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_CIRCLE",
                        message=f"Skipped degenerate V2 CIRCLE {raw_id!r} with radius={radius!r}",
                        source=clean_name,
                        record_tag="CIRCLE",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue
            style_id = str(rec[5]) if len(rec) > 5 and rec[5] is not None else "st1"
            locked = _as_bool_flag(rec[6]) if len(rec) > 6 else False
            width_mm, filled = _line_style_info(style_id)

            c_uuid = _alloc_unique_uuid(raw_id, "circ", used_uuids)
            circle = SCH_PrimitiveCircle(
                uuid=c_uuid,
                center=Point2D(x=sch_to_mm(cx), y=sch_y_to_mm(cy, y_down=False)),
                radius=sch_to_mm(abs(radius)),
                width=width_mm,
                filled=filled,
            )
            doc._register_primitive(circle)
            sheet_meta["id_map"][c_uuid] = raw_id
            sheet_meta["circle_meta"][c_uuid] = {
                "raw_id": raw_id,
                "style_id": style_id,
                "locked": locked,
            }
            continue

        if tag == "ARC":
            raw_id = str(rec[1]) if len(rec) > 1 else ""
            if len(rec) < 8:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_ARC",
                        message=f"Skipped malformed V2 ARC {raw_id!r}",
                        source=clean_name,
                        record_tag="ARC",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue
            sx = _as_finite_float(rec[2])
            sy = _as_finite_float(rec[3])
            rx = _as_finite_float(rec[4])
            ry = _as_finite_float(rec[5])
            ex = _as_finite_float(rec[6])
            ey = _as_finite_float(rec[7])
            if None in (sx, sy, rx, ry, ex, ey):
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_ARC",
                        message=f"Skipped V2 ARC {raw_id!r} with non-finite points",
                        source=clean_name,
                        record_tag="ARC",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue
            assert sx is not None and sy is not None and rx is not None and ry is not None and ex is not None and ey is not None
            p1 = Point2D(x=sch_to_mm(sx), y=sch_y_to_mm(sy, y_down=False))
            p_mid = Point2D(x=sch_to_mm(rx), y=sch_y_to_mm(ry, y_down=False))
            p2 = Point2D(x=sch_to_mm(ex), y=sch_y_to_mm(ey, y_down=False))
            solved = arc_from_three_points(p1, p_mid, p2)
            if solved is None or solved[1] <= _DEGENERATE_LEN_TOL:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_ARC",
                        message=f"Skipped degenerate or collinear V2 ARC {raw_id!r}",
                        source=clean_name,
                        record_tag="ARC",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue
            center, radius_mm, start_deg, end_deg = solved
            style_id = str(rec[8]) if len(rec) > 8 and rec[8] is not None else "st1"
            locked = _as_bool_flag(rec[9]) if len(rec) > 9 else False
            width_mm, _ = _line_style_info(style_id)

            a_uuid = _alloc_unique_uuid(raw_id, "arc", used_uuids)
            arc = SCH_PrimitiveArc(
                uuid=a_uuid,
                center=center,
                radius=radius_mm,
                start_angle=start_deg,
                end_angle=end_deg,
                width=width_mm,
            )
            doc._register_primitive(arc)
            sheet_meta["id_map"][a_uuid] = raw_id
            sheet_meta["arc_meta"][a_uuid] = {
                "raw_id": raw_id,
                "style_id": style_id,
                "locked": locked,
            }
            continue

        if tag == "TEXT":
            raw_id = str(rec[1]) if len(rec) > 1 else ""
            if len(rec) < 6:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_EMPTY_TEXT",
                        message=f"Skipped malformed V2 TEXT {raw_id!r}",
                        source=clean_name,
                        record_tag="TEXT",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue
            tx = _as_finite_float(rec[2])
            ty = _as_finite_float(rec[3])
            rot = _as_finite_float(rec[4])
            raw_text = rec[5]
            if (
                tx is None
                or ty is None
                or rot is None
                or not isinstance(raw_text, str)
                or not raw_text.strip()
            ):
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_EMPTY_TEXT",
                        message=f"Skipped empty or malformed V2 TEXT {raw_id!r}",
                        source=clean_name,
                        record_tag="TEXT",
                        record_id=raw_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(rec))
                continue
            style_id = str(rec[6]) if len(rec) > 6 and rec[6] is not None else "st2"
            locked = _as_bool_flag(rec[7]) if len(rec) > 7 else False

            t_uuid = _alloc_unique_uuid(raw_id, "txt", used_uuids)
            text_prim = SCH_PrimitiveText(
                uuid=t_uuid,
                text=raw_text,
                x=sch_to_mm(tx),
                y=sch_y_to_mm(ty, y_down=False),
                font_size=_font_size_mm(style_id),
                rotation=rot,
            )
            doc._register_primitive(text_prim)
            sheet_meta["id_map"][t_uuid] = raw_id
            sheet_meta["text_meta"][t_uuid] = {
                "raw_id": raw_id,
                "style_id": style_id,
                "locked": locked,
            }
            continue

        # Any other V2 record (OBJ, ELLIPSE, BEZIER, TABLE, etc.) -> warn and stash verbatim
        raw_id = str(rec[1]) if len(rec) > 1 else ""
        warnings.append(
            NativeConversionWarning(
                code="SCH_UNMAPPED_RECORD",
                message=f"Stashed unmapped V2 schematic record {tag!r} ({raw_id!r})",
                source=clean_name,
                record_tag=tag,
                record_id=raw_id,
            )
        )
        sheet_meta["unmapped_records"].append(copy.deepcopy(rec))

    # Pass 3: standalone / orphan ATTR records (e.g., floating NET or _NETLABEL_ labels)
    for parent_id, attr_list in attrs_by_parent.items():
        if parent_id in parent_ids_known:
            continue
        for arec in attr_list:
            akey = str(arec[3]) if len(arec) > 3 and arec[3] is not None else ""
            aval = str(arec[4]).strip() if len(arec) > 4 and arec[4] is not None else ""
            ax = _as_finite_float(arec[7]) if len(arec) > 7 else None
            ay = _as_finite_float(arec[8]) if len(arec) > 8 else None
            arot = _as_finite_float(arec[9]) if len(arec) > 9 else 0.0
            if akey in {"NET", "_NETLABEL_"} and aval and ax is not None and ay is not None:
                f_uuid = _alloc_unique_uuid(str(arec[1]), "nlab", used_uuids)
                flag = SCH_PrimitiveNetFlag(
                    uuid=f_uuid,
                    net_name=aval,
                    flag_type="NET_LABEL",
                    x=sch_to_mm(ax),
                    y=sch_y_to_mm(ay, y_down=False),
                    rotation=arot if arot is not None else 0.0,
                )
                doc._register_primitive(flag)
                sheet_meta["id_map"][f_uuid] = str(arec[1])
                sheet_meta["flag_meta"][f_uuid] = {
                    "source_kind": "attr",
                    "raw_id": str(arec[1]),
                    "raw_attr": copy.deepcopy(arec),
                }
            else:
                sheet_meta["unmapped_records"].append(copy.deepcopy(arec))

    # Pass 4: infer explicit SCH_PrimitiveJunction where >= 3 wire segments coincide
    for idx, jpt in enumerate(_infer_junction_points(doc), start=1):
        j_uuid = _alloc_unique_uuid(f"junc_{idx}", "junc", used_uuids)
        doc._register_primitive(SCH_PrimitiveJunction(uuid=j_uuid, x=jpt.x, y=jpt.y))

    return (doc, sheet_meta)


def _sync_v2_component_attrs(
    *,
    comp: SCH_PrimitiveComponent,
    comp_raw_id: str,
    meta: dict[str, Any] | None,
    alloc_id: Any,
    default_font_style: str,
) -> list[list[Any]]:
    """Build V2 ATTR records for a component, preserving raw layouts when available."""
    orig_sym_raw = str(meta.get("symbol_uuid_raw") or "") if meta else ""
    orig_dev_raw = str(meta.get("device_uuid_raw") or "") if meta else ""
    orig_fp_raw = str(meta.get("footprint_uuid_raw") or "") if meta else ""

    sym_val = (
        orig_sym_raw
        if orig_sym_raw and sanitize_uuid(orig_sym_raw, prefix="sym") == comp.symbol_uuid
        else comp.symbol_uuid
    )
    dev_val = (
        orig_dev_raw
        if orig_dev_raw and sanitize_uuid(orig_dev_raw, prefix="dev") == comp.device_uuid
        else comp.device_uuid
    )
    if comp.footprint_uuid is None:
        fp_val: str | None = None
    elif orig_fp_raw and sanitize_uuid(orig_fp_raw, prefix="fp") == comp.footprint_uuid:
        fp_val = orig_fp_raw
    else:
        fp_val = comp.footprint_uuid

    desired: dict[str, tuple[str, int]] = {
        "Symbol": (sym_val, 0),
        "Device": (dev_val, 0),
        "Designator": (comp.designator, 1),
    }
    if fp_val is not None:
        desired["Footprint"] = (fp_val, 0)
    if comp.value:
        desired["Value"] = (comp.value, 1)
    if comp.bom_exclude:
        desired["Add into BOM"] = ("no", 0)
    if comp.is_virtual:
        desired["Convert to PCB"] = ("no", 0)

    out_attrs: list[list[Any]] = []
    seen_keys: set[str] = set()
    raw_attrs = meta.get("raw_attrs", []) if meta else []

    for raw_rec in raw_attrs:
        if not isinstance(raw_rec, list) or len(raw_rec) < 5:
            continue
        cloned = copy.deepcopy(raw_rec)
        cloned[2] = comp_raw_id
        akey = str(cloned[3])
        seen_keys.add(akey)
        if akey in desired:
            cloned[4] = desired[akey][0]
        elif akey == "Value":
            cloned[4] = comp.value
        elif akey == "Add into BOM":
            cloned[4] = "no" if comp.bom_exclude else "yes"
        elif akey == "Convert to PCB":
            cloned[4] = "no" if comp.is_virtual else "yes"
        elif akey in comp.attributes and comp.attributes[akey] is not None:
            cloned[4] = str(comp.attributes[akey])
        out_attrs.append(cloned)

    comp_x_sch = _round_coord(mm_to_sch(comp.x))
    comp_y_sch = _round_coord(mm_to_sch_y(comp.y, y_down=False))

    for akey, (aval, val_vis) in desired.items():
        if akey in seen_keys:
            continue
        seen_keys.add(akey)
        ax = comp_x_sch if val_vis else None
        ay = comp_y_sch if val_vis else None
        out_attrs.append(
            ["ATTR", alloc_id(), comp_raw_id, akey, aval, 0, val_vis, ax, ay, 0, default_font_style, 0]
        )

    skip_mirror_keys = {
        mirror_key
        for native_key, mirror_key in _SYNTHETIC_ATTR_MIRROR_MAP.items()
        if native_key in seen_keys
    }
    for akey, aval in comp.attributes.items():
        if akey in seen_keys or akey in _RESERVED_EXPORT_ATTR_KEYS or akey in skip_mirror_keys:
            continue
        if aval is None:
            continue
        if isinstance(aval, (dict, list)):
            str_val = json.dumps(aval, ensure_ascii=False)
        else:
            str_val = str(aval)
        seen_keys.add(akey)
        out_attrs.append(
            ["ATTR", alloc_id(), comp_raw_id, akey, str_val, 0, 0, None, None, 0, default_font_style, 0]
        )

    return out_attrs


def export_v2_schematic_sheet(
    doc: SCH_Document,
    *,
    lib_registry: LIB_LibrariesList | None = None,
    sheet_native_meta: dict[str, Any] | None = None,
    warnings: list[NativeConversionWarning] | None = None,
) -> list[list[Any]]:
    """Export an `SCH_Document` to EasyEDA Pro V2 `.esch` JSON-array records."""
    meta = sheet_native_meta if isinstance(sheet_native_meta, dict) else {}
    warn_list = warnings if warnings is not None else []
    _ = (lib_registry, warn_list)

    used_raw_ids: set[str] = set()
    max_num = 1

    def _scan_id(val: Any) -> None:
        nonlocal max_num
        if isinstance(val, str):
            used_raw_ids.add(val)
            if val.startswith("e") and val[1:].isdigit():
                max_num = max(max_num, int(val[1:]))

    # Seed max_num from HEAD and stashed records so newly allocated IDs never collide
    raw_head = meta.get("head")
    if isinstance(raw_head, list) and len(raw_head) >= 2 and isinstance(raw_head[1], dict):
        head_max = raw_head[1].get("maxId")
        if isinstance(head_max, int) and not isinstance(head_max, bool):
            max_num = max(max_num, head_max)

    for bucket in (
        meta.get("unmapped_records", []),
        meta.get("skipped_records", []),
        meta.get("bus_entries", []),
    ):
        for rec in bucket:
            if isinstance(rec, list) and len(rec) > 1:
                _scan_id(rec[1])
    for frame_entry in meta.get("frame_records", []):
        if isinstance(frame_entry, dict):
            comp_rec = frame_entry.get("component")
            if isinstance(comp_rec, list) and len(comp_rec) > 1:
                _scan_id(comp_rec[1])
            for arec in frame_entry.get("attrs", []):
                if isinstance(arec, list) and len(arec) > 1:
                    _scan_id(arec[1])
    for raw_val in meta.get("id_map", {}).values():
        _scan_id(raw_val)

    def _alloc_id() -> str:
        nonlocal max_num
        while True:
            max_num += 1
            candidate = f"e{max_num}"
            if candidate not in used_raw_ids:
                used_raw_ids.add(candidate)
                return candidate

    # Style registries (preserve original styles and synthesize new ones as needed)
    style_records: list[list[Any]] = []
    line_style_ids: set[str] = set()
    line_style_lookup: dict[tuple[float | None, bool], str] = {}
    font_style_ids: set[str] = set()
    font_style_lookup: dict[float | None, str] = {}
    style_counter = 0

    for ls in meta.get("v2_linestyles", []):
        if isinstance(ls, list) and len(ls) >= 2:
            sid = str(ls[1])
            line_style_ids.add(sid)
            style_records.append(copy.deepcopy(ls))
            if sid.startswith("st") and sid[2:].isdigit():
                style_counter = max(style_counter, int(sid[2:]))
            sw = _as_finite_float(ls[5]) if len(ls) > 5 else None
            fc = ls[4] if len(ls) > 4 else None
            fst = ls[6] if len(ls) > 6 else None
            line_style_lookup.setdefault(
                (_round_coord(sw) if sw is not None else None, _is_filled_style(fc, fst)),
                sid,
            )

    for fs in meta.get("v2_fontstyles", []):
        if isinstance(fs, list) and len(fs) >= 2:
            sid = str(fs[1])
            font_style_ids.add(sid)
            style_records.append(copy.deepcopy(fs))
            if sid.startswith("st") and sid[2:].isdigit():
                style_counter = max(style_counter, int(sid[2:]))
            fsize = _as_finite_float(fs[5]) if len(fs) > 5 else None
            font_style_lookup.setdefault(
                _round_coord(fsize) if fsize is not None else None,
                sid,
            )

    def _alloc_style_id() -> str:
        nonlocal style_counter
        while True:
            style_counter += 1
            cand = f"st{style_counter}"
            if cand not in line_style_ids and cand not in font_style_ids:
                return cand

    if not line_style_ids:
        default_line_style = _alloc_style_id()
        line_style_ids.add(default_line_style)
        line_style_lookup[(None, False)] = default_line_style
        style_records.append(["LINESTYLE", default_line_style, None, None, None, None])
    else:
        default_line_style = next(iter(line_style_ids))

    if not font_style_ids:
        default_font_style = _alloc_style_id()
        font_style_ids.add(default_font_style)
        font_style_lookup[None] = default_font_style
        style_records.append(
            ["FONTSTYLE", default_font_style, None, None, None, None, None, None, None, None, 0, 0]
        )
    else:
        default_font_style = next(iter(font_style_ids))

    def _get_or_create_line_style(
        preferred_id: str | None,
        width_mm: float,
        filled: bool,
    ) -> str:
        if preferred_id and preferred_id in line_style_ids:
            # Verify existing style matches fill & width closely enough
            for ls in style_records:
                if ls[0] == "LINESTYLE" and str(ls[1]) == preferred_id:
                    sw = _as_finite_float(ls[5]) if len(ls) > 5 else None
                    cur_w = sch_to_mm(sw) if sw is not None and sw > 0.0 else _DEFAULT_STROKE_WIDTH_MM
                    cur_filled = _is_filled_style(
                        ls[4] if len(ls) > 4 else None,
                        ls[6] if len(ls) > 6 else None,
                    )
                    if cur_filled == filled and abs(cur_w - width_mm) <= 1e-4:
                        return preferred_id
                    break
        key_w = (
            None
            if abs(width_mm - _DEFAULT_STROKE_WIDTH_MM) <= 1e-4
            else _round_coord(mm_to_sch(width_mm))
        )
        key = (key_w, filled)
        if key in line_style_lookup:
            return line_style_lookup[key]
        sid = _alloc_style_id()
        line_style_ids.add(sid)
        line_style_lookup[key] = sid
        fill_color = "#000000" if filled else None
        fill_style = "SOLID" if filled else None
        style_records.append(["LINESTYLE", sid, None, None, fill_color, key_w, fill_style])
        return sid

    def _get_or_create_font_style(preferred_id: str | None, font_size_mm: float) -> str:
        if preferred_id and preferred_id in font_style_ids:
            for fs in style_records:
                if fs[0] == "FONTSTYLE" and str(fs[1]) == preferred_id:
                    fsize = _as_finite_float(fs[5]) if len(fs) > 5 else None
                    cur_fs = sch_to_mm(fsize) if fsize is not None and fsize > 0.0 else _DEFAULT_FONT_SIZE_MM
                    if abs(cur_fs - font_size_mm) <= 1e-4:
                        return preferred_id
                    break
        key_fs = (
            None
            if abs(font_size_mm - _DEFAULT_FONT_SIZE_MM) <= 1e-4
            else _round_coord(mm_to_sch(font_size_mm))
        )
        if key_fs in font_style_lookup:
            return font_style_lookup[key_fs]
        sid = _alloc_style_id()
        font_style_ids.add(sid)
        font_style_lookup[key_fs] = sid
        style_records.append(
            ["FONTSTYLE", sid, None, None, None, key_fs, None, None, None, None, 0, 0]
        )
        return sid

    body_records: list[list[Any]] = []
    junctions = [
        Point2D(x=p.x, y=p.y)
        for p in doc.list_primitives("junction")
        if isinstance(p, SCH_PrimitiveJunction)
    ]

    # 1. Restore sheet frames verbatim
    for frame_entry in meta.get("frame_records", []):
        if not isinstance(frame_entry, dict):
            continue
        comp_rec = frame_entry.get("component")
        if isinstance(comp_rec, list):
            body_records.append(copy.deepcopy(comp_rec))
        for arec in frame_entry.get("attrs", []):
            if isinstance(arec, list):
                body_records.append(copy.deepcopy(arec))

    # 2. Export components
    comp_meta_map: dict[str, Any] = meta.get("component_meta", {})
    for prim in doc.list_primitives("component"):
        assert isinstance(prim, SCH_PrimitiveComponent)
        cmeta = comp_meta_map.get(prim.uuid)
        raw_id = str(cmeta["raw_id"]) if isinstance(cmeta, dict) and cmeta.get("raw_id") else _alloc_id()
        part_name = (
            str(cmeta.get("part_name", ""))
            if isinstance(cmeta, dict)
            else str(prim.attributes.get("_native_part_name", f"{prim.name}.1"))
        )
        locked = 1 if (isinstance(cmeta, dict) and cmeta.get("locked")) else 0
        custom_attrs = (
            copy.deepcopy(cmeta.get("custom_attrs", {}))
            if isinstance(cmeta, dict) and isinstance(cmeta.get("custom_attrs"), dict)
            else {}
        )
        body_records.append(
            [
                "COMPONENT",
                raw_id,
                part_name,
                _round_coord(mm_to_sch(prim.x)),
                _round_coord(mm_to_sch_y(prim.y, y_down=False)),
                _round_coord(prim.rotation),
                1 if prim.mirrored else 0,
                custom_attrs,
                locked,
            ]
        )
        body_records.extend(
            _sync_v2_component_attrs(
                comp=prim,
                comp_raw_id=raw_id,
                meta=cmeta if isinstance(cmeta, dict) else None,
                alloc_id=_alloc_id,
                default_font_style=default_font_style,
            )
        )

    # 3. Export net flags (POWER / GND as COMPONENT, NET_LABEL as floating ATTR)
    flag_meta_map: dict[str, Any] = meta.get("flag_meta", {})
    for prim in doc.list_primitives("net_flag"):
        assert isinstance(prim, SCH_PrimitiveNetFlag)
        fmeta = flag_meta_map.get(prim.uuid)
        if prim.flag_type == "NET_LABEL" and not (
            isinstance(fmeta, dict) and fmeta.get("source_kind") == "component"
        ):
            if isinstance(fmeta, dict) and isinstance(fmeta.get("raw_attr"), list):
                arec = copy.deepcopy(fmeta["raw_attr"])
                arec[4] = prim.net_name
                if len(arec) > 7:
                    arec[7] = _round_coord(mm_to_sch(prim.x))
                if len(arec) > 8:
                    arec[8] = _round_coord(mm_to_sch_y(prim.y, y_down=False))
                if len(arec) > 9:
                    arec[9] = _round_coord(prim.rotation)
                body_records.append(arec)
            else:
                body_records.append(
                    [
                        "ATTR",
                        _alloc_id(),
                        "",
                        "_NETLABEL_",
                        prim.net_name,
                        0,
                        1,
                        _round_coord(mm_to_sch(prim.x)),
                        _round_coord(mm_to_sch_y(prim.y, y_down=False)),
                        _round_coord(prim.rotation),
                        default_font_style,
                        0,
                    ]
                )
            continue

        raw_id = str(fmeta["raw_id"]) if isinstance(fmeta, dict) and fmeta.get("raw_id") else _alloc_id()
        mirrored = bool(fmeta.get("mirrored", False)) if isinstance(fmeta, dict) else False
        locked = 1 if (isinstance(fmeta, dict) and fmeta.get("locked")) else 0
        part_name = str(fmeta.get("part_name", "")) if isinstance(fmeta, dict) else ""
        custom_attrs = (
            copy.deepcopy(fmeta.get("custom_attrs", {}))
            if isinstance(fmeta, dict) and isinstance(fmeta.get("custom_attrs"), dict)
            else {}
        )
        cx_mm, cy_mm = prim.x, prim.y
        if isinstance(fmeta, dict) and isinstance(fmeta.get("pin_offset_mm"), list) and len(fmeta["pin_offset_mm"]) == 2:
            ox, oy = float(fmeta["pin_offset_mm"][0]), float(fmeta["pin_offset_mm"][1])
            if abs(ox) > 1e-9 or abs(oy) > 1e-9:
                rot_off = rotate_point(
                    Point2D(x=ox, y=oy),
                    Point2D(x=0.0, y=0.0),
                    prim.rotation,
                    mirrored=mirrored,
                )
                cx_mm -= rot_off.x
                cy_mm -= rot_off.y

        body_records.append(
            [
                "COMPONENT",
                raw_id,
                part_name,
                _round_coord(mm_to_sch(cx_mm)),
                _round_coord(mm_to_sch_y(cy_mm, y_down=False)),
                _round_coord(prim.rotation),
                1 if mirrored else 0,
                custom_attrs,
                locked,
            ]
        )
        if isinstance(fmeta, dict) and isinstance(fmeta.get("raw_attrs"), list) and fmeta["raw_attrs"]:
            saw_global = False
            saw_name = False
            for raw_arec in fmeta["raw_attrs"]:
                if not isinstance(raw_arec, list) or len(raw_arec) < 5:
                    continue
                cloned = copy.deepcopy(raw_arec)
                cloned[2] = raw_id
                if cloned[3] == "Global Net Name":
                    cloned[4] = prim.net_name
                    saw_global = True
                elif cloned[3] == "Name":
                    cloned[4] = prim.net_name
                    saw_name = True
                body_records.append(cloned)
            if not saw_global and not saw_name:
                body_records.append(
                    [
                        "ATTR",
                        _alloc_id(),
                        raw_id,
                        "Global Net Name",
                        prim.net_name,
                        0,
                        1,
                        _round_coord(mm_to_sch(cx_mm)),
                        _round_coord(mm_to_sch_y(cy_mm, y_down=False)),
                        0,
                        default_font_style,
                        0,
                    ]
                )
        else:
            body_records.append(
                [
                    "ATTR",
                    _alloc_id(),
                    raw_id,
                    "Global Net Name",
                    prim.net_name,
                    0,
                    1,
                    _round_coord(mm_to_sch(cx_mm)),
                    _round_coord(mm_to_sch_y(cy_mm, y_down=False)),
                    0,
                    default_font_style,
                    0,
                ]
            )
            body_records.append(
                [
                    "ATTR",
                    _alloc_id(),
                    raw_id,
                    "Name",
                    prim.net_name,
                    0,
                    0,
                    None,
                    None,
                    0,
                    default_font_style,
                    0,
                ]
            )

    # 4. Export net ports
    port_meta_map: dict[str, Any] = meta.get("port_meta", {})
    for prim in doc.list_primitives("net_port"):
        assert isinstance(prim, SCH_PrimitiveNetPort)
        pmeta = port_meta_map.get(prim.uuid)
        raw_id = str(pmeta["raw_id"]) if isinstance(pmeta, dict) and pmeta.get("raw_id") else _alloc_id()
        rotation = float(pmeta.get("rotation", 0.0)) if isinstance(pmeta, dict) else 0.0
        mirrored = bool(pmeta.get("mirrored", False)) if isinstance(pmeta, dict) else False
        locked = 1 if (isinstance(pmeta, dict) and pmeta.get("locked")) else 0
        part_name = str(pmeta.get("part_name", "")) if isinstance(pmeta, dict) else ""
        custom_attrs = (
            copy.deepcopy(pmeta.get("custom_attrs", {}))
            if isinstance(pmeta, dict) and isinstance(pmeta.get("custom_attrs"), dict)
            else {}
        )
        cx_mm, cy_mm = prim.x, prim.y
        if isinstance(pmeta, dict) and isinstance(pmeta.get("pin_offset_mm"), list) and len(pmeta["pin_offset_mm"]) == 2:
            ox, oy = float(pmeta["pin_offset_mm"][0]), float(pmeta["pin_offset_mm"][1])
            if abs(ox) > 1e-9 or abs(oy) > 1e-9:
                rot_off = rotate_point(
                    Point2D(x=ox, y=oy),
                    Point2D(x=0.0, y=0.0),
                    rotation,
                    mirrored=mirrored,
                )
                cx_mm -= rot_off.x
                cy_mm -= rot_off.y

        body_records.append(
            [
                "COMPONENT",
                raw_id,
                part_name,
                _round_coord(mm_to_sch(cx_mm)),
                _round_coord(mm_to_sch_y(cy_mm, y_down=False)),
                _round_coord(rotation),
                1 if mirrored else 0,
                custom_attrs,
                locked,
            ]
        )
        if isinstance(pmeta, dict) and isinstance(pmeta.get("raw_attrs"), list) and pmeta["raw_attrs"]:
            saw_name = False
            for raw_arec in pmeta["raw_attrs"]:
                if not isinstance(raw_arec, list) or len(raw_arec) < 5:
                    continue
                cloned = copy.deepcopy(raw_arec)
                cloned[2] = raw_id
                if cloned[3] == "Name":
                    cloned[4] = prim.net_name
                    saw_name = True
                elif cloned[3] == "Direction":
                    cloned[4] = prim.direction
                body_records.append(cloned)
            if not saw_name:
                body_records.append(
                    [
                        "ATTR",
                        _alloc_id(),
                        raw_id,
                        "Name",
                        prim.net_name,
                        0,
                        1,
                        _round_coord(mm_to_sch(cx_mm)),
                        _round_coord(mm_to_sch_y(cy_mm, y_down=False)),
                        0,
                        default_font_style,
                        0,
                    ]
                )
        else:
            body_records.append(
                [
                    "ATTR",
                    _alloc_id(),
                    raw_id,
                    "Name",
                    prim.net_name,
                    0,
                    1,
                    _round_coord(mm_to_sch(cx_mm)),
                    _round_coord(mm_to_sch_y(cy_mm, y_down=False)),
                    0,
                    default_font_style,
                    0,
                ]
            )
            body_records.append(
                [
                    "ATTR",
                    _alloc_id(),
                    raw_id,
                    "Direction",
                    prim.direction,
                    0,
                    0,
                    None,
                    None,
                    0,
                    default_font_style,
                    0,
                ]
            )

    # 5. Export wires (regrouping split branches from same original wire group when net matches)
    wire_meta_map: dict[str, Any] = meta.get("wire_meta", {})
    wire_groups_order: list[str] = []
    wire_groups: dict[str, dict[str, Any]] = {}
    for prim in doc.list_primitives("wire"):
        assert isinstance(prim, SCH_PrimitiveWire)
        wmeta = wire_meta_map.get(prim.uuid)
        raw_segs = [
            (prim.points[idx], prim.points[idx + 1]) for idx in range(len(prim.points) - 1)
        ]
        split_segs = _split_segments_at_junctions(raw_segs, junctions)

        if isinstance(wmeta, dict) and wmeta.get("group_id"):
            gid = str(wmeta["group_id"])
            existing = wire_groups.get(gid)
            if existing is not None and existing["net_name"] == prim.net_name:
                existing["segments"].extend(split_segs)
                if not existing["raw_attrs"] and wmeta.get("raw_attrs"):
                    existing["raw_attrs"] = copy.deepcopy(wmeta["raw_attrs"])
                continue
            if existing is not None:
                gid = _alloc_id()
            wire_groups_order.append(gid)
            wire_groups[gid] = {
                "raw_id": gid,
                "segments": list(split_segs),
                "net_name": prim.net_name,
                "style_id": str(wmeta.get("style_id") or default_line_style),
                "locked": 1 if wmeta.get("locked") else 0,
                "raw_attrs": copy.deepcopy(wmeta.get("raw_attrs", [])),
            }
        else:
            gid = _alloc_id()
            wire_groups_order.append(gid)
            wire_groups[gid] = {
                "raw_id": gid,
                "segments": list(split_segs),
                "net_name": prim.net_name,
                "style_id": default_line_style,
                "locked": 0,
                "raw_attrs": [],
            }

    for gid in wire_groups_order:
        grp = wire_groups[gid]
        seg_arrays = [
            [
                _round_coord(mm_to_sch(a.x)),
                _round_coord(mm_to_sch_y(a.y, y_down=False)),
                _round_coord(mm_to_sch(b.x)),
                _round_coord(mm_to_sch_y(b.y, y_down=False)),
            ]
            for a, b in grp["segments"]
        ]
        if not seg_arrays:
            continue
        style_id = grp["style_id"] if grp["style_id"] in line_style_ids else default_line_style
        body_records.append(["WIRE", grp["raw_id"], seg_arrays, style_id, grp["locked"]])

        if grp["raw_attrs"]:
            updated_net = False
            for raw_arec in grp["raw_attrs"]:
                if not isinstance(raw_arec, list) or len(raw_arec) < 5:
                    continue
                if raw_arec[3] == "NET":
                    if grp["net_name"] is None:
                        continue
                    cloned = copy.deepcopy(raw_arec)
                    cloned[2] = grp["raw_id"]
                    cloned[4] = grp["net_name"]
                    body_records.append(cloned)
                    updated_net = True
                else:
                    cloned = copy.deepcopy(raw_arec)
                    cloned[2] = grp["raw_id"]
                    body_records.append(cloned)
            if grp["net_name"] and not updated_net:
                p0 = grp["segments"][0][0]
                body_records.append(
                    [
                        "ATTR",
                        _alloc_id(),
                        grp["raw_id"],
                        "NET",
                        grp["net_name"],
                        0,
                        1,
                        _round_coord(mm_to_sch(p0.x)),
                        _round_coord(mm_to_sch_y(p0.y, y_down=False)),
                        0,
                        default_font_style,
                        0,
                    ]
                )
        elif grp["net_name"]:
            p0 = grp["segments"][0][0]
            body_records.append(
                [
                    "ATTR",
                    _alloc_id(),
                    grp["raw_id"],
                    "NET",
                    grp["net_name"],
                    0,
                    1,
                    _round_coord(mm_to_sch(p0.x)),
                    _round_coord(mm_to_sch_y(p0.y, y_down=False)),
                    0,
                    default_font_style,
                    0,
                ]
            )

    # 6. Export buses + preserved BUSENTRY records
    bus_meta_map: dict[str, Any] = meta.get("bus_meta", {})
    bus_groups_order: list[str] = []
    bus_groups: dict[str, dict[str, Any]] = {}
    for prim in doc.list_primitives("bus"):
        assert isinstance(prim, SCH_PrimitiveBus)
        bmeta = bus_meta_map.get(prim.uuid)
        raw_segs = [
            (prim.points[idx], prim.points[idx + 1]) for idx in range(len(prim.points) - 1)
        ]
        if isinstance(bmeta, dict) and bmeta.get("group_id"):
            gid = str(bmeta["group_id"])
            existing = bus_groups.get(gid)
            if existing is not None and existing["bus_name"] == prim.bus_name:
                existing["segments"].extend(raw_segs)
                continue
            if existing is not None:
                gid = _alloc_id()
            bus_groups_order.append(gid)
            bus_groups[gid] = {
                "raw_id": gid,
                "segments": list(raw_segs),
                "bus_name": prim.bus_name,
                "style_id": str(bmeta.get("style_id") or default_line_style),
                "locked": 1 if bmeta.get("locked") else 0,
                "raw_attrs": copy.deepcopy(bmeta.get("raw_attrs", [])),
            }
        else:
            gid = _alloc_id()
            bus_groups_order.append(gid)
            bus_groups[gid] = {
                "raw_id": gid,
                "segments": list(raw_segs),
                "bus_name": prim.bus_name,
                "style_id": default_line_style,
                "locked": 0,
                "raw_attrs": [],
            }

    for gid in bus_groups_order:
        grp = bus_groups[gid]
        seg_arrays = [
            [
                _round_coord(mm_to_sch(a.x)),
                _round_coord(mm_to_sch_y(a.y, y_down=False)),
                _round_coord(mm_to_sch(b.x)),
                _round_coord(mm_to_sch_y(b.y, y_down=False)),
            ]
            for a, b in grp["segments"]
        ]
        if not seg_arrays:
            continue
        style_id = grp["style_id"] if grp["style_id"] in line_style_ids else default_line_style
        body_records.append(["BUS", grp["raw_id"], seg_arrays, style_id, grp["locked"]])
        if grp["raw_attrs"]:
            saw_net = False
            for raw_arec in grp["raw_attrs"]:
                if not isinstance(raw_arec, list) or len(raw_arec) < 5:
                    continue
                cloned = copy.deepcopy(raw_arec)
                cloned[2] = grp["raw_id"]
                if cloned[3] == "NET":
                    cloned[4] = grp["bus_name"]
                    saw_net = True
                body_records.append(cloned)
            if not saw_net:
                p0 = grp["segments"][0][0]
                body_records.append(
                    [
                        "ATTR",
                        _alloc_id(),
                        grp["raw_id"],
                        "NET",
                        grp["bus_name"],
                        0,
                        1,
                        _round_coord(mm_to_sch(p0.x)),
                        _round_coord(mm_to_sch_y(p0.y, y_down=False)),
                        0,
                        default_font_style,
                        0,
                    ]
                )
        else:
            p0 = grp["segments"][0][0]
            body_records.append(
                [
                    "ATTR",
                    _alloc_id(),
                    grp["raw_id"],
                    "NET",
                    grp["bus_name"],
                    0,
                    1,
                    _round_coord(mm_to_sch(p0.x)),
                    _round_coord(mm_to_sch_y(p0.y, y_down=False)),
                    0,
                    default_font_style,
                    0,
                ]
            )

    for be in meta.get("bus_entries", []):
        if isinstance(be, list):
            body_records.append(copy.deepcopy(be))

    # 7. Export graphic lines, polygons, rectangles, circles, arcs, texts
    poly_meta_map: dict[str, Any] = meta.get("poly_meta", {})
    for prim in doc.list_primitives("line"):
        assert isinstance(prim, SCH_PrimitiveLine)
        lmeta = poly_meta_map.get(prim.uuid)
        raw_id = str(lmeta["raw_id"]) if isinstance(lmeta, dict) and lmeta.get("raw_id") else _alloc_id()
        pref_style = str(lmeta.get("style_id")) if isinstance(lmeta, dict) and lmeta.get("style_id") else None
        locked = 1 if (isinstance(lmeta, dict) and lmeta.get("locked")) else 0
        style_id = _get_or_create_line_style(pref_style, prim.width, False)
        body_records.append(
            [
                "POLY",
                raw_id,
                [
                    _round_coord(mm_to_sch(prim.start.x)),
                    _round_coord(mm_to_sch_y(prim.start.y, y_down=False)),
                    _round_coord(mm_to_sch(prim.end.x)),
                    _round_coord(mm_to_sch_y(prim.end.y, y_down=False)),
                ],
                False,
                style_id,
                locked,
            ]
        )

    for prim in doc.list_primitives("polygon"):
        assert isinstance(prim, SCH_PrimitivePolygon)
        pmeta = poly_meta_map.get(prim.uuid)
        raw_id = str(pmeta["raw_id"]) if isinstance(pmeta, dict) and pmeta.get("raw_id") else _alloc_id()
        pref_style = str(pmeta.get("style_id")) if isinstance(pmeta, dict) and pmeta.get("style_id") else None
        closed = bool(pmeta.get("closed", True)) if isinstance(pmeta, dict) else True
        locked = 1 if (isinstance(pmeta, dict) and pmeta.get("locked")) else 0
        style_id = _get_or_create_line_style(pref_style, prim.stroke_width, prim.filled)
        flat_pts: list[float] = []
        for pt in prim.points:
            flat_pts.append(_round_coord(mm_to_sch(pt.x)))
            flat_pts.append(_round_coord(mm_to_sch_y(pt.y, y_down=False)))
        body_records.append(["POLY", raw_id, flat_pts, closed, style_id, locked])

    rect_meta_map: dict[str, Any] = meta.get("rect_meta", {})
    for prim in doc.list_primitives("rectangle"):
        assert isinstance(prim, SCH_PrimitiveRectangle)
        rmeta = rect_meta_map.get(prim.uuid)
        raw_id = str(rmeta["raw_id"]) if isinstance(rmeta, dict) and rmeta.get("raw_id") else _alloc_id()
        pref_style = str(rmeta.get("style_id")) if isinstance(rmeta, dict) and rmeta.get("style_id") else None
        rx = float(rmeta.get("rx", 0.0)) if isinstance(rmeta, dict) else 0.0
        ry = float(rmeta.get("ry", 0.0)) if isinstance(rmeta, dict) else 0.0
        rot = float(rmeta.get("rotation", 0.0)) if isinstance(rmeta, dict) else 0.0
        locked = 1 if (isinstance(rmeta, dict) and rmeta.get("locked")) else 0
        style_id = _get_or_create_line_style(pref_style, prim.stroke_width, prim.filled)
        body_records.append(
            [
                "RECT",
                raw_id,
                _round_coord(mm_to_sch(prim.x)),
                _round_coord(mm_to_sch_y(prim.y, y_down=False)),
                _round_coord(mm_to_sch(prim.x + prim.width)),
                _round_coord(mm_to_sch_y(prim.y + prim.height, y_down=False)),
                _round_coord(rx),
                _round_coord(ry),
                _round_coord(rot),
                style_id,
                locked,
            ]
        )

    circle_meta_map: dict[str, Any] = meta.get("circle_meta", {})
    for prim in doc.list_primitives("circle"):
        assert isinstance(prim, SCH_PrimitiveCircle)
        cmeta = circle_meta_map.get(prim.uuid)
        raw_id = str(cmeta["raw_id"]) if isinstance(cmeta, dict) and cmeta.get("raw_id") else _alloc_id()
        pref_style = str(cmeta.get("style_id")) if isinstance(cmeta, dict) and cmeta.get("style_id") else None
        locked = 1 if (isinstance(cmeta, dict) and cmeta.get("locked")) else 0
        style_id = _get_or_create_line_style(pref_style, prim.width, prim.filled)
        body_records.append(
            [
                "CIRCLE",
                raw_id,
                _round_coord(mm_to_sch(prim.center.x)),
                _round_coord(mm_to_sch_y(prim.center.y, y_down=False)),
                _round_coord(mm_to_sch(prim.radius)),
                style_id,
                locked,
            ]
        )

    arc_meta_map: dict[str, Any] = meta.get("arc_meta", {})
    for prim in doc.list_primitives("arc"):
        assert isinstance(prim, SCH_PrimitiveArc)
        ameta = arc_meta_map.get(prim.uuid)
        raw_id = str(ameta["raw_id"]) if isinstance(ameta, dict) and ameta.get("raw_id") else _alloc_id()
        pref_style = str(ameta.get("style_id")) if isinstance(ameta, dict) and ameta.get("style_id") else None
        locked = 1 if (isinstance(ameta, dict) and ameta.get("locked")) else 0
        style_id = _get_or_create_line_style(pref_style, prim.width, False)
        p1, p_mid, p2 = _arc_to_three_points_mm(prim)
        body_records.append(
            [
                "ARC",
                raw_id,
                _round_coord(mm_to_sch(p1.x)),
                _round_coord(mm_to_sch_y(p1.y, y_down=False)),
                _round_coord(mm_to_sch(p_mid.x)),
                _round_coord(mm_to_sch_y(p_mid.y, y_down=False)),
                _round_coord(mm_to_sch(p2.x)),
                _round_coord(mm_to_sch_y(p2.y, y_down=False)),
                style_id,
                locked,
            ]
        )

    text_meta_map: dict[str, Any] = meta.get("text_meta", {})
    for prim in doc.list_primitives("text"):
        assert isinstance(prim, SCH_PrimitiveText)
        tmeta = text_meta_map.get(prim.uuid)
        raw_id = str(tmeta["raw_id"]) if isinstance(tmeta, dict) and tmeta.get("raw_id") else _alloc_id()
        pref_style = str(tmeta.get("style_id")) if isinstance(tmeta, dict) and tmeta.get("style_id") else None
        locked = 1 if (isinstance(tmeta, dict) and tmeta.get("locked")) else 0
        style_id = _get_or_create_font_style(pref_style, prim.font_size)
        body_records.append(
            [
                "TEXT",
                raw_id,
                _round_coord(mm_to_sch(prim.x)),
                _round_coord(mm_to_sch_y(prim.y, y_down=False)),
                _round_coord(prim.rotation),
                prim.text,
                style_id,
                locked,
            ]
        )

    # 8. Restore unmapped & skipped V2 records verbatim
    for rec in meta.get("unmapped_records", []):
        if isinstance(rec, list):
            body_records.append(copy.deepcopy(rec))
    for rec in meta.get("skipped_records", []):
        if isinstance(rec, list):
            body_records.append(copy.deepcopy(rec))

    # Assemble header + styles + body
    doctype_rec = (
        copy.deepcopy(meta["doctype"])
        if isinstance(meta.get("doctype"), list)
        else ["DOCTYPE", "SCH", "1.1"]
    )
    if isinstance(raw_head, list) and len(raw_head) >= 2 and isinstance(raw_head[1], dict):
        head_payload = copy.deepcopy(raw_head[1])
        head_payload["maxId"] = max(int(head_payload.get("maxId", 0)), max_num)
        head_rec = ["HEAD", head_payload]
    else:
        head_rec = [
            "HEAD",
            {"originX": 0, "originY": 0, "version": _DEFAULT_V2_VERSION, "maxId": max_num},
        ]

    return [doctype_rec, head_rec, *style_records, *body_records]


# ---------------------------------------------------------------------------
# Public V3 Schematic Sheet Import / Export (.epro2 *.epru & .eprj3 *.esch2)
# ---------------------------------------------------------------------------


def _iter_v3_records(v3_doc: dict[str, Any]) -> list[tuple[str, str, dict[str, Any], dict[str, Any]]]:
    """Normalize records from a parsed V3 document dict into (type, id, payload, raw_entry) tuples."""
    normalized: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    if isinstance(v3_doc.get("ordered_records"), list):
        for entry in v3_doc["ordered_records"]:
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get("outer"), dict):
                outer = entry["outer"]
                rec_type = str(outer.get("type") or "")
                rec_id = str(outer.get("id") or "")
                payload = entry.get("inner") if isinstance(entry.get("inner"), dict) else {}
            else:
                rec_type = str(entry.get("type") or "")
                rec_id = str(entry.get("id") or "")
                if isinstance(entry.get("data"), dict):
                    payload = entry["data"]
                elif isinstance(entry.get("inner"), dict):
                    payload = entry["inner"]
                elif isinstance(entry.get("payload"), dict):
                    payload = entry["payload"]
                else:
                    payload = {
                        k: v
                        for k, v in entry.items()
                        if k not in {"type", "id", "ticket", "client"}
                    }
            if not rec_type:
                continue
            normalized.append((rec_type, rec_id, payload, entry))
        return normalized

    records_map = v3_doc.get("records")
    if isinstance(records_map, dict):
        for idx, (key, val) in enumerate(records_map.items(), start=1):
            if isinstance(key, tuple) and len(key) == 2:
                rec_type, rec_id = str(key[0]), str(key[1])
                payload = val if isinstance(val, dict) else {}
                raw_entry = {"type": rec_type, "id": rec_id, "ticket": idx, "data": payload}
                if rec_type:
                    normalized.append((rec_type, rec_id, payload, raw_entry))
            elif isinstance(val, dict):
                rec_type = str(val.get("type") or "")
                rec_id = str(val.get("id") or "")
                payload = val.get("data") if isinstance(val.get("data"), dict) else val
                if rec_type:
                    normalized.append((rec_type, rec_id, payload, val))
    return normalized


def _effective_v3_y_down(payload: dict[str, Any], default_y_down: bool) -> bool:
    axis_dir = payload.get("yAxisDirection")
    if axis_dir == "up":
        return False
    if axis_dir == "down":
        return True
    return default_y_down


def import_v3_schematic_sheet(
    v3_doc: dict[str, Any],
    *,
    doc_uuid: str,
    name: str,
    sheet_number: int,
    lib_registry: LIB_LibrariesList,
    y_down: bool = True,
    warnings: list[NativeConversionWarning],
) -> tuple[SCH_Document, dict[str, Any]]:
    """Import an EasyEDA Pro V3 `SCH_PAGE` parsed document dict into `SCH_Document` + metadata."""
    clean_doc_uuid = sanitize_uuid(doc_uuid, prefix="sch")
    clean_name = name.strip() if isinstance(name, str) and name.strip() else f"Sheet{sheet_number}"
    doc = SCH_Document(doc_uuid=clean_doc_uuid, name=clean_name, sheet_number=sheet_number)
    sheet_meta = _create_empty_sheet_meta("v3")
    sheet_meta["v3_doc_head"] = copy.deepcopy(v3_doc.get("doc_head"))
    sheet_meta["v3_y_down"] = bool(y_down)
    used_uuids: set[str] = set()

    parsed_entries = _iter_v3_records(v3_doc)
    attrs_by_parent: dict[str, list[tuple[str, dict[str, Any], dict[str, Any]]]] = {}
    lines_by_group: dict[str, list[tuple[str, dict[str, Any], dict[str, Any]]]] = {}
    wire_ids: set[str] = set()
    bus_ids: set[str] = set()
    comp_ids: set[str] = set()

    # Pass 1: index META, CANVAS, ATTR, LINE, and group container IDs
    for rec_type, rec_id, payload, raw_entry in parsed_entries:
        if rec_type == "META":
            sheet_meta["v3_meta"] = copy.deepcopy(raw_entry)
        elif rec_type == "CANVAS":
            sheet_meta["v3_canvas"] = copy.deepcopy(raw_entry)
        elif rec_type == "ATTR":
            parent_id = str(payload.get("parentId") or "")
            attrs_by_parent.setdefault(parent_id, []).append((rec_id, payload, raw_entry))
        elif rec_type == "LINE":
            grp_id = str(payload.get("lineGroup") or "")
            lines_by_group.setdefault(grp_id, []).append((rec_id, payload, raw_entry))
        elif rec_type == "WIRE":
            wire_ids.add(rec_id)
        elif rec_type == "BUS":
            bus_ids.add(rec_id)
        elif rec_type == "COMPONENT":
            comp_ids.add(rec_id)

    known_parent_ids = wire_ids | bus_ids | comp_ids

    def _v3_line_style(payload: dict[str, Any]) -> tuple[float, bool]:
        sw = _as_finite_float(payload.get("strokeWidth"))
        width_mm = sch_to_mm(sw) if sw is not None and sw > 0.0 else _DEFAULT_STROKE_WIDTH_MM
        filled = _is_filled_style(payload.get("fillColor"), payload.get("fillStyle"))
        return (width_mm, filled)

    def _v3_font_size(payload: dict[str, Any]) -> float:
        fsize = _as_finite_float(payload.get("fontSize"))
        return sch_to_mm(fsize) if fsize is not None and fsize > 0.0 else _DEFAULT_FONT_SIZE_MM

    # Pass 2: import all V3 primitives
    for rec_type, rec_id, payload, raw_entry in parsed_entries:
        if rec_type in {"META", "CANVAS", "ATTR", "LINE"}:
            continue

        rec_y_down = _effective_v3_y_down(payload, y_down)

        if rec_type == "COMPONENT":
            rx = _as_finite_float(payload.get("x"))
            ry = _as_finite_float(payload.get("y"))
            rot = _as_finite_float(payload.get("rotation", 0.0))
            if rx is None or ry is None or rot is None:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_MALFORMED_COMPONENT",
                        message=f"Skipped V3 COMPONENT {rec_id!r} with non-finite coordinates",
                        source=clean_name,
                        record_tag="COMPONENT",
                        record_id=rec_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(raw_entry))
                continue

            part_name = str(payload.get("partId") or "")
            mirrored = _as_bool_flag(payload.get("isMirror", False))
            locked = _as_bool_flag(payload.get("locked", False))
            custom_attrs = dict(payload["attrs"]) if isinstance(payload.get("attrs"), dict) else {}

            attr_tuples = attrs_by_parent.get(rec_id, [])
            attr_dict: dict[str, str] = {}
            raw_attr_records: list[dict[str, Any]] = []
            for _, apayload, araw in attr_tuples:
                akey = str(apayload.get("key") or "")
                aval = "" if apayload.get("value") is None else str(apayload.get("value"))
                if akey:
                    attr_dict[akey] = aval
                raw_attr_records.append(araw)

            _register_classified_component(
                doc=doc,
                raw_id=rec_id,
                part_name=part_name,
                x_mm=sch_to_mm(rx),
                y_mm=sch_y_to_mm(ry, y_down=rec_y_down),
                rotation=rot,
                mirrored=mirrored,
                locked=locked,
                custom_attrs=custom_attrs,
                attrs=attr_dict,
                raw_comp_record=raw_entry,
                raw_attr_records=raw_attr_records,
                lib_registry=lib_registry,
                symbol_types=None,
                used_uuids=used_uuids,
                sheet_meta=sheet_meta,
                warnings=warnings,
                source_name=clean_name,
                is_v3=True,
            )
            continue

        if rec_type == "WIRE":
            member_lines = lines_by_group.get(rec_id, [])
            attr_tuples = attrs_by_parent.get(rec_id, [])
            segments: list[tuple[Point2D, Point2D]] = []
            for _, lpayload, _ in member_lines:
                ly_down = _effective_v3_y_down(lpayload, y_down)
                sx = _as_finite_float(lpayload.get("startX"))
                sy = _as_finite_float(lpayload.get("startY"))
                ex = _as_finite_float(lpayload.get("endX"))
                ey = _as_finite_float(lpayload.get("endY"))
                if None in (sx, sy, ex, ey):
                    continue
                assert sx is not None and sy is not None and ex is not None and ey is not None
                p1 = Point2D(x=sch_to_mm(sx), y=sch_y_to_mm(sy, y_down=ly_down))
                p2 = Point2D(x=sch_to_mm(ex), y=sch_y_to_mm(ey, y_down=ly_down))
                if distance_point_to_point(p1, p2) > _DEGENERATE_LEN_TOL:
                    segments.append((p1, p2))

            polylines = _chain_segments_to_polylines(segments)
            if not polylines:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_WIRE",
                        message=f"Skipped degenerate V3 WIRE {rec_id!r} with no non-zero LINE segments",
                        source=clean_name,
                        record_tag="WIRE",
                        record_id=rec_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(raw_entry))
                for _, _, lraw in member_lines:
                    sheet_meta["skipped_records"].append(copy.deepcopy(lraw))
                for _, _, araw in attr_tuples:
                    sheet_meta["skipped_records"].append(copy.deepcopy(araw))
                continue

            net_names: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
            raw_attr_list = [araw for _, _, araw in attr_tuples]
            for aid, apayload, araw in attr_tuples:
                if str(apayload.get("key") or "") == "NET" and apayload.get("value") is not None:
                    nval = str(apayload["value"]).strip()
                    if nval:
                        net_names.append((nval, aid, apayload, araw))
            primary_net = net_names[0][0] if net_names else None

            for idx, poly_pts in enumerate(polylines):
                seed = rec_id if idx == 0 else f"{rec_id}_b{idx}"
                w_uuid = _alloc_unique_uuid(seed, "wire", used_uuids)
                wire = SCH_PrimitiveWire(uuid=w_uuid, points=poly_pts, net_name=primary_net)
                doc._register_primitive(wire)
                sheet_meta["id_map"][w_uuid] = rec_id
                sheet_meta["wire_meta"][w_uuid] = {
                    "group_id": rec_id,
                    "branch_index": idx,
                    "locked": _as_bool_flag(payload.get("locked", False)),
                    "raw_wire": copy.deepcopy(raw_entry) if idx == 0 else None,
                    "raw_attrs": copy.deepcopy(raw_attr_list) if idx == 0 else [],
                }

            seen_extra = {primary_net} if primary_net else set()
            for extra_net, aid, apayload, araw in net_names[1:]:
                if extra_net in seen_extra:
                    continue
                seen_extra.add(extra_net)
                ay_down = _effective_v3_y_down(apayload, y_down)
                ax = _as_finite_float(apayload.get("x"))
                ay = _as_finite_float(apayload.get("y"))
                arot = _as_finite_float(apayload.get("rotation", 0.0))
                if ax is not None and ay is not None:
                    f_uuid = _alloc_unique_uuid(aid, "nlab", used_uuids)
                    flag = SCH_PrimitiveNetFlag(
                        uuid=f_uuid,
                        net_name=extra_net,
                        flag_type="NET_LABEL",
                        x=sch_to_mm(ax),
                        y=sch_y_to_mm(ay, y_down=ay_down),
                        rotation=arot if arot is not None else 0.0,
                    )
                    doc._register_primitive(flag)
                    sheet_meta["id_map"][f_uuid] = aid
                    sheet_meta["flag_meta"][f_uuid] = {
                        "source_kind": "attr",
                        "raw_id": aid,
                        "raw_attr": copy.deepcopy(araw),
                    }
            continue

        if rec_type == "BUS":
            member_lines = lines_by_group.get(rec_id, [])
            attr_tuples = attrs_by_parent.get(rec_id, [])
            segments = []
            for _, lpayload, _ in member_lines:
                ly_down = _effective_v3_y_down(lpayload, y_down)
                sx = _as_finite_float(lpayload.get("startX"))
                sy = _as_finite_float(lpayload.get("startY"))
                ex = _as_finite_float(lpayload.get("endX"))
                ey = _as_finite_float(lpayload.get("endY"))
                if None in (sx, sy, ex, ey):
                    continue
                assert sx is not None and sy is not None and ex is not None and ey is not None
                p1 = Point2D(x=sch_to_mm(sx), y=sch_y_to_mm(sy, y_down=ly_down))
                p2 = Point2D(x=sch_to_mm(ex), y=sch_y_to_mm(ey, y_down=ly_down))
                if distance_point_to_point(p1, p2) > _DEGENERATE_LEN_TOL:
                    segments.append((p1, p2))

            polylines = _chain_segments_to_polylines(segments)
            if not polylines:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_BUS",
                        message=f"Skipped degenerate V3 BUS {rec_id!r} with no non-zero LINE segments",
                        source=clean_name,
                        record_tag="BUS",
                        record_id=rec_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(raw_entry))
                for _, _, lraw in member_lines:
                    sheet_meta["skipped_records"].append(copy.deepcopy(lraw))
                for _, _, araw in attr_tuples:
                    sheet_meta["skipped_records"].append(copy.deepcopy(araw))
                continue

            bus_name = ""
            raw_attr_list = [araw for _, _, araw in attr_tuples]
            for _, apayload, _ in attr_tuples:
                if str(apayload.get("key") or "") in {"NET", "Name"} and apayload.get("value") is not None:
                    cand = str(apayload["value"]).strip()
                    if cand:
                        bus_name = cand
                        break
            if not bus_name:
                bus_name = f"BUS_{rec_id}" if rec_id else "BUS"
            members = _parse_bus_members(bus_name)

            for idx, poly_pts in enumerate(polylines):
                seed = rec_id if idx == 0 else f"{rec_id}_b{idx}"
                b_uuid = _alloc_unique_uuid(seed, "bus", used_uuids)
                bus = SCH_PrimitiveBus(
                    uuid=b_uuid,
                    points=poly_pts,
                    bus_name=bus_name,
                    members=list(members),
                )
                doc._register_primitive(bus)
                sheet_meta["id_map"][b_uuid] = rec_id
                sheet_meta["bus_meta"][b_uuid] = {
                    "group_id": rec_id,
                    "branch_index": idx,
                    "locked": _as_bool_flag(payload.get("locked", False)),
                    "bus_entry": copy.deepcopy(payload.get("busEntry", {})) if idx == 0 else {},
                    "raw_bus": copy.deepcopy(raw_entry) if idx == 0 else None,
                    "raw_attrs": copy.deepcopy(raw_attr_list) if idx == 0 else [],
                }
            continue

        if rec_type == "POLY":
            raw_pts = payload.get("points")
            pts: list[Point2D] = []
            valid = True
            if isinstance(raw_pts, list) and raw_pts:
                if isinstance(raw_pts[0], dict):
                    for item in raw_pts:
                        if not isinstance(item, dict):
                            valid = False
                            break
                        px = _as_finite_float(item.get("x"))
                        py = _as_finite_float(item.get("y"))
                        if px is None or py is None:
                            valid = False
                            break
                        pts.append(Point2D(x=sch_to_mm(px), y=sch_y_to_mm(py, y_down=rec_y_down)))
                elif len(raw_pts) % 2 == 0:
                    for idx in range(0, len(raw_pts), 2):
                        px = _as_finite_float(raw_pts[idx])
                        py = _as_finite_float(raw_pts[idx + 1])
                        if px is None or py is None:
                            valid = False
                            break
                        pts.append(Point2D(x=sch_to_mm(px), y=sch_y_to_mm(py, y_down=rec_y_down)))
                else:
                    valid = False
            else:
                valid = False

            closed = _as_bool_flag(payload.get("closed", False))
            width_mm, filled = _v3_line_style(payload)

            if not valid or len(pts) < 2:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_POLY",
                        message=f"Skipped degenerate V3 POLY {rec_id!r}",
                        source=clean_name,
                        record_tag="POLY",
                        record_id=rec_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(raw_entry))
                continue

            if len(pts) == 2 and not closed:
                if distance_point_to_point(pts[0], pts[1]) <= _DEGENERATE_LEN_TOL:
                    warnings.append(
                        NativeConversionWarning(
                            code="SCH_DEGENERATE_POLY",
                            message=f"Skipped zero-length V3 POLY line {rec_id!r}",
                            source=clean_name,
                            record_tag="POLY",
                            record_id=rec_id,
                        )
                    )
                    sheet_meta["skipped_records"].append(copy.deepcopy(raw_entry))
                    continue
                l_uuid = _alloc_unique_uuid(rec_id, "line", used_uuids)
                doc._register_primitive(
                    SCH_PrimitiveLine(uuid=l_uuid, start=pts[0], end=pts[1], width=width_mm)
                )
                sheet_meta["id_map"][l_uuid] = rec_id
                sheet_meta["poly_meta"][l_uuid] = {
                    "raw_id": rec_id,
                    "closed": False,
                    "raw_v3": copy.deepcopy(raw_entry),
                }
                continue

            if len(pts) < 3:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_POLY",
                        message=f"Skipped closed V3 POLY {rec_id!r} with fewer than 3 points",
                        source=clean_name,
                        record_tag="POLY",
                        record_id=rec_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(raw_entry))
                continue

            p_uuid = _alloc_unique_uuid(rec_id, "poly", used_uuids)
            doc._register_primitive(
                SCH_PrimitivePolygon(uuid=p_uuid, points=pts, stroke_width=width_mm, filled=filled)
            )
            sheet_meta["id_map"][p_uuid] = rec_id
            sheet_meta["poly_meta"][p_uuid] = {
                "raw_id": rec_id,
                "closed": closed,
                "raw_v3": copy.deepcopy(raw_entry),
            }
            continue

        if rec_type == "RECT":
            x1 = _as_finite_float(payload.get("dotX1"))
            y1 = _as_finite_float(payload.get("dotY1"))
            x2 = _as_finite_float(payload.get("dotX2"))
            y2 = _as_finite_float(payload.get("dotY2"))
            if None in (x1, y1, x2, y2):
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_RECT",
                        message=f"Skipped malformed V3 RECT {rec_id!r}",
                        source=clean_name,
                        record_tag="RECT",
                        record_id=rec_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(raw_entry))
                continue
            assert x1 is not None and y1 is not None and x2 is not None and y2 is not None
            x1_mm = sch_to_mm(x1)
            y1_mm = sch_y_to_mm(y1, y_down=rec_y_down)
            x2_mm = sch_to_mm(x2)
            y2_mm = sch_y_to_mm(y2, y_down=rec_y_down)
            w_mm = abs(x2_mm - x1_mm)
            h_mm = abs(y2_mm - y1_mm)
            if w_mm <= _DEGENERATE_LEN_TOL or h_mm <= _DEGENERATE_LEN_TOL:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_RECT",
                        message=f"Skipped zero-area V3 RECT {rec_id!r}",
                        source=clean_name,
                        record_tag="RECT",
                        record_id=rec_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(raw_entry))
                continue
            width_mm, filled = _v3_line_style(payload)
            r_uuid = _alloc_unique_uuid(rec_id, "rect", used_uuids)
            doc._register_primitive(
                SCH_PrimitiveRectangle(
                    uuid=r_uuid,
                    x=min(x1_mm, x2_mm),
                    y=min(y1_mm, y2_mm),
                    width=w_mm,
                    height=h_mm,
                    stroke_width=width_mm,
                    filled=filled,
                )
            )
            sheet_meta["id_map"][r_uuid] = rec_id
            sheet_meta["rect_meta"][r_uuid] = {
                "raw_id": rec_id,
                "rx": abs(_as_finite_float(payload.get("radiusX")) or 0.0),
                "ry": abs(_as_finite_float(payload.get("radiusY")) or 0.0),
                "raw_v3": copy.deepcopy(raw_entry),
            }
            continue

        if rec_type == "CIRCLE":
            cx = _as_finite_float(payload.get("centerX"))
            cy = _as_finite_float(payload.get("centerY"))
            radius = _as_finite_float(payload.get("radius"))
            if cx is None or cy is None or radius is None or abs(radius) <= _DEGENERATE_LEN_TOL:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_CIRCLE",
                        message=f"Skipped degenerate V3 CIRCLE {rec_id!r}",
                        source=clean_name,
                        record_tag="CIRCLE",
                        record_id=rec_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(raw_entry))
                continue
            width_mm, filled = _v3_line_style(payload)
            c_uuid = _alloc_unique_uuid(rec_id, "circ", used_uuids)
            doc._register_primitive(
                SCH_PrimitiveCircle(
                    uuid=c_uuid,
                    center=Point2D(x=sch_to_mm(cx), y=sch_y_to_mm(cy, y_down=rec_y_down)),
                    radius=sch_to_mm(abs(radius)),
                    width=width_mm,
                    filled=filled,
                )
            )
            sheet_meta["id_map"][c_uuid] = rec_id
            sheet_meta["circle_meta"][c_uuid] = {
                "raw_id": rec_id,
                "raw_v3": copy.deepcopy(raw_entry),
            }
            continue

        if rec_type == "ARC":
            sx = _as_finite_float(payload.get("startX"))
            sy = _as_finite_float(payload.get("startY"))
            rx = _as_finite_float(payload.get("referX"))
            ry = _as_finite_float(payload.get("referY"))
            ex = _as_finite_float(payload.get("endX"))
            ey = _as_finite_float(payload.get("endY"))
            if None in (sx, sy, rx, ry, ex, ey):
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_ARC",
                        message=f"Skipped malformed V3 ARC {rec_id!r}",
                        source=clean_name,
                        record_tag="ARC",
                        record_id=rec_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(raw_entry))
                continue
            assert sx is not None and sy is not None and rx is not None and ry is not None and ex is not None and ey is not None
            p1 = Point2D(x=sch_to_mm(sx), y=sch_y_to_mm(sy, y_down=rec_y_down))
            p_mid = Point2D(x=sch_to_mm(rx), y=sch_y_to_mm(ry, y_down=rec_y_down))
            p2 = Point2D(x=sch_to_mm(ex), y=sch_y_to_mm(ey, y_down=rec_y_down))
            solved = arc_from_three_points(p1, p_mid, p2)
            if solved is None or solved[1] <= _DEGENERATE_LEN_TOL:
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_DEGENERATE_ARC",
                        message=f"Skipped degenerate V3 ARC {rec_id!r}",
                        source=clean_name,
                        record_tag="ARC",
                        record_id=rec_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(raw_entry))
                continue
            center, radius_mm, start_deg, end_deg = solved
            width_mm, _ = _v3_line_style(payload)
            a_uuid = _alloc_unique_uuid(rec_id, "arc", used_uuids)
            doc._register_primitive(
                SCH_PrimitiveArc(
                    uuid=a_uuid,
                    center=center,
                    radius=radius_mm,
                    start_angle=start_deg,
                    end_angle=end_deg,
                    width=width_mm,
                )
            )
            sheet_meta["id_map"][a_uuid] = rec_id
            sheet_meta["arc_meta"][a_uuid] = {
                "raw_id": rec_id,
                "raw_v3": copy.deepcopy(raw_entry),
            }
            continue

        if rec_type == "TEXT":
            tx = _as_finite_float(payload.get("x"))
            ty = _as_finite_float(payload.get("y"))
            rot = _as_finite_float(payload.get("rotation", 0.0))
            raw_text = payload.get("value")
            if (
                tx is None
                or ty is None
                or rot is None
                or not isinstance(raw_text, str)
                or not raw_text.strip()
            ):
                warnings.append(
                    NativeConversionWarning(
                        code="SCH_EMPTY_TEXT",
                        message=f"Skipped empty or malformed V3 TEXT {rec_id!r}",
                        source=clean_name,
                        record_tag="TEXT",
                        record_id=rec_id,
                    )
                )
                sheet_meta["skipped_records"].append(copy.deepcopy(raw_entry))
                continue
            t_uuid = _alloc_unique_uuid(rec_id, "txt", used_uuids)
            doc._register_primitive(
                SCH_PrimitiveText(
                    uuid=t_uuid,
                    text=raw_text,
                    x=sch_to_mm(tx),
                    y=sch_y_to_mm(ty, y_down=rec_y_down),
                    font_size=_v3_font_size(payload),
                    rotation=rot,
                )
            )
            sheet_meta["id_map"][t_uuid] = rec_id
            sheet_meta["text_meta"][t_uuid] = {
                "raw_id": rec_id,
                "raw_v3": copy.deepcopy(raw_entry),
            }
            continue

        # Any unmapped V3 record (OBJ, GROUP, BUSENTRY, ELLIPSE, BEZIER, TABLE, MASK_REGION, etc.)
        if rec_type not in {"GROUP", "BUSENTRY"}:
            warnings.append(
                NativeConversionWarning(
                    code="SCH_UNMAPPED_RECORD",
                    message=f"Stashed unmapped V3 schematic record {rec_type!r} ({rec_id!r})",
                    source=clean_name,
                    record_tag=rec_type,
                    record_id=rec_id,
                )
            )
        sheet_meta["v3_unmapped_records"].append(copy.deepcopy(raw_entry))

    # Pass 3: standalone / floating ATTR records & orphan LINE records
    for parent_id, attr_tuples in attrs_by_parent.items():
        if parent_id in known_parent_ids:
            continue
        for aid, apayload, araw in attr_tuples:
            akey = str(apayload.get("key") or "")
            aval = str(apayload.get("value") or "").strip()
            ay_down = _effective_v3_y_down(apayload, y_down)
            ax = _as_finite_float(apayload.get("x"))
            ay = _as_finite_float(apayload.get("y"))
            arot = _as_finite_float(apayload.get("rotation", 0.0))
            if akey in {"NET", "_NETLABEL_"} and aval and ax is not None and ay is not None:
                f_uuid = _alloc_unique_uuid(aid, "nlab", used_uuids)
                doc._register_primitive(
                    SCH_PrimitiveNetFlag(
                        uuid=f_uuid,
                        net_name=aval,
                        flag_type="NET_LABEL",
                        x=sch_to_mm(ax),
                        y=sch_y_to_mm(ay, y_down=ay_down),
                        rotation=arot if arot is not None else 0.0,
                    )
                )
                sheet_meta["id_map"][f_uuid] = aid
                sheet_meta["flag_meta"][f_uuid] = {
                    "source_kind": "attr",
                    "raw_id": aid,
                    "raw_attr": copy.deepcopy(araw),
                }
            else:
                sheet_meta["v3_unmapped_records"].append(copy.deepcopy(araw))

    for grp_id, line_tuples in lines_by_group.items():
        if grp_id in wire_ids or grp_id in bus_ids:
            continue
        for _, _, lraw in line_tuples:
            sheet_meta["v3_unmapped_records"].append(copy.deepcopy(lraw))

    # Pass 4: infer explicit junctions
    for idx, jpt in enumerate(_infer_junction_points(doc), start=1):
        j_uuid = _alloc_unique_uuid(f"junc_{idx}", "junc", used_uuids)
        doc._register_primitive(SCH_PrimitiveJunction(uuid=j_uuid, x=jpt.x, y=jpt.y))

    return (doc, sheet_meta)


def _v3_apply_y_axis_marker(payload: dict[str, Any], *, y_down: bool) -> dict[str, Any]:
    if not y_down:
        payload["yAxisDirection"] = "up"
    else:
        payload.pop("yAxisDirection", None)
    return payload


def _v3_make_attr_payload(
    *,
    parent_id: str,
    key: str,
    value: str,
    key_visible: bool,
    value_visible: bool,
    x: float | None,
    y: float | None,
    rotation: float,
    y_down: bool,
    z_index: int,
    font_size: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "parentId": parent_id,
        "key": key,
        "value": value,
        "keyVisible": key_visible,
        "valueVisible": value_visible,
        "x": x,
        "y": y,
        "rotation": _round_coord(rotation),
        "color": None,
        "fillColor": None,
        "fontFamily": None,
        "fontSize": font_size,
        "fontWeight": None,
        "italic": None,
        "underline": None,
        "strikeout": None,
        "align": "LEFT_BOTTOM",
        "groupId": "",
        "locked": False,
        "zIndex": z_index,
    }
    return _v3_apply_y_axis_marker(payload, y_down=y_down)


def _v3_line_style_fields(width_mm: float, filled: bool) -> dict[str, Any]:
    stroke_w = (
        None
        if abs(width_mm - _DEFAULT_STROKE_WIDTH_MM) <= 1e-4
        else _round_coord(mm_to_sch(width_mm))
    )
    return {
        "strokeColor": None,
        "strokeStyle": None,
        "fillColor": "#000000" if filled else "",
        "strokeWidth": stroke_w,
        "fillStyle": "SOLID" if filled else None,
    }


def _flip_v3_raw_entry_y(raw_entry: dict[str, Any], *, src_y_down: bool, dst_y_down: bool) -> dict[str, Any]:
    """Re-orient coordinate Y fields of a preserved V3 record if export y_down differs from import."""
    cloned = copy.deepcopy(raw_entry)
    if src_y_down == dst_y_down:
        return cloned
    rec_type = str(cloned.get("type") or "")
    payload = cloned.get("data")
    if not isinstance(payload, dict):
        return cloned

    def _neg(key: str) -> None:
        val = _as_finite_float(payload.get(key))
        if val is not None:
            payload[key] = _round_coord(-val)

    if rec_type in {"ATTR", "TEXT", "PIN", "COMPONENT"}:
        _neg("y")
    elif rec_type == "CANVAS":
        _neg("originY")
    elif rec_type == "LINE":
        _neg("startY")
        _neg("endY")
    elif rec_type == "ARC":
        _neg("startY")
        _neg("referY")
        _neg("endY")
    elif rec_type in {"OBJ", "TABLE"}:
        _neg("startY")
    elif rec_type in {"CIRCLE", "ELLIPSE"}:
        _neg("centerY")
        if isinstance(payload.get("text"), dict) and _as_finite_float(payload["text"].get("y")) is not None:
            payload["text"]["y"] = _round_coord(-float(payload["text"]["y"]))
    elif rec_type in {"RECT", "MASK_REGION"}:
        _neg("dotY1")
        _neg("dotY2")
        if isinstance(payload.get("text"), dict) and _as_finite_float(payload["text"].get("y")) is not None:
            payload["text"]["y"] = _round_coord(-float(payload["text"]["y"]))
    elif rec_type == "POLY" and isinstance(payload.get("points"), list):
        for pt in payload["points"]:
            if isinstance(pt, dict) and _as_finite_float(pt.get("y")) is not None:
                pt["y"] = _round_coord(-float(pt["y"]))
    elif rec_type == "BUSENTRY":
        _neg("pointY")
    elif rec_type == "BUS" and isinstance(payload.get("busEntry"), dict):
        for entry in payload["busEntry"].values():
            if isinstance(entry, dict) and _as_finite_float(entry.get("pointY")) is not None:
                entry["pointY"] = _round_coord(-float(entry["pointY"]))

    _v3_apply_y_axis_marker(payload, y_down=dst_y_down)
    return cloned


def export_v3_schematic_sheet(
    doc: SCH_Document,
    *,
    sheet_uuid: str,
    sch_uuid: str,
    y_down: bool = True,
    lib_registry: LIB_LibrariesList | None = None,
    sheet_native_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Export an `SCH_Document` to a V3 `SCH_PAGE` parsed document dict ready for `serialize_v3_stream`."""
    meta = sheet_native_meta if isinstance(sheet_native_meta, dict) else {}
    src_y_down = bool(meta.get("v3_y_down", True)) if meta.get("v3_y_down") is not None else True

    orig_head = meta.get("v3_doc_head")
    if isinstance(orig_head, dict):
        doc_head = copy.deepcopy(orig_head)
        doc_head["docType"] = "SCH_PAGE"
        doc_head["uuid"] = sheet_uuid
        doc_head.setdefault("client", _DEFAULT_V3_CLIENT)
    else:
        doc_head = {
            "docType": "SCH_PAGE",
            "uuid": sheet_uuid,
            "client": _DEFAULT_V3_CLIENT,
            "updateTime": 0,
            "version": "0",
        }

    ordered_records: list[dict[str, Any]] = []
    records_map: dict[tuple[str, str], dict[str, Any]] = {}
    ticket = 0
    z_counter = 0
    alloc_counter = 0

    def _next_id(prefix: str) -> str:
        nonlocal alloc_counter
        alloc_counter += 1
        return _deterministic_hex16(f"{sheet_uuid}:{prefix}:{alloc_counter}")

    def _emit(rec_type: str, rec_id: str, payload: dict[str, Any]) -> None:
        nonlocal ticket
        ticket += 1
        entry = {
            "type": rec_type,
            "id": rec_id,
            "ticket": ticket,
            "data": payload,
        }
        ordered_records.append(entry)
        records_map[(rec_type, rec_id)] = payload

    def _emit_preserved_raw(raw_entry: dict[str, Any]) -> None:
        flipped = _flip_v3_raw_entry_y(raw_entry, src_y_down=src_y_down, dst_y_down=y_down)
        rec_type = str(flipped.get("type") or "")
        rec_id = str(flipped.get("id") or "")
        payload = flipped.get("data")
        if rec_type and rec_id and isinstance(payload, dict):
            _emit(rec_type, rec_id, payload)

    # 1. META & CANVAS
    orig_meta = meta.get("v3_meta")
    if isinstance(orig_meta, dict) and isinstance(orig_meta.get("data"), dict):
        meta_payload = copy.deepcopy(orig_meta["data"])
        meta_payload["schematic"] = sch_uuid
        meta_payload["title"] = doc.name
    else:
        meta_payload = {
            "schematic": sch_uuid,
            "title": doc.name,
            "source": "",
            "zIndex": max(0, doc.sheet_number - 1),
        }
    _emit("META", "META", meta_payload)

    orig_canvas = meta.get("v3_canvas")
    if isinstance(orig_canvas, dict) and isinstance(orig_canvas.get("data"), dict):
        canvas_payload = copy.deepcopy(orig_canvas["data"])
        if src_y_down != y_down and _as_finite_float(canvas_payload.get("originY")) is not None:
            canvas_payload["originY"] = _round_coord(-float(canvas_payload["originY"]))
        _v3_apply_y_axis_marker(canvas_payload, y_down=y_down)
    else:
        canvas_payload = _v3_apply_y_axis_marker({"originX": 0, "originY": 0}, y_down=y_down)
    _emit("CANVAS", "CANVAS", canvas_payload)

    # 2. Restore V3 frame records verbatim
    for frame_entry in meta.get("v3_frame_records", []):
        if not isinstance(frame_entry, dict):
            continue
        comp_rec = frame_entry.get("component")
        if isinstance(comp_rec, dict):
            _emit_preserved_raw(comp_rec)
        for arec in frame_entry.get("attrs", []):
            if isinstance(arec, dict):
                _emit_preserved_raw(arec)

    junctions = [
        Point2D(x=p.x, y=p.y)
        for p in doc.list_primitives("junction")
        if isinstance(p, SCH_PrimitiveJunction)
    ]

    # 3. Export components
    comp_meta_map: dict[str, Any] = meta.get("component_meta", {})
    for prim in doc.list_primitives("component"):
        assert isinstance(prim, SCH_PrimitiveComponent)
        z_counter += 1
        cmeta = comp_meta_map.get(prim.uuid)
        raw_id = str(cmeta["raw_id"]) if isinstance(cmeta, dict) and cmeta.get("raw_id") else _next_id("comp")
        part_name = (
            str(cmeta.get("part_name", ""))
            if isinstance(cmeta, dict)
            else str(prim.attributes.get("_native_part_name", f"{prim.name}.1"))
        )
        custom_attrs = (
            copy.deepcopy(cmeta.get("custom_attrs", {}))
            if isinstance(cmeta, dict) and isinstance(cmeta.get("custom_attrs"), dict)
            else {}
        )
        comp_payload: dict[str, Any] = {
            "partId": part_name,
            "x": _round_coord(mm_to_sch(prim.x)),
            "y": _round_coord(mm_to_sch_y(prim.y, y_down=y_down)),
            "rotation": _round_coord(prim.rotation),
            "isMirror": bool(prim.mirrored),
            "attrs": custom_attrs,
            "groupId": "",
            "locked": bool(cmeta.get("locked", False)) if isinstance(cmeta, dict) else False,
            "zIndex": z_counter,
        }
        _v3_apply_y_axis_marker(comp_payload, y_down=y_down)
        _emit("COMPONENT", raw_id, comp_payload)

        orig_sym_raw = str(cmeta.get("symbol_uuid_raw") or "") if isinstance(cmeta, dict) else ""
        orig_dev_raw = str(cmeta.get("device_uuid_raw") or "") if isinstance(cmeta, dict) else ""
        orig_fp_raw = str(cmeta.get("footprint_uuid_raw") or "") if isinstance(cmeta, dict) else ""
        sym_val = (
            orig_sym_raw
            if orig_sym_raw and sanitize_uuid(orig_sym_raw, prefix="sym") == prim.symbol_uuid
            else prim.symbol_uuid
        )
        dev_val = (
            orig_dev_raw
            if orig_dev_raw and sanitize_uuid(orig_dev_raw, prefix="dev") == prim.device_uuid
            else prim.device_uuid
        )
        fp_val: str | None = None
        if prim.footprint_uuid is not None:
            fp_val = (
                orig_fp_raw
                if orig_fp_raw and sanitize_uuid(orig_fp_raw, prefix="fp") == prim.footprint_uuid
                else prim.footprint_uuid
            )

        desired: dict[str, tuple[str, bool]] = {
            "Symbol": (sym_val, False),
            "Device": (dev_val, False),
            "Designator": (prim.designator, True),
        }
        if fp_val is not None:
            desired["Footprint"] = (fp_val, False)
        if prim.value:
            desired["Value"] = (prim.value, True)
        if prim.bom_exclude:
            desired["Add into BOM"] = ("no", False)
        if prim.is_virtual:
            desired["Convert to PCB"] = ("no", False)

        seen_keys: set[str] = set()
        raw_v3_attrs = (
            cmeta.get("raw_attrs", [])
            if isinstance(cmeta, dict) and isinstance(cmeta.get("raw_attrs"), list)
            else []
        )
        for araw in raw_v3_attrs:
            if not isinstance(araw, dict) or not isinstance(araw.get("data"), dict):
                continue
            flipped = _flip_v3_raw_entry_y(araw, src_y_down=src_y_down, dst_y_down=y_down)
            apayload = flipped["data"]
            apayload["parentId"] = raw_id
            akey = str(apayload.get("key") or "")
            if not akey:
                continue
            seen_keys.add(akey)
            if akey in desired:
                apayload["value"] = desired[akey][0]
            elif akey == "Value":
                apayload["value"] = prim.value
            elif akey == "Add into BOM":
                apayload["value"] = "no" if prim.bom_exclude else "yes"
            elif akey == "Convert to PCB":
                apayload["value"] = "no" if prim.is_virtual else "yes"
            elif akey in prim.attributes and prim.attributes[akey] is not None:
                apayload["value"] = str(prim.attributes[akey])
            _emit("ATTR", str(flipped.get("id") or _next_id("attr")), apayload)

        for akey, (aval, val_vis) in desired.items():
            if akey in seen_keys:
                continue
            seen_keys.add(akey)
            z_counter += 1
            _emit(
                "ATTR",
                _next_id("attr"),
                _v3_make_attr_payload(
                    parent_id=raw_id,
                    key=akey,
                    value=aval,
                    key_visible=False,
                    value_visible=val_vis,
                    x=_round_coord(mm_to_sch(prim.x)) if val_vis else None,
                    y=_round_coord(mm_to_sch_y(prim.y, y_down=y_down)) if val_vis else None,
                    rotation=0.0,
                    y_down=y_down,
                    z_index=z_counter,
                ),
            )

        skip_mirror_keys = {
            mirror_key
            for native_key, mirror_key in _SYNTHETIC_ATTR_MIRROR_MAP.items()
            if native_key in seen_keys
        }
        for akey, aval in prim.attributes.items():
            if akey in seen_keys or akey in _RESERVED_EXPORT_ATTR_KEYS or akey in skip_mirror_keys:
                continue
            if aval is None:
                continue
            str_val = json.dumps(aval, ensure_ascii=False) if isinstance(aval, (dict, list)) else str(aval)
            seen_keys.add(akey)
            z_counter += 1
            _emit(
                "ATTR",
                _next_id("attr"),
                _v3_make_attr_payload(
                    parent_id=raw_id,
                    key=akey,
                    value=str_val,
                    key_visible=False,
                    value_visible=False,
                    x=None,
                    y=None,
                    rotation=0.0,
                    y_down=y_down,
                    z_index=z_counter,
                ),
            )

    # 4. Export net flags
    flag_meta_map: dict[str, Any] = meta.get("flag_meta", {})
    for prim in doc.list_primitives("net_flag"):
        assert isinstance(prim, SCH_PrimitiveNetFlag)
        z_counter += 1
        fmeta = flag_meta_map.get(prim.uuid)
        if prim.flag_type == "NET_LABEL" and not (
            isinstance(fmeta, dict) and fmeta.get("source_kind") == "component"
        ):
            aid = str(fmeta["raw_id"]) if isinstance(fmeta, dict) and fmeta.get("raw_id") else _next_id("nlab")
            _emit(
                "ATTR",
                aid,
                _v3_make_attr_payload(
                    parent_id="",
                    key="_NETLABEL_",
                    value=prim.net_name,
                    key_visible=False,
                    value_visible=True,
                    x=_round_coord(mm_to_sch(prim.x)),
                    y=_round_coord(mm_to_sch_y(prim.y, y_down=y_down)),
                    rotation=prim.rotation,
                    y_down=y_down,
                    z_index=z_counter,
                ),
            )
            continue

        raw_id = str(fmeta["raw_id"]) if isinstance(fmeta, dict) and fmeta.get("raw_id") else _next_id("flag")
        mirrored = bool(fmeta.get("mirrored", False)) if isinstance(fmeta, dict) else False
        cx_mm, cy_mm = prim.x, prim.y
        if isinstance(fmeta, dict) and isinstance(fmeta.get("pin_offset_mm"), list) and len(fmeta["pin_offset_mm"]) == 2:
            ox, oy = float(fmeta["pin_offset_mm"][0]), float(fmeta["pin_offset_mm"][1])
            if abs(ox) > 1e-9 or abs(oy) > 1e-9:
                rot_off = rotate_point(
                    Point2D(x=ox, y=oy),
                    Point2D(x=0.0, y=0.0),
                    prim.rotation,
                    mirrored=mirrored,
                )
                cx_mm -= rot_off.x
                cy_mm -= rot_off.y

        flag_payload: dict[str, Any] = {
            "partId": str(fmeta.get("part_name", "")) if isinstance(fmeta, dict) else "",
            "x": _round_coord(mm_to_sch(cx_mm)),
            "y": _round_coord(mm_to_sch_y(cy_mm, y_down=y_down)),
            "rotation": _round_coord(prim.rotation),
            "isMirror": mirrored,
            "attrs": copy.deepcopy(fmeta.get("custom_attrs", {})) if isinstance(fmeta, dict) and isinstance(fmeta.get("custom_attrs"), dict) else {},
            "groupId": "",
            "locked": bool(fmeta.get("locked", False)) if isinstance(fmeta, dict) else False,
            "zIndex": z_counter,
        }
        _v3_apply_y_axis_marker(flag_payload, y_down=y_down)
        _emit("COMPONENT", raw_id, flag_payload)

        z_counter += 1
        _emit(
            "ATTR",
            _next_id("attr"),
            _v3_make_attr_payload(
                parent_id=raw_id,
                key="Global Net Name",
                value=prim.net_name,
                key_visible=False,
                value_visible=True,
                x=_round_coord(mm_to_sch(cx_mm)),
                y=_round_coord(mm_to_sch_y(cy_mm, y_down=y_down)),
                rotation=0.0,
                y_down=y_down,
                z_index=z_counter,
            ),
        )
        flag_sym_raw, flag_dev_raw = _resolve_flag_lib_refs(
            prim,
            lib_registry,
            fmeta if isinstance(fmeta, dict) else None,
        )
        if flag_sym_raw:
            z_counter += 1
            _emit(
                "ATTR",
                _next_id("attr"),
                _v3_make_attr_payload(
                    parent_id=raw_id,
                    key="Symbol",
                    value=flag_sym_raw,
                    key_visible=False,
                    value_visible=False,
                    x=None,
                    y=None,
                    rotation=0.0,
                    y_down=y_down,
                    z_index=z_counter,
                ),
            )
        if flag_dev_raw:
            z_counter += 1
            _emit(
                "ATTR",
                _next_id("attr"),
                _v3_make_attr_payload(
                    parent_id=raw_id,
                    key="Device",
                    value=flag_dev_raw,
                    key_visible=False,
                    value_visible=False,
                    x=None,
                    y=None,
                    rotation=0.0,
                    y_down=y_down,
                    z_index=z_counter,
                ),
            )
        z_counter += 1
        _emit(
            "ATTR",
            _next_id("attr"),
            _v3_make_attr_payload(
                parent_id=raw_id,
                key="Name",
                value=prim.net_name,
                key_visible=False,
                value_visible=False,
                x=None,
                y=None,
                rotation=0.0,
                y_down=y_down,
                z_index=z_counter,
            ),
        )

    # 5. Export net ports
    port_meta_map: dict[str, Any] = meta.get("port_meta", {})
    for prim in doc.list_primitives("net_port"):
        assert isinstance(prim, SCH_PrimitiveNetPort)
        z_counter += 1
        pmeta = port_meta_map.get(prim.uuid)
        raw_id = str(pmeta["raw_id"]) if isinstance(pmeta, dict) and pmeta.get("raw_id") else _next_id("port")
        rotation = float(pmeta.get("rotation", 0.0)) if isinstance(pmeta, dict) else 0.0
        mirrored = bool(pmeta.get("mirrored", False)) if isinstance(pmeta, dict) else False
        cx_mm, cy_mm = prim.x, prim.y
        if isinstance(pmeta, dict) and isinstance(pmeta.get("pin_offset_mm"), list) and len(pmeta["pin_offset_mm"]) == 2:
            ox, oy = float(pmeta["pin_offset_mm"][0]), float(pmeta["pin_offset_mm"][1])
            if abs(ox) > 1e-9 or abs(oy) > 1e-9:
                rot_off = rotate_point(
                    Point2D(x=ox, y=oy),
                    Point2D(x=0.0, y=0.0),
                    rotation,
                    mirrored=mirrored,
                )
                cx_mm -= rot_off.x
                cy_mm -= rot_off.y

        port_payload: dict[str, Any] = {
            "partId": str(pmeta.get("part_name", "")) if isinstance(pmeta, dict) else "",
            "x": _round_coord(mm_to_sch(cx_mm)),
            "y": _round_coord(mm_to_sch_y(cy_mm, y_down=y_down)),
            "rotation": _round_coord(rotation),
            "isMirror": mirrored,
            "attrs": copy.deepcopy(pmeta.get("custom_attrs", {})) if isinstance(pmeta, dict) and isinstance(pmeta.get("custom_attrs"), dict) else {},
            "groupId": "",
            "locked": bool(pmeta.get("locked", False)) if isinstance(pmeta, dict) else False,
            "zIndex": z_counter,
        }
        _v3_apply_y_axis_marker(port_payload, y_down=y_down)
        _emit("COMPONENT", raw_id, port_payload)

        z_counter += 1
        _emit(
            "ATTR",
            _next_id("attr"),
            _v3_make_attr_payload(
                parent_id=raw_id,
                key="Name",
                value=prim.net_name,
                key_visible=False,
                value_visible=True,
                x=_round_coord(mm_to_sch(cx_mm)),
                y=_round_coord(mm_to_sch_y(cy_mm, y_down=y_down)),
                rotation=0.0,
                y_down=y_down,
                z_index=z_counter,
            ),
        )
        z_counter += 1
        _emit(
            "ATTR",
            _next_id("attr"),
            _v3_make_attr_payload(
                parent_id=raw_id,
                key="Direction",
                value=prim.direction,
                key_visible=False,
                value_visible=False,
                x=None,
                y=None,
                rotation=0.0,
                y_down=y_down,
                z_index=z_counter,
            ),
        )
        if isinstance(pmeta, dict) and pmeta.get("symbol_uuid_raw"):
            z_counter += 1
            _emit(
                "ATTR",
                _next_id("attr"),
                _v3_make_attr_payload(
                    parent_id=raw_id,
                    key="Symbol",
                    value=str(pmeta["symbol_uuid_raw"]),
                    key_visible=False,
                    value_visible=False,
                    x=None,
                    y=None,
                    rotation=0.0,
                    y_down=y_down,
                    z_index=z_counter,
                ),
            )
        if isinstance(pmeta, dict) and pmeta.get("device_uuid_raw"):
            z_counter += 1
            _emit(
                "ATTR",
                _next_id("attr"),
                _v3_make_attr_payload(
                    parent_id=raw_id,
                    key="Device",
                    value=str(pmeta["device_uuid_raw"]),
                    key_visible=False,
                    value_visible=False,
                    x=None,
                    y=None,
                    rotation=0.0,
                    y_down=y_down,
                    z_index=z_counter,
                ),
            )

    # 6. Export wires (WIRE container + LINE records + optional NET ATTR)
    wire_meta_map: dict[str, Any] = meta.get("wire_meta", {})
    wire_groups_order: list[str] = []
    wire_groups: dict[str, dict[str, Any]] = {}
    for prim in doc.list_primitives("wire"):
        assert isinstance(prim, SCH_PrimitiveWire)
        wmeta = wire_meta_map.get(prim.uuid)
        raw_segs = [
            (prim.points[idx], prim.points[idx + 1]) for idx in range(len(prim.points) - 1)
        ]
        split_segs = _split_segments_at_junctions(raw_segs, junctions)
        if isinstance(wmeta, dict) and wmeta.get("group_id"):
            gid = str(wmeta["group_id"])
            existing = wire_groups.get(gid)
            if existing is not None and existing["net_name"] == prim.net_name:
                existing["segments"].extend(split_segs)
                continue
            if existing is not None:
                gid = _next_id("wire")
            wire_groups_order.append(gid)
            wire_groups[gid] = {
                "raw_id": gid,
                "segments": list(split_segs),
                "net_name": prim.net_name,
                "locked": bool(wmeta.get("locked", False)),
            }
        else:
            gid = _next_id("wire")
            wire_groups_order.append(gid)
            wire_groups[gid] = {
                "raw_id": gid,
                "segments": list(split_segs),
                "net_name": prim.net_name,
                "locked": False,
            }

    for gid in wire_groups_order:
        grp = wire_groups[gid]
        if not grp["segments"]:
            continue
        z_counter += 1
        _emit(
            "WIRE",
            grp["raw_id"],
            {"groupId": "", "locked": grp["locked"], "zIndex": z_counter},
        )
        for a, b in grp["segments"]:
            line_payload: dict[str, Any] = {
                "lineGroup": grp["raw_id"],
                "startX": _round_coord(mm_to_sch(a.x)),
                "startY": _round_coord(mm_to_sch_y(a.y, y_down=y_down)),
                "endX": _round_coord(mm_to_sch(b.x)),
                "endY": _round_coord(mm_to_sch_y(b.y, y_down=y_down)),
                "strokeColor": None,
                "strokeStyle": None,
                "fillColor": None,
                "strokeWidth": None,
                "fillStyle": None,
            }
            _v3_apply_y_axis_marker(line_payload, y_down=y_down)
            _emit("LINE", _next_id("wline"), line_payload)

        if grp["net_name"]:
            p0 = grp["segments"][0][0]
            z_counter += 1
            _emit(
                "ATTR",
                _next_id("wattr"),
                _v3_make_attr_payload(
                    parent_id=grp["raw_id"],
                    key="NET",
                    value=grp["net_name"],
                    key_visible=False,
                    value_visible=True,
                    x=_round_coord(mm_to_sch(p0.x)),
                    y=_round_coord(mm_to_sch_y(p0.y, y_down=y_down)),
                    rotation=0.0,
                    y_down=y_down,
                    z_index=z_counter,
                ),
            )

    # 7. Export buses (BUS container + LINE records + NET ATTR)
    bus_meta_map: dict[str, Any] = meta.get("bus_meta", {})
    bus_groups_order: list[str] = []
    bus_groups: dict[str, dict[str, Any]] = {}
    for prim in doc.list_primitives("bus"):
        assert isinstance(prim, SCH_PrimitiveBus)
        bmeta = bus_meta_map.get(prim.uuid)
        raw_segs = [
            (prim.points[idx], prim.points[idx + 1]) for idx in range(len(prim.points) - 1)
        ]
        if isinstance(bmeta, dict) and bmeta.get("group_id"):
            gid = str(bmeta["group_id"])
            existing = bus_groups.get(gid)
            if existing is not None and existing["bus_name"] == prim.bus_name:
                existing["segments"].extend(raw_segs)
                continue
            if existing is not None:
                gid = _next_id("bus")
            bus_groups_order.append(gid)
            bus_groups[gid] = {
                "raw_id": gid,
                "segments": list(raw_segs),
                "bus_name": prim.bus_name,
                "locked": bool(bmeta.get("locked", False)),
                "bus_entry": copy.deepcopy(bmeta.get("bus_entry", {})),
            }
        else:
            gid = _next_id("bus")
            bus_groups_order.append(gid)
            bus_groups[gid] = {
                "raw_id": gid,
                "segments": list(raw_segs),
                "bus_name": prim.bus_name,
                "locked": False,
                "bus_entry": {},
            }

    for gid in bus_groups_order:
        grp = bus_groups[gid]
        if not grp["segments"]:
            continue
        z_counter += 1
        bus_entry_out = copy.deepcopy(grp["bus_entry"]) if isinstance(grp["bus_entry"], dict) else {}
        if src_y_down != y_down:
            for entry in bus_entry_out.values():
                if isinstance(entry, dict) and _as_finite_float(entry.get("pointY")) is not None:
                    entry["pointY"] = _round_coord(-float(entry["pointY"]))
        bus_payload: dict[str, Any] = {
            "busEntry": bus_entry_out,
            "groupId": "",
            "locked": grp["locked"],
            "zIndex": z_counter,
        }
        if bus_entry_out:
            _v3_apply_y_axis_marker(bus_payload, y_down=y_down)
        _emit("BUS", grp["raw_id"], bus_payload)

        for a, b in grp["segments"]:
            line_payload = {
                "lineGroup": grp["raw_id"],
                "startX": _round_coord(mm_to_sch(a.x)),
                "startY": _round_coord(mm_to_sch_y(a.y, y_down=y_down)),
                "endX": _round_coord(mm_to_sch(b.x)),
                "endY": _round_coord(mm_to_sch_y(b.y, y_down=y_down)),
                "strokeColor": None,
                "strokeStyle": None,
                "fillColor": None,
                "strokeWidth": None,
                "fillStyle": None,
            }
            _v3_apply_y_axis_marker(line_payload, y_down=y_down)
            _emit("LINE", _next_id("bline"), line_payload)

        p0 = grp["segments"][0][0]
        z_counter += 1
        _emit(
            "ATTR",
            _next_id("battr"),
            _v3_make_attr_payload(
                parent_id=grp["raw_id"],
                key="NET",
                value=grp["bus_name"],
                key_visible=False,
                value_visible=True,
                x=_round_coord(mm_to_sch(p0.x)),
                y=_round_coord(mm_to_sch_y(p0.y, y_down=y_down)),
                rotation=0.0,
                y_down=y_down,
                z_index=z_counter,
            ),
        )

    # 8. Export graphic lines, polygons, rectangles, circles, arcs, texts
    poly_meta_map: dict[str, Any] = meta.get("poly_meta", {})
    for prim in doc.list_primitives("line"):
        assert isinstance(prim, SCH_PrimitiveLine)
        z_counter += 1
        lmeta = poly_meta_map.get(prim.uuid)
        raw_id = str(lmeta["raw_id"]) if isinstance(lmeta, dict) and lmeta.get("raw_id") else _next_id("line")
        payload = {
            "partId": "",
            "groupId": "",
            "locked": False,
            "zIndex": z_counter,
            "points": [
                {"x": _round_coord(mm_to_sch(prim.start.x)), "y": _round_coord(mm_to_sch_y(prim.start.y, y_down=y_down))},
                {"x": _round_coord(mm_to_sch(prim.end.x)), "y": _round_coord(mm_to_sch_y(prim.end.y, y_down=y_down))},
            ],
            "closed": False,
            "startShape": None,
            "endShape": None,
            **_v3_line_style_fields(prim.width, False),
        }
        _v3_apply_y_axis_marker(payload, y_down=y_down)
        _emit("POLY", raw_id, payload)

    for prim in doc.list_primitives("polygon"):
        assert isinstance(prim, SCH_PrimitivePolygon)
        z_counter += 1
        pmeta = poly_meta_map.get(prim.uuid)
        raw_id = str(pmeta["raw_id"]) if isinstance(pmeta, dict) and pmeta.get("raw_id") else _next_id("poly")
        closed = bool(pmeta.get("closed", True)) if isinstance(pmeta, dict) else True
        payload = {
            "partId": "",
            "groupId": "",
            "locked": False,
            "zIndex": z_counter,
            "points": [
                {"x": _round_coord(mm_to_sch(pt.x)), "y": _round_coord(mm_to_sch_y(pt.y, y_down=y_down))}
                for pt in prim.points
            ],
            "closed": closed,
            "startShape": None,
            "endShape": None,
            **_v3_line_style_fields(prim.stroke_width, prim.filled),
        }
        _v3_apply_y_axis_marker(payload, y_down=y_down)
        _emit("POLY", raw_id, payload)

    rect_meta_map: dict[str, Any] = meta.get("rect_meta", {})
    for prim in doc.list_primitives("rectangle"):
        assert isinstance(prim, SCH_PrimitiveRectangle)
        z_counter += 1
        rmeta = rect_meta_map.get(prim.uuid)
        raw_id = str(rmeta["raw_id"]) if isinstance(rmeta, dict) and rmeta.get("raw_id") else _next_id("rect")
        rx = float(rmeta.get("rx", 0.0)) if isinstance(rmeta, dict) else 0.0
        ry = float(rmeta.get("ry", 0.0)) if isinstance(rmeta, dict) else 0.0
        payload = {
            "partId": "",
            "groupId": "",
            "locked": False,
            "zIndex": z_counter,
            "dotX1": _round_coord(mm_to_sch(prim.x)),
            "dotY1": _round_coord(mm_to_sch_y(prim.y, y_down=y_down)),
            "dotX2": _round_coord(mm_to_sch(prim.x + prim.width)),
            "dotY2": _round_coord(mm_to_sch_y(prim.y + prim.height, y_down=y_down)),
            "radiusX": _round_coord(rx),
            "radiusY": _round_coord(ry),
            "rotation": 0,
            **_v3_line_style_fields(prim.stroke_width, prim.filled),
        }
        _v3_apply_y_axis_marker(payload, y_down=y_down)
        _emit("RECT", raw_id, payload)

    circle_meta_map: dict[str, Any] = meta.get("circle_meta", {})
    for prim in doc.list_primitives("circle"):
        assert isinstance(prim, SCH_PrimitiveCircle)
        z_counter += 1
        cmeta = circle_meta_map.get(prim.uuid)
        raw_id = str(cmeta["raw_id"]) if isinstance(cmeta, dict) and cmeta.get("raw_id") else _next_id("circ")
        payload = {
            "partId": "",
            "groupId": "",
            "locked": False,
            "zIndex": z_counter,
            "centerX": _round_coord(mm_to_sch(prim.center.x)),
            "centerY": _round_coord(mm_to_sch_y(prim.center.y, y_down=y_down)),
            "radius": _round_coord(mm_to_sch(prim.radius)),
            **_v3_line_style_fields(prim.width, prim.filled),
        }
        _v3_apply_y_axis_marker(payload, y_down=y_down)
        _emit("CIRCLE", raw_id, payload)

    arc_meta_map: dict[str, Any] = meta.get("arc_meta", {})
    for prim in doc.list_primitives("arc"):
        assert isinstance(prim, SCH_PrimitiveArc)
        z_counter += 1
        ameta = arc_meta_map.get(prim.uuid)
        raw_id = str(ameta["raw_id"]) if isinstance(ameta, dict) and ameta.get("raw_id") else _next_id("arc")
        p1, p_mid, p2 = _arc_to_three_points_mm(prim)
        payload = {
            "partId": "",
            "groupId": "",
            "locked": False,
            "zIndex": z_counter,
            "startX": _round_coord(mm_to_sch(p1.x)),
            "startY": _round_coord(mm_to_sch_y(p1.y, y_down=y_down)),
            "referX": _round_coord(mm_to_sch(p_mid.x)),
            "referY": _round_coord(mm_to_sch_y(p_mid.y, y_down=y_down)),
            "endX": _round_coord(mm_to_sch(p2.x)),
            "endY": _round_coord(mm_to_sch_y(p2.y, y_down=y_down)),
            **_v3_line_style_fields(prim.width, False),
        }
        _v3_apply_y_axis_marker(payload, y_down=y_down)
        _emit("ARC", raw_id, payload)

    text_meta_map: dict[str, Any] = meta.get("text_meta", {})
    for prim in doc.list_primitives("text"):
        assert isinstance(prim, SCH_PrimitiveText)
        z_counter += 1
        tmeta = text_meta_map.get(prim.uuid)
        raw_id = str(tmeta["raw_id"]) if isinstance(tmeta, dict) and tmeta.get("raw_id") else _next_id("txt")
        fs_sch = (
            None
            if abs(prim.font_size - _DEFAULT_FONT_SIZE_MM) <= 1e-4
            else _round_coord(mm_to_sch(prim.font_size))
        )
        payload = {
            "partId": "",
            "groupId": "",
            "locked": False,
            "zIndex": z_counter,
            "x": _round_coord(mm_to_sch(prim.x)),
            "y": _round_coord(mm_to_sch_y(prim.y, y_down=y_down)),
            "rotation": _round_coord(prim.rotation),
            "value": prim.text,
            "color": None,
            "fillColor": None,
            "fontFamily": None,
            "fontSize": fs_sch,
            "fontWeight": None,
            "italic": None,
            "underline": None,
            "strikeout": None,
            "align": "LEFT_BOTTOM",
        }
        _v3_apply_y_axis_marker(payload, y_down=y_down)
        _emit("TEXT", raw_id, payload)

    # 9. Restore unmapped & skipped V3 records verbatim
    for raw_entry in meta.get("v3_unmapped_records", []):
        if isinstance(raw_entry, dict):
            _emit_preserved_raw(raw_entry)
    for raw_entry in meta.get("skipped_records", []):
        if isinstance(raw_entry, dict):
            _emit_preserved_raw(raw_entry)

    return {
        "doc_head": doc_head,
        "records": records_map,
        "ordered_records": ordered_records,
    }
