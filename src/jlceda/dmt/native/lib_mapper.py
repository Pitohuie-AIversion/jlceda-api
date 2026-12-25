"""Bidirectional EasyEDA Pro V2/V3 library (Symbol, Footprint, Device) mappers."""

from __future__ import annotations

import copy
import math
from collections.abc import Sequence
from typing import Any

from jlceda.core.geometry import BBox, Point2D
from jlceda.dmt.native.models import (
    NativeConversionWarning,
    arc_from_three_points,
    decode_v2_single_path,
    encode_v2_polyline_path,
    mm_to_pcb,
    mm_to_sch,
    mm_to_sch_y,
    pcb_to_mm,
    sanitize_uuid,
    sch_to_mm,
    sch_y_to_mm,
)
from jlceda.lib.models import (
    LIB_Classification,
    LIB_Device,
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_Symbol,
    LIB_SymbolPin,
    PadShape,
    PadType,
    PinElectricalType,
)
from jlceda.lib.registry import LIB_LibrariesList

_VIRTUAL_SYMBOL_TYPES = frozenset({18, 19, 20, 21, 22, 25, 31})
_SILKSCREEN_LAYERS = frozenset({3, 4})
_COURTYARD_LAYERS = frozenset({3, 4, 9, 10, 48})

_NATIVE_TO_PIN_ELECTRICAL: dict[str, PinElectricalType] = {
    "IN": PinElectricalType.INPUT,
    "INPUT": PinElectricalType.INPUT,
    "1N": PinElectricalType.INPUT,
    "OUT": PinElectricalType.OUTPUT,
    "OUTPUT": PinElectricalType.OUTPUT,
    "BI": PinElectricalType.BIDIRECTIONAL,
    "BIDIRECTIONAL": PinElectricalType.BIDIRECTIONAL,
    "IO": PinElectricalType.BIDIRECTIONAL,
    "I/O": PinElectricalType.BIDIRECTIONAL,
    "POWER": PinElectricalType.POWER_IN,
    "POWER_IN": PinElectricalType.POWER_IN,
    "PWR": PinElectricalType.POWER_IN,
    "PWR_IN": PinElectricalType.POWER_IN,
    "POWER_OUT": PinElectricalType.POWER_OUT,
    "PWR_OUT": PinElectricalType.POWER_OUT,
    "PASSIVE": PinElectricalType.PASSIVE,
    "PAS": PinElectricalType.PASSIVE,
    "OC": PinElectricalType.OPEN_COLLECTOR,
    "OPEN_COLLECTOR": PinElectricalType.OPEN_COLLECTOR,
    "OPEN_DRAIN": PinElectricalType.OPEN_COLLECTOR,
    "NC": PinElectricalType.NC,
    "NO_CONNECT": PinElectricalType.NC,
    "UNSPECIFIED": PinElectricalType.UNSPECIFIED,
    "UNDEFINED": PinElectricalType.UNSPECIFIED,
    "FREE": PinElectricalType.PASSIVE,
}

_PIN_ELECTRICAL_TO_NATIVE: dict[PinElectricalType, str] = {
    PinElectricalType.INPUT: "IN",
    PinElectricalType.OUTPUT: "OUT",
    PinElectricalType.BIDIRECTIONAL: "BI",
    PinElectricalType.POWER_IN: "POWER",
    PinElectricalType.POWER_OUT: "POWER_OUT",
    PinElectricalType.PASSIVE: "PASSIVE",
    PinElectricalType.OPEN_COLLECTOR: "OC",
    PinElectricalType.NC: "NC",
    PinElectricalType.UNSPECIFIED: "UNSPECIFIED",
}

_DEFAULT_FOOTPRINT_LAYERS: tuple[list[Any], ...] = (
    ["LAYER", 1, "TOP", "Top Layer", 3, "#ff0000", 1, "#7f0000", 1],
    ["LAYER", 2, "BOTTOM", "Bottom Layer", 3, "#0000ff", 1, "#00007f", 1],
    ["LAYER", 3, "TOP_SILK", "Top Silkscreen Layer", 3, "#ffcc00", 1, "#7f6600", 1],
    ["LAYER", 4, "BOT_SILK", "Bottom Silkscreen Layer", 3, "#66cc33", 1, "#336619", 1],
    ["LAYER", 5, "TOP_SOLDER_MASK", "Top Solder Mask Layer", 3, "#800080", 1, "#400040", 1],
    ["LAYER", 6, "BOT_SOLDER_MASK", "Bottom Solder Mask Layer", 3, "#aa00ff", 1, "#55007f", 1],
    ["LAYER", 7, "TOP_PASTE_MASK", "Top Paste Mask Layer", 3, "#808080", 1, "#404040", 1],
    ["LAYER", 8, "BOT_PASTE_MASK", "Bottom Paste Mask Layer", 3, "#800000", 1, "#400000", 1],
    ["LAYER", 9, "TOP_ASSEMBLY", "Top Assembly Layer", 3, "#33cc99", 1, "#19664c", 1],
    ["LAYER", 10, "BOT_ASSEMBLY", "Bottom Assembly Layer", 3, "#5555ff", 1, "#2a2a7f", 1],
    ["LAYER", 11, "OUTLINE", "Board Outline Layer", 3, "#ff00ff", 1, "#7f007f", 1],
    ["LAYER", 12, "MULTI", "Multi-Layer", 3, "#c0c0c0", 1, "#606060", 1],
    ["LAYER", 13, "DOCUMENT", "Document Layer", 3, "#ffffff", 1, "#7f7f7f", 1],
)


def _round_num(value: float, digits: int = 4) -> float:
    rounded = round(float(value), digits)
    return 0.0 if rounded == 0.0 else rounded


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    numeric = float(value)
    return numeric if math.isfinite(numeric) else default


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(round(value))
    return default


def _map_pin_electrical(
    raw_value: Any,
    *,
    source: str,
    record_id: str,
    warnings: list[NativeConversionWarning],
) -> PinElectricalType:
    if raw_value is None:
        return PinElectricalType.PASSIVE
    key = str(raw_value).strip().upper()
    if not key:
        return PinElectricalType.PASSIVE
    mapped = _NATIVE_TO_PIN_ELECTRICAL.get(key)
    if mapped is not None:
        return mapped
    warnings.append(
        NativeConversionWarning(
            code="UNKNOWN_PIN_ELECTRICAL_TYPE",
            message=f"Unrecognized native pin electrical type {raw_value!r}; defaulted to PASSIVE",
            source=source,
            record_tag="PIN",
            record_id=record_id,
        )
    )
    return PinElectricalType.PASSIVE


def _clean_designator_prefix(raw_designator: str | None, symbol_type: int) -> str:
    if raw_designator:
        cleaned = raw_designator.strip().rstrip("?").strip()
        if cleaned:
            return cleaned
    if symbol_type == 18:
        return "PWR"
    if symbol_type == 19:
        return "NET"
    return "U"


def _infer_classification(
    prefix: str,
    name: str,
    description: str,
    symbol_type: int,
) -> LIB_Classification:
    if symbol_type == 18:
        return LIB_Classification.POWER
    upper_prefix = prefix.upper()
    if upper_prefix.startswith(("R", "RP", "RV", "RT", "RN")):
        return LIB_Classification.RESISTOR
    if upper_prefix.startswith(("C", "CP", "EC")):
        return LIB_Classification.CAPACITOR
    if upper_prefix.startswith(("L", "FB", "T")):
        return LIB_Classification.INDUCTOR
    if upper_prefix.startswith(("D", "LED", "TVS", "ESD", "ZD")):
        return LIB_Classification.DIODE
    if upper_prefix.startswith(("Q", "M", "MOS", "VT")):
        return LIB_Classification.TRANSISTOR
    if upper_prefix.startswith(("U", "IC")):
        return LIB_Classification.IC
    if upper_prefix.startswith(("J", "P", "CN", "CON", "H", "USB", "DC", "BT", "X")):
        return LIB_Classification.CONNECTOR
    if upper_prefix.startswith(("PWR", "VCC", "GND")):
        return LIB_Classification.POWER
    if upper_prefix.startswith(("SW", "K", "S", "MH", "FID", "HOLE", "MK")):
        return LIB_Classification.MECHANICAL

    haystack = f"{name} {description}".lower()
    if any(tok in haystack for tok in ("resistor", "电阻")):
        return LIB_Classification.RESISTOR
    if any(tok in haystack for tok in ("capacitor", "电容")):
        return LIB_Classification.CAPACITOR
    if any(tok in haystack for tok in ("inductor", "电感")):
        return LIB_Classification.INDUCTOR
    if any(tok in haystack for tok in ("diode", "led", "二极管", "发光")):
        return LIB_Classification.DIODE
    if any(tok in haystack for tok in ("mosfet", "transistor", "三极管", "场效应")):
        return LIB_Classification.TRANSISTOR
    if any(tok in haystack for tok in ("connector", "header", "socket", "usb", "接插件", "排针")):
        return LIB_Classification.CONNECTOR
    return LIB_Classification.OTHER


def _disambiguate_label(
    raw_label: str,
    used: set[str],
    fallback_prefix: str,
    counter_start: int,
) -> tuple[str, bool]:
    base = raw_label.strip() if raw_label else ""
    if not base:
        idx = counter_start
        while f"{fallback_prefix}{idx}" in used:
            idx += 1
        label = f"{fallback_prefix}{idx}"
        used.add(label)
        return (label, True)
    if base not in used:
        used.add(base)
        return (base, False)
    dup = 2
    while f"{base}__{dup}" in used:
        dup += 1
    label = f"{base}__{dup}"
    used.add(label)
    return (label, True)


def _iter_v3_records(v3_doc: dict[str, Any]) -> list[dict[str, Any]]:
    ordered = v3_doc.get("ordered_records")
    if isinstance(ordered, list):
        result: list[dict[str, Any]] = []
        for item in ordered:
            if not isinstance(item, dict):
                continue
            payload = item["data"] if "data" in item else item.get("inner", {})
            result.append(
                {
                    "type": str(item.get("type", "")),
                    "id": str(item.get("id", "")),
                    "ticket": item.get("ticket", 0),
                    "data": payload if isinstance(payload, dict) else {},
                }
            )
        return result
    records_map = v3_doc.get("records", {})
    if isinstance(records_map, dict):
        return [
            {
                "type": str(key[0]),
                "id": str(key[1]),
                "ticket": idx,
                "data": val if isinstance(val, dict) else {},
            }
            for idx, (key, val) in enumerate(records_map.items(), start=1)
        ]
    return []


def _extract_bbox_from_points(points: Sequence[tuple[float, float]]) -> BBox | None:
    if not points:
        return None
    xs = [pt[0] for pt in points]
    ys = [pt[1] for pt in points]
    return BBox(min_x=min(xs), min_y=min(ys), max_x=max(xs), max_y=max(ys))


def _pad_bbox_corners(x: float, y: float, w: float, h: float, rot_deg: float) -> list[tuple[float, float]]:
    hw = 0.5 * w
    hh = 0.5 * h
    rad = math.radians(rot_deg)
    cos_t = math.cos(rad)
    sin_t = math.sin(rad)
    corners: list[tuple[float, float]] = []
    for dx, dy in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)):
        rx = x + dx * cos_t - dy * sin_t
        ry = y + dx * sin_t + dy * cos_t
        corners.append((rx, ry))
    return corners


def _decode_pad_def_v2(
    pad_def: Any,
    *,
    source: str,
    record_id: str,
    warnings: list[NativeConversionWarning],
) -> tuple[PadShape, float, float, dict[str, Any]]:
    meta: dict[str, Any] = {}
    if not isinstance(pad_def, list) or not pad_def:
        return (PadShape.RECT, 0.0, 0.0, meta)

    shape_tag = str(pad_def[0]).upper()
    meta["raw_pad_def"] = copy.deepcopy(pad_def)

    if shape_tag == "RECT" and len(pad_def) >= 3:
        w = abs(pcb_to_mm(_safe_float(pad_def[1], 0.0)))
        h = abs(pcb_to_mm(_safe_float(pad_def[2], 0.0)))
        if len(pad_def) >= 4:
            meta["corner_radius_mm"] = abs(pcb_to_mm(_safe_float(pad_def[3], 0.0)))
        return (PadShape.RECT, w, h, meta)

    if shape_tag == "ELLIPSE" and len(pad_def) >= 3:
        w = abs(pcb_to_mm(_safe_float(pad_def[1], 0.0)))
        h = abs(pcb_to_mm(_safe_float(pad_def[2], 0.0)))
        shape = PadShape.ROUND if abs(w - h) <= 1e-6 else PadShape.OVAL
        return (shape, w, h, meta)

    if shape_tag == "OVAL" and len(pad_def) >= 3:
        w = abs(pcb_to_mm(_safe_float(pad_def[1], 0.0)))
        h = abs(pcb_to_mm(_safe_float(pad_def[2], 0.0)))
        return (PadShape.OVAL, w, h, meta)

    if shape_tag in ("POLY", "POLYGON") and len(pad_def) >= 2:
        pts, _ = decode_v2_single_path(pad_def[1], to_mm_fn=pcb_to_mm)
        if pts:
            xs = [pt.x for pt in pts]
            ys = [pt.y for pt in pts]
            w = max(xs) - min(xs)
            h = max(ys) - min(ys)
        else:
            w, h = 1.0, 1.0
        w = w if w > 1e-6 else 1.0
        h = h if h > 1e-6 else 1.0
        warnings.append(
            NativeConversionWarning(
                code="POLYGON_PAD_ENVELOPE",
                message=f"Polygon pad {record_id!r} approximated by bounding box ({w:.3f}x{h:.3f} mm); exact polygon preserved in metadata",
                source=source,
                record_tag="PAD",
                record_id=record_id,
            )
        )
        return (PadShape.POLYGON, w, h, meta)

    warnings.append(
        NativeConversionWarning(
            code="UNSUPPORTED_PAD_SHAPE",
            message=f"Unsupported pad shape {shape_tag!r}; defaulted to RECT",
            source=source,
            record_tag="PAD",
            record_id=record_id,
        )
    )
    return (PadShape.RECT, 1.0, 1.0, meta)


def _decode_hole_and_pad_type(
    hole_def: Any,
    plated: bool,
    width_mm: float,
    height_mm: float,
    *,
    source: str,
    record_id: str,
    warnings: list[NativeConversionWarning],
) -> tuple[PadType, float, float, float, dict[str, Any]]:
    meta: dict[str, Any] = {}
    drill_mm = 0.0
    has_hole = False

    if isinstance(hole_def, list) and len(hole_def) >= 3:
        h_type = str(hole_def[0]).upper()
        hw = abs(pcb_to_mm(_safe_float(hole_def[1], 0.0)))
        hh = abs(pcb_to_mm(_safe_float(hole_def[2], 0.0)))
        meta["raw_hole_def"] = copy.deepcopy(hole_def)
        if hw > 1e-9 or hh > 1e-9:
            has_hole = True
            if h_type == "SLOT":
                # EasyEDA Pro THoleDef: width=slot length, height=slot diameter.
                drill_mm = min(hw, hh) if (hw > 1e-9 and hh > 1e-9) else max(hw, hh)
                warnings.append(
                    NativeConversionWarning(
                        code="SLOTTED_PAD_DRILL",
                        message=f"Slotted pad drill ({hw:.3f}x{hh:.3f} mm) mapped to circular drill {drill_mm:.3f} mm; slot preserved in metadata",
                        source=source,
                        record_tag="PAD",
                        record_id=record_id,
                    )
                )
            else:
                drill_mm = min(hw, hh) if (hw > 1e-9 and hh > 1e-9) else max(hw, hh)
    elif isinstance(hole_def, dict):
        h_type = str(hole_def.get("holeType", "ROUND")).upper()
        hw = abs(pcb_to_mm(_safe_float(hole_def.get("width"), 0.0)))
        hh = abs(pcb_to_mm(_safe_float(hole_def.get("height"), 0.0)))
        meta["raw_hole_def"] = copy.deepcopy(hole_def)
        if hw > 1e-9 or hh > 1e-9:
            has_hole = True
            if h_type == "SLOT":
                drill_mm = min(hw, hh) if (hw > 1e-9 and hh > 1e-9) else max(hw, hh)
                warnings.append(
                    NativeConversionWarning(
                        code="SLOTTED_PAD_DRILL",
                        message=f"Slotted pad drill ({hw:.3f}x{hh:.3f} mm) mapped to circular drill {drill_mm:.3f} mm; slot preserved in metadata",
                        source=source,
                        record_tag="PAD",
                        record_id=record_id,
                    )
                )
            else:
                drill_mm = min(hw, hh) if (hw > 1e-9 and hh > 1e-9) else max(hw, hh)

    w = width_mm
    h = height_mm
    if not has_hole or drill_mm <= 1e-9:
        if w <= 1e-9:
            w = 0.5
        if h <= 1e-9:
            h = 0.5
        return (PadType.SMD, 0.0, w, h, meta)

    if not plated:
        if w <= 1e-9:
            w = drill_mm
        if h <= 1e-9:
            h = drill_mm
        return (PadType.NPTH, drill_mm, w, h, meta)

    # Plated THT pad: LIB_FootprintPad enforces 0 < drill_diameter < min(width, height).
    if w <= 1e-9 and h <= 1e-9:
        # Pure hole marked plated without copper pad definition -> treat as NPTH safely.
        warnings.append(
            NativeConversionWarning(
                code="PLATED_PAD_WITHOUT_COPPER",
                message=f"Pad {record_id!r} has drill {drill_mm:.3f} mm but zero copper pad; imported as NPTH",
                source=source,
                record_tag="PAD",
                record_id=record_id,
            )
        )
        return (PadType.NPTH, drill_mm, drill_mm, drill_mm, meta)

    if w <= 1e-9:
        w = max(h, drill_mm * 1.2)
    if h <= 1e-9:
        h = max(w, drill_mm * 1.2)

    min_dim = min(w, h)
    if drill_mm >= min_dim:
        clamped = min_dim * 0.9
        warnings.append(
            NativeConversionWarning(
                code="THT_DRILL_CLAMPED",
                message=(
                    f"THT pad {record_id!r} drill ({drill_mm:.3f} mm) >= pad size ({min_dim:.3f} mm); "
                    f"clamped drill to {clamped:.3f} mm (raw hole preserved in metadata)"
                ),
                source=source,
                record_tag="PAD",
                record_id=record_id,
            )
        )
        drill_mm = clamped

    return (PadType.THT, drill_mm, w, h, meta)


def import_v2_symbol(
    sym_uuid: str,
    sym_meta: dict[str, Any],
    records: Sequence[list[Any]],
    *,
    warnings: list[NativeConversionWarning],
) -> tuple[LIB_Symbol, dict[str, Any]]:
    """Convert V2 EasyEDA Pro symbol JSONL records into a LIB_Symbol plus raw metadata."""
    clean_uuid = sanitize_uuid(sym_uuid, prefix="sym")
    source_label = f"symbol:{sym_uuid}"

    symbol_type = _safe_int(sym_meta.get("type"), 2)
    head_dict: dict[str, Any] = {}
    part_record: list[Any] | None = None
    styles: list[list[Any]] = []
    unmapped_records: list[list[Any]] = []
    pin_records: list[list[Any]] = []
    attrs_by_parent: dict[str, dict[str, str]] = {}
    raw_attr_records: list[list[Any]] = []
    graphics: list[dict[str, Any]] = []

    for rec in records:
        if not rec or not isinstance(rec[0], str):
            continue
        tag = rec[0]
        if tag == "DOCTYPE":
            continue
        if tag == "HEAD":
            if len(rec) >= 2 and isinstance(rec[1], dict):
                head_dict = copy.deepcopy(rec[1])
                if "symbolType" in head_dict:
                    symbol_type = _safe_int(head_dict["symbolType"], symbol_type)
            continue
        if tag == "PART":
            part_record = copy.deepcopy(rec)
            continue
        if tag in ("LINESTYLE", "FONTSTYLE"):
            styles.append(copy.deepcopy(rec))
            continue
        if tag == "ATTR":
            raw_attr_records.append(copy.deepcopy(rec))
            parent_id = "" if len(rec) < 3 or rec[2] is None else str(rec[2])
            if len(rec) >= 5 and rec[3] is not None:
                key = str(rec[3])
                val = "" if rec[4] is None else str(rec[4])
                attrs_by_parent.setdefault(parent_id, {})[key] = val
            continue
        if tag == "PIN":
            pin_records.append(rec)
            continue
        if tag == "POLY" and len(rec) >= 4 and isinstance(rec[2], list):
            flat = rec[2]
            pts = [
                [sch_to_mm(_safe_float(flat[i])), sch_to_mm(_safe_float(flat[i + 1]))]
                for i in range(0, len(flat) - 1, 2)
            ]
            graphics.append(
                {
                    "type": "poly",
                    "id": str(rec[1]),
                    "points": pts,
                    "closed": bool(rec[3]),
                    "style_id": str(rec[4]) if len(rec) > 4 and rec[4] is not None else "st1",
                }
            )
            continue
        if tag == "RECT" and len(rec) >= 6:
            graphics.append(
                {
                    "type": "rect",
                    "id": str(rec[1]),
                    "x1": sch_to_mm(_safe_float(rec[2])),
                    "y1": sch_to_mm(_safe_float(rec[3])),
                    "x2": sch_to_mm(_safe_float(rec[4])),
                    "y2": sch_to_mm(_safe_float(rec[5])),
                    "rx": sch_to_mm(_safe_float(rec[6])) if len(rec) > 6 else 0.0,
                    "ry": sch_to_mm(_safe_float(rec[7])) if len(rec) > 7 else 0.0,
                    "rotation": _safe_float(rec[8]) if len(rec) > 8 else 0.0,
                    "style_id": str(rec[9]) if len(rec) > 9 and rec[9] is not None else "st1",
                }
            )
            continue
        if tag == "CIRCLE" and len(rec) >= 5:
            graphics.append(
                {
                    "type": "circle",
                    "id": str(rec[1]),
                    "cx": sch_to_mm(_safe_float(rec[2])),
                    "cy": sch_to_mm(_safe_float(rec[3])),
                    "r": abs(sch_to_mm(_safe_float(rec[4]))),
                    "style_id": str(rec[5]) if len(rec) > 5 and rec[5] is not None else "st1",
                }
            )
            continue
        if tag == "ARC" and len(rec) >= 8:
            p1 = Point2D(x=sch_to_mm(_safe_float(rec[2])), y=sch_to_mm(_safe_float(rec[3])))
            pm = Point2D(x=sch_to_mm(_safe_float(rec[4])), y=sch_to_mm(_safe_float(rec[5])))
            p2 = Point2D(x=sch_to_mm(_safe_float(rec[6])), y=sch_to_mm(_safe_float(rec[7])))
            arc_entry: dict[str, Any] = {
                "type": "arc",
                "id": str(rec[1]),
                "start": [p1.x, p1.y],
                "refer": [pm.x, pm.y],
                "end": [p2.x, p2.y],
                "style_id": str(rec[8]) if len(rec) > 8 and rec[8] is not None else "st1",
            }
            arc_geom = arc_from_three_points(p1, pm, p2)
            if arc_geom is not None:
                center, radius, start_deg, end_deg = arc_geom
                arc_entry["center"] = [center.x, center.y]
                arc_entry["radius"] = radius
                arc_entry["start_deg"] = start_deg
                arc_entry["end_deg"] = end_deg
            graphics.append(arc_entry)
            continue
        if tag == "TEXT" and len(rec) >= 6:
            graphics.append(
                {
                    "type": "text",
                    "id": str(rec[1]),
                    "x": sch_to_mm(_safe_float(rec[2])),
                    "y": sch_to_mm(_safe_float(rec[3])),
                    "rotation": _safe_float(rec[4]),
                    "text": "" if rec[5] is None else str(rec[5]),
                    "style_id": str(rec[6]) if len(rec) > 6 and rec[6] is not None else "st2",
                }
            )
            continue

        unmapped_records.append(copy.deepcopy(rec))

    sym_attrs: dict[str, str] = {}
    for root_key in ("", "$$root"):
        sym_attrs.update(attrs_by_parent.get(root_key, {}))
    part_name = str(part_record[1]) if part_record and len(part_record) >= 2 and part_record[1] else ""
    if part_name and part_name in attrs_by_parent:
        sym_attrs.update(attrs_by_parent[part_name])

    raw_name = (
        sym_meta.get("display_title")
        or sym_meta.get("title")
        or sym_attrs.get("Symbol")
        or part_name
        or f"SYM_{clean_uuid[:8]}"
    )
    name = str(raw_name).strip() or f"SYM_{clean_uuid[:8]}"
    designator_prefix = _clean_designator_prefix(sym_attrs.get("Designator"), symbol_type)
    global_net = sym_attrs.get("Global Net Name", "").strip() or None

    pins: list[LIB_SymbolPin] = []
    used_pin_numbers: set[str] = set()
    pin_number_map: dict[str, str] = {}
    pin_meta: dict[str, dict[str, Any]] = {}

    for idx, rec in enumerate(pin_records, start=1):
        if len(rec) < 8:
            warnings.append(
                NativeConversionWarning(
                    code="MALFORMED_PIN_RECORD",
                    message=f"Skipping malformed V2 PIN record with {len(rec)} elements",
                    source=source_label,
                    record_tag="PIN",
                    record_id=str(rec[1]) if len(rec) > 1 else "",
                )
            )
            continue
        pin_id = str(rec[1])
        p_attrs = attrs_by_parent.get(pin_id, {})
        raw_num = p_attrs.get("NUMBER") or p_attrs.get("Pin Number") or ""
        if not raw_num.strip():
            pin_idx_val = rec[3]
            raw_num = str(pin_idx_val) if pin_idx_val not in (None, "") else str(idx)

        pin_num, was_changed = _disambiguate_label(raw_num, used_pin_numbers, "P", idx)
        if was_changed:
            warnings.append(
                NativeConversionWarning(
                    code="DUPLICATE_PIN_NUMBER",
                    message=f"Symbol {name!r} pin {raw_num!r} disambiguated to {pin_num!r}",
                    source=source_label,
                    record_tag="PIN",
                    record_id=pin_id,
                )
            )
        pin_number_map[pin_num] = raw_num

        raw_pin_name = p_attrs.get("NAME") or p_attrs.get("Pin Name") or pin_num
        pin_name = raw_pin_name.strip() or pin_num
        elec_type = _map_pin_electrical(
            p_attrs.get("Pin Type"),
            source=source_label,
            record_id=pin_id,
            warnings=warnings,
        )
        raw_length = _safe_float(rec[6], 10.0)
        if raw_length < 0.0:
            warnings.append(
                NativeConversionWarning(
                    code="NEGATIVE_PIN_LENGTH",
                    message=f"Pin {pin_num!r} has negative length {raw_length}; taking absolute value",
                    source=source_label,
                    record_tag="PIN",
                    record_id=pin_id,
                )
            )
        pin_len_mm = abs(sch_to_mm(raw_length))
        pins.append(
            LIB_SymbolPin(
                pin_number=pin_num,
                pin_name=pin_name,
                electrical_type=elec_type,
                x=sch_to_mm(_safe_float(rec[4])),
                y=sch_to_mm(_safe_float(rec[5])),
                rotation=_safe_float(rec[7]),
                length=pin_len_mm,
                net_override=global_net if symbol_type == 18 else None,
            )
        )
        pin_meta[pin_num] = {
            "id": pin_id,
            "display": rec[2],
            "pin_index": rec[3],
            "color": rec[8] if len(rec) > 8 else None,
            "pin_shape": rec[9] if len(rec) > 9 else 0,
            "locked": rec[10] if len(rec) > 10 else 0,
        }

    properties = {str(k): str(v) for k, v in sym_attrs.items()}
    symbol = LIB_Symbol(
        uuid=clean_uuid,
        name=name,
        designator_prefix=designator_prefix,
        pins=pins,
        graphics=graphics,
        properties=properties,
    )
    raw_extra: dict[str, Any] = {
        "original_uuid": sym_uuid,
        "original_name": name,
        "symbol_type": symbol_type,
        "meta": copy.deepcopy(sym_meta),
        "head": head_dict,
        "part": part_record,
        "styles": styles,
        "pin_number_map": pin_number_map,
        "pin_meta": pin_meta,
        "unmapped_records": unmapped_records,
        "raw_attr_records": raw_attr_records,
    }
    return (symbol, raw_extra)


def export_v2_symbol(
    symbol: LIB_Symbol,
    raw_extra: dict[str, Any] | None = None,
) -> list[list[Any]]:
    """Export a LIB_Symbol (and optional preserved raw_extra) to V2 .esym JSONL records."""
    extra = raw_extra or {}
    symbol_type = _safe_int(extra.get("symbol_type"), 2)
    if symbol_type == 2 and any(pin.net_override for pin in symbol.pins):
        symbol_type = 18

    head = copy.deepcopy(extra.get("head")) if isinstance(extra.get("head"), dict) else {}
    head.setdefault("originX", 0)
    head.setdefault("originY", 0)
    head.setdefault("version", "2.1.20")
    head["symbolType"] = symbol_type

    records: list[list[Any]] = [
        ["DOCTYPE", "SYMBOL", "1.0"],
        ["HEAD", head],
    ]

    preserved_styles = extra.get("styles")
    if isinstance(preserved_styles, list) and preserved_styles:
        for style_rec in preserved_styles:
            records.append(copy.deepcopy(style_rec))
    else:
        records.append(["LINESTYLE", "st1", None, None, None, None])
        records.append(["FONTSTYLE", "st2", None, None, None, None, None, None, None, None, None, 0])

    # Compute PART BBOX in native 10-mil units
    bbox_pts: list[tuple[float, float]] = [
        (mm_to_sch(pin.x), mm_to_sch(pin.y)) for pin in symbol.pins
    ]
    for g in symbol.graphics:
        g_type = g.get("type")
        if g_type == "poly":
            for pt in g.get("points", []):
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    bbox_pts.append((mm_to_sch(_safe_float(pt[0])), mm_to_sch(_safe_float(pt[1]))))
        elif g_type == "rect":
            bbox_pts.append((mm_to_sch(_safe_float(g.get("x1"))), mm_to_sch(_safe_float(g.get("y1")))))
            bbox_pts.append((mm_to_sch(_safe_float(g.get("x2"))), mm_to_sch(_safe_float(g.get("y2")))))
        elif g_type == "circle":
            cx = mm_to_sch(_safe_float(g.get("cx")))
            cy = mm_to_sch(_safe_float(g.get("cy")))
            r = mm_to_sch(_safe_float(g.get("r")))
            bbox_pts.extend(((cx - r, cy - r), (cx + r, cy + r)))

    if isinstance(extra.get("part"), list) and len(extra["part"]) >= 2:
        records.append(copy.deepcopy(extra["part"]))
    else:
        if bbox_pts:
            xs = [pt[0] for pt in bbox_pts]
            ys = [pt[1] for pt in bbox_pts]
            bbox = [_round_num(min(xs)), _round_num(min(ys)), _round_num(max(xs)), _round_num(max(ys))]
        else:
            bbox = [-10, -10, 10, 10]
        display_name = str(extra.get("original_name") or symbol.properties.get("_original_name") or symbol.name)
        records.append(["PART", f"{display_name}.1", {"BBOX": bbox}])

    elem_idx = 1

    def _next_id() -> str:
        nonlocal elem_idx
        eid = f"e{elem_idx}"
        elem_idx += 1
        return eid

    emitted_keys: set[str] = set()
    display_sym_name = str(extra.get("original_name") or symbol.properties.get("_original_name") or symbol.name)
    designator_val = (
        symbol.designator_prefix
        if symbol.designator_prefix.endswith("?")
        else f"{symbol.designator_prefix}?"
    )

    sym_attrs_out: dict[str, str] = {
        "Symbol": display_sym_name,
        "Designator": designator_val,
    }
    for k, v in symbol.properties.items():
        if k.startswith("_"):
            continue
        sym_attrs_out[k] = v
    first_net_override = next((p.net_override for p in symbol.pins if p.net_override), None)
    if first_net_override and "Global Net Name" not in sym_attrs_out:
        sym_attrs_out["Global Net Name"] = first_net_override

    for key, val in sym_attrs_out.items():
        emitted_keys.add(key)
        records.append(["ATTR", _next_id(), "", key, val, 0, 0, None, None, 0, "st2", 0])

    pin_number_map = extra.get("pin_number_map") if isinstance(extra.get("pin_number_map"), dict) else {}
    pin_meta_map = extra.get("pin_meta") if isinstance(extra.get("pin_meta"), dict) else {}

    for idx, pin in enumerate(symbol.pins):
        p_meta = pin_meta_map.get(pin.pin_number, {})
        pin_id = str(p_meta.get("id") or _next_id())
        orig_num = str(pin_number_map.get(pin.pin_number, pin.pin_number))
        records.append(
            [
                "PIN",
                pin_id,
                _safe_int(p_meta.get("display"), 1),
                _safe_int(p_meta.get("pin_index"), idx),
                _round_num(mm_to_sch(pin.x)),
                _round_num(mm_to_sch(pin.y)),
                _round_num(mm_to_sch(pin.length)),
                _round_num(pin.rotation),
                p_meta.get("color", None),
                _safe_int(p_meta.get("pin_shape"), 0),
                _safe_int(p_meta.get("locked"), 0),
                1,
            ]
        )
        records.append(["ATTR", _next_id(), pin_id, "NAME", pin.pin_name, 0, 1, None, None, 0, "st2", 0])
        records.append(["ATTR", _next_id(), pin_id, "NUMBER", orig_num, 0, 1, None, None, 0, "st2", 0])
        records.append(
            [
                "ATTR",
                _next_id(),
                pin_id,
                "Pin Type",
                _PIN_ELECTRICAL_TO_NATIVE.get(pin.electrical_type, "PASSIVE"),
                0,
                0,
                None,
                None,
                0,
                "st2",
                0,
            ]
        )

    for g in symbol.graphics:
        g_type = g.get("type")
        g_id = str(g.get("id") or _next_id())
        style_id = str(g.get("style_id") or "st1")
        if g_type == "poly":
            flat: list[float] = []
            for pt in g.get("points", []):
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    flat.append(_round_num(mm_to_sch(_safe_float(pt[0]))))
                    flat.append(_round_num(mm_to_sch(_safe_float(pt[1]))))
            if len(flat) >= 4:
                records.append(["POLY", g_id, flat, bool(g.get("closed", False)), style_id, 0])
        elif g_type == "rect":
            records.append(
                [
                    "RECT",
                    g_id,
                    _round_num(mm_to_sch(_safe_float(g.get("x1")))),
                    _round_num(mm_to_sch(_safe_float(g.get("y1")))),
                    _round_num(mm_to_sch(_safe_float(g.get("x2")))),
                    _round_num(mm_to_sch(_safe_float(g.get("y2")))),
                    _round_num(mm_to_sch(_safe_float(g.get("rx")))),
                    _round_num(mm_to_sch(_safe_float(g.get("ry")))),
                    _round_num(_safe_float(g.get("rotation"))),
                    style_id,
                    0,
                ]
            )
        elif g_type == "circle":
            records.append(
                [
                    "CIRCLE",
                    g_id,
                    _round_num(mm_to_sch(_safe_float(g.get("cx")))),
                    _round_num(mm_to_sch(_safe_float(g.get("cy")))),
                    _round_num(mm_to_sch(_safe_float(g.get("r")))),
                    style_id,
                    0,
                ]
            )
        elif g_type == "arc":
            st = g.get("start", [0.0, 0.0])
            rf = g.get("refer", [0.0, 0.0])
            en = g.get("end", [0.0, 0.0])
            records.append(
                [
                    "ARC",
                    g_id,
                    _round_num(mm_to_sch(_safe_float(st[0]))),
                    _round_num(mm_to_sch(_safe_float(st[1]))),
                    _round_num(mm_to_sch(_safe_float(rf[0]))),
                    _round_num(mm_to_sch(_safe_float(rf[1]))),
                    _round_num(mm_to_sch(_safe_float(en[0]))),
                    _round_num(mm_to_sch(_safe_float(en[1]))),
                    style_id,
                    0,
                ]
            )
        elif g_type == "text":
            records.append(
                [
                    "TEXT",
                    g_id,
                    _round_num(mm_to_sch(_safe_float(g.get("x")))),
                    _round_num(mm_to_sch(_safe_float(g.get("y")))),
                    _round_num(_safe_float(g.get("rotation"))),
                    str(g.get("text", "")),
                    str(g.get("style_id") or "st2"),
                    0,
                ]
            )

    for unmapped in extra.get("unmapped_records", []):
        if isinstance(unmapped, list):
            records.append(copy.deepcopy(unmapped))

    return records


def import_v2_footprint(
    fp_uuid: str,
    fp_meta: dict[str, Any],
    records: Sequence[list[Any]],
    *,
    warnings: list[NativeConversionWarning],
) -> tuple[LIB_Footprint, dict[str, Any]]:
    """Convert V2 EasyEDA Pro footprint JSONL records into a LIB_Footprint plus raw metadata."""
    clean_uuid = sanitize_uuid(fp_uuid, prefix="fp")
    source_label = f"footprint:{fp_uuid}"

    raw_name = fp_meta.get("display_title") or fp_meta.get("title") or f"FP_{clean_uuid[:8]}"
    name = str(raw_name).strip() or f"FP_{clean_uuid[:8]}"

    pads: list[LIB_FootprintPad] = []
    silkscreen: list[dict[str, Any]] = []
    courtyard_pts: list[tuple[float, float]] = []
    used_pad_numbers: set[str] = set()
    pad_number_map: dict[str, str] = {}
    pad_meta: dict[str, dict[str, Any]] = {}
    layer_records: list[list[Any]] = []
    canvas_record: list[Any] | None = None
    unmapped_records: list[list[Any]] = []
    step_model: str | None = None

    mech_counter = 1
    for rec in records:
        if not rec or not isinstance(rec[0], str):
            continue
        tag = rec[0]
        if tag == "DOCTYPE":
            continue
        if tag == "CANVAS":
            canvas_record = copy.deepcopy(rec)
            continue
        if tag == "LAYER":
            layer_records.append(copy.deepcopy(rec))
            continue
        if tag == "ATTR":
            if len(rec) >= 9 and str(rec[7]) in ("3D Model", "3D Model Title") and rec[8]:
                step_model = str(rec[8])
            unmapped_records.append(copy.deepcopy(rec))
            continue
        if tag == "PAD":
            if len(rec) < 11:
                warnings.append(
                    NativeConversionWarning(
                        code="MALFORMED_PAD_RECORD",
                        message=f"Skipping malformed V2 PAD record with {len(rec)} elements",
                        source=source_label,
                        record_tag="PAD",
                        record_id=str(rec[1]) if len(rec) > 1 else "",
                    )
                )
                continue
            pad_id = str(rec[1])
            layer_id = _safe_int(rec[4], 1)
            raw_pad_num = "" if rec[5] is None else str(rec[5]).strip()
            pad_num, was_changed = _disambiguate_label(raw_pad_num, used_pad_numbers, "M", mech_counter)
            if not raw_pad_num:
                mech_counter += 1
                warnings.append(
                    NativeConversionWarning(
                        code="UNNUMBERED_PAD",
                        message=f"Footprint {name!r} mechanical pad {pad_id!r} assigned pad_number {pad_num!r}",
                        source=source_label,
                        record_tag="PAD",
                        record_id=pad_id,
                    )
                )
            elif was_changed:
                warnings.append(
                    NativeConversionWarning(
                        code="DUPLICATE_PAD_NUMBER",
                        message=f"Footprint {name!r} duplicate pad {raw_pad_num!r} disambiguated to {pad_num!r}",
                        source=source_label,
                        record_tag="PAD",
                        record_id=pad_id,
                    )
                )
            pad_number_map[pad_num] = raw_pad_num

            x_mm = pcb_to_mm(_safe_float(rec[6]))
            y_mm = pcb_to_mm(_safe_float(rec[7]))
            rot_deg = _safe_float(rec[8])
            hole_def = rec[9]
            pad_def = rec[10]
            plated = bool(rec[15]) if len(rec) > 15 else True

            shape, w_mm, h_mm, shape_meta = _decode_pad_def_v2(
                pad_def,
                source=source_label,
                record_id=pad_id,
                warnings=warnings,
            )
            pad_type, drill_mm, w_mm, h_mm, hole_meta = _decode_hole_and_pad_type(
                hole_def,
                plated,
                w_mm,
                h_mm,
                source=source_label,
                record_id=pad_id,
                warnings=warnings,
            )

            pads.append(
                LIB_FootprintPad(
                    pad_number=pad_num,
                    shape=shape,
                    pad_type=pad_type,
                    x=x_mm,
                    y=y_mm,
                    width=w_mm,
                    height=h_mm,
                    drill_diameter=drill_mm,
                    layer=layer_id,
                    rotation=rot_deg,
                )
            )
            courtyard_pts.extend(_pad_bbox_corners(x_mm, y_mm, w_mm, h_mm, rot_deg))
            pad_meta[pad_num] = {
                "id": pad_id,
                "layer": layer_id,
                "plated": plated,
                "raw_record": copy.deepcopy(rec),
                **shape_meta,
                **hole_meta,
            }
            continue

        if tag == "LINE" and len(rec) >= 10:
            layer_id = _safe_int(rec[4], 3)
            x1 = pcb_to_mm(_safe_float(rec[5]))
            y1 = pcb_to_mm(_safe_float(rec[6]))
            x2 = pcb_to_mm(_safe_float(rec[7]))
            y2 = pcb_to_mm(_safe_float(rec[8]))
            w = abs(pcb_to_mm(_safe_float(rec[9], 6.0)))
            if layer_id in _COURTYARD_LAYERS:
                courtyard_pts.extend(((x1, y1), (x2, y2)))
            if layer_id in _SILKSCREEN_LAYERS:
                silkscreen.append(
                    {
                        "type": "line",
                        "id": str(rec[1]),
                        "layer": layer_id,
                        "x1": x1,
                        "y1": y1,
                        "x2": x2,
                        "y2": y2,
                        "width": w,
                    }
                )
            else:
                unmapped_records.append(copy.deepcopy(rec))
            continue

        if tag == "POLY" and len(rec) >= 7:
            layer_id = _safe_int(rec[4], 3)
            w = abs(pcb_to_mm(_safe_float(rec[5], 6.0)))
            pts, is_closed = decode_v2_single_path(rec[6], to_mm_fn=pcb_to_mm)
            if layer_id in _COURTYARD_LAYERS:
                courtyard_pts.extend((pt.x, pt.y) for pt in pts)
            if layer_id in _SILKSCREEN_LAYERS and pts:
                silkscreen.append(
                    {
                        "type": "poly",
                        "id": str(rec[1]),
                        "layer": layer_id,
                        "width": w,
                        "points": [[pt.x, pt.y] for pt in pts],
                        "closed": is_closed,
                    }
                )
            else:
                unmapped_records.append(copy.deepcopy(rec))
            continue

        if tag in ("ARC", "CARC") and len(rec) >= 11:
            layer_id = _safe_int(rec[4], 3)
            sx = pcb_to_mm(_safe_float(rec[5]))
            sy = pcb_to_mm(_safe_float(rec[6]))
            ex = pcb_to_mm(_safe_float(rec[7]))
            ey = pcb_to_mm(_safe_float(rec[8]))
            angle = _safe_float(rec[9])
            w = abs(pcb_to_mm(_safe_float(rec[10], 6.0)))
            if layer_id in _COURTYARD_LAYERS:
                courtyard_pts.extend(((sx, sy), (ex, ey)))
            if layer_id in _SILKSCREEN_LAYERS:
                silkscreen.append(
                    {
                        "type": "arc",
                        "id": str(rec[1]),
                        "layer": layer_id,
                        "start": [sx, sy],
                        "end": [ex, ey],
                        "angle": angle,
                        "width": w,
                    }
                )
            else:
                unmapped_records.append(copy.deepcopy(rec))
            continue

        if tag == "STRING" and len(rec) >= 10:
            layer_id = _safe_int(rec[3], 3)
            x_mm = pcb_to_mm(_safe_float(rec[4]))
            y_mm = pcb_to_mm(_safe_float(rec[5]))
            text_val = "" if rec[6] is None else str(rec[6])
            if layer_id in _SILKSCREEN_LAYERS and text_val.strip():
                silkscreen.append(
                    {
                        "type": "text",
                        "id": str(rec[1]),
                        "layer": layer_id,
                        "x": x_mm,
                        "y": y_mm,
                        "text": text_val,
                        "height": abs(pcb_to_mm(_safe_float(rec[8], 40.0))),
                        "stroke_width": abs(pcb_to_mm(_safe_float(rec[9], 6.0))),
                        "rotation": _safe_float(rec[13]) if len(rec) > 13 else 0.0,
                    }
                )
            else:
                unmapped_records.append(copy.deepcopy(rec))
            continue

        unmapped_records.append(copy.deepcopy(rec))

    courtyard = _extract_bbox_from_points(courtyard_pts)
    footprint = LIB_Footprint(
        uuid=clean_uuid,
        name=name,
        pads=pads,
        silkscreen=silkscreen,
        courtyard=courtyard,
        step_model=step_model,
    )
    raw_extra: dict[str, Any] = {
        "original_uuid": fp_uuid,
        "original_name": name,
        "meta": copy.deepcopy(fp_meta),
        "canvas": canvas_record,
        "layers": layer_records,
        "pad_number_map": pad_number_map,
        "pad_meta": pad_meta,
        "unmapped_records": unmapped_records,
    }
    return (footprint, raw_extra)


def _build_v2_pad_def(pad: LIB_FootprintPad, p_meta: dict[str, Any]) -> list[Any]:
    if pad.shape == PadShape.POLYGON and isinstance(p_meta.get("raw_pad_def"), list):
        return copy.deepcopy(p_meta["raw_pad_def"])
    w_mil = _round_num(mm_to_pcb(pad.width))
    h_mil = _round_num(mm_to_pcb(pad.height))
    if pad.shape == PadShape.ROUND:
        return ["ELLIPSE", w_mil, h_mil]
    if pad.shape == PadShape.OVAL:
        return ["OVAL", w_mil, h_mil]
    corner_r_mil = _round_num(mm_to_pcb(_safe_float(p_meta.get("corner_radius_mm"), 0.0)))
    return ["RECT", w_mil, h_mil, corner_r_mil]


def _build_v2_hole_def(pad: LIB_FootprintPad, p_meta: dict[str, Any]) -> list[Any] | None:
    if pad.pad_type == PadType.SMD or pad.drill_diameter <= 0.0:
        return None
    raw_hole = p_meta.get("raw_hole_def")
    if isinstance(raw_hole, list) and raw_hole and str(raw_hole[0]).upper() == "SLOT":
        return copy.deepcopy(raw_hole)
    d_mil = _round_num(mm_to_pcb(pad.drill_diameter))
    return ["ROUND", d_mil, d_mil]


def export_v2_footprint(
    footprint: LIB_Footprint,
    raw_extra: dict[str, Any] | None = None,
) -> list[list[Any]]:
    """Export a LIB_Footprint (and optional preserved raw_extra) to V2 .efoo JSONL records."""
    extra = raw_extra or {}
    records: list[list[Any]] = [["DOCTYPE", "FOOTPRINT", "1.3"]]

    if isinstance(extra.get("canvas"), list):
        records.append(copy.deepcopy(extra["canvas"]))
    else:
        records.append(["CANVAS", 0, 0, "mm", 10, 10, 5, 5, 1, 1, 1, 1, 5])

    preserved_layers = extra.get("layers")
    if isinstance(preserved_layers, list) and preserved_layers:
        for layer_rec in preserved_layers:
            records.append(copy.deepcopy(layer_rec))
    else:
        for layer_rec in _DEFAULT_FOOTPRINT_LAYERS:
            records.append(list(layer_rec))

    pad_number_map = extra.get("pad_number_map") if isinstance(extra.get("pad_number_map"), dict) else {}
    pad_meta_map = extra.get("pad_meta") if isinstance(extra.get("pad_meta"), dict) else {}

    elem_idx = 1

    def _next_id() -> str:
        nonlocal elem_idx
        eid = f"e{elem_idx}"
        elem_idx += 1
        return eid

    for pad in footprint.pads:
        p_meta = pad_meta_map.get(pad.pad_number, {})
        pad_id = str(p_meta.get("id") or _next_id())
        orig_pad_num = str(pad_number_map.get(pad.pad_number, pad.pad_number))
        layer_id = pad.layer
        if pad.pad_type in (PadType.THT, PadType.NPTH) and layer_id in (1, 2):
            layer_id = _safe_int(p_meta.get("layer"), 12)
        hole_def = _build_v2_hole_def(pad, p_meta)
        pad_def = _build_v2_pad_def(pad, p_meta)
        plated = 0 if pad.pad_type == PadType.NPTH else 1
        records.append(
            [
                "PAD",
                pad_id,
                0,
                "",
                layer_id,
                orig_pad_num,
                _round_num(mm_to_pcb(pad.x)),
                _round_num(mm_to_pcb(pad.y)),
                _round_num(pad.rotation),
                hole_def,
                pad_def,
                [],
                0,
                0,
                0,
                plated,
                0,
                2,
                2,
                0,
                0,
                0,
            ]
        )

    for item in footprint.silkscreen:
        item_type = item.get("type")
        item_id = str(item.get("id") or _next_id())
        layer_id = _safe_int(item.get("layer"), 3)
        if item_type == "line":
            records.append(
                [
                    "LINE",
                    item_id,
                    0,
                    "",
                    layer_id,
                    _round_num(mm_to_pcb(_safe_float(item.get("x1")))),
                    _round_num(mm_to_pcb(_safe_float(item.get("y1")))),
                    _round_num(mm_to_pcb(_safe_float(item.get("x2")))),
                    _round_num(mm_to_pcb(_safe_float(item.get("y2")))),
                    _round_num(mm_to_pcb(_safe_float(item.get("width"), 0.15))),
                    0,
                ]
            )
        elif item_type == "poly":
            pts = [
                Point2D(x=_safe_float(pt[0]), y=_safe_float(pt[1]))
                for pt in item.get("points", [])
                if isinstance(pt, (list, tuple)) and len(pt) >= 2
            ]
            if pts:
                path = encode_v2_polyline_path(
                    pts,
                    from_mm_fn=mm_to_pcb,
                    closed=bool(item.get("closed", False)),
                )
                records.append(
                    [
                        "POLY",
                        item_id,
                        0,
                        "",
                        layer_id,
                        _round_num(mm_to_pcb(_safe_float(item.get("width"), 0.15))),
                        path,
                        0,
                    ]
                )
        elif item_type == "arc":
            st = item.get("start", [0.0, 0.0])
            en = item.get("end", [0.0, 0.0])
            records.append(
                [
                    "ARC",
                    item_id,
                    0,
                    "",
                    layer_id,
                    _round_num(mm_to_pcb(_safe_float(st[0]))),
                    _round_num(mm_to_pcb(_safe_float(st[1]))),
                    _round_num(mm_to_pcb(_safe_float(en[0]))),
                    _round_num(mm_to_pcb(_safe_float(en[1]))),
                    _round_num(_safe_float(item.get("angle"), 90.0)),
                    _round_num(mm_to_pcb(_safe_float(item.get("width"), 0.15))),
                    0,
                ]
            )
        elif item_type == "text":
            records.append(
                [
                    "STRING",
                    item_id,
                    0,
                    layer_id,
                    _round_num(mm_to_pcb(_safe_float(item.get("x")))),
                    _round_num(mm_to_pcb(_safe_float(item.get("y")))),
                    str(item.get("text", "")),
                    "default",
                    _round_num(mm_to_pcb(_safe_float(item.get("height"), 1.0))),
                    _round_num(mm_to_pcb(_safe_float(item.get("stroke_width"), 0.15))),
                    0,
                    0,
                    0,
                    _round_num(_safe_float(item.get("rotation"))),
                    0,
                    0,
                    0,
                    0,
                ]
            )

    for unmapped in extra.get("unmapped_records", []):
        if isinstance(unmapped, list):
            records.append(copy.deepcopy(unmapped))

    return records


def _build_pin_map(
    symbol: LIB_Symbol,
    footprint: LIB_Footprint,
    sym_extra: dict[str, Any],
    fp_extra: dict[str, Any],
) -> tuple[dict[str, str], bool]:
    """Attempt to map every symbol pin_number to an existing footprint pad_number."""
    fp_pad_nums = [pad.pad_number for pad in footprint.pads]
    fp_pad_set = set(fp_pad_nums)
    fp_pad_lower = {p.lower(): p for p in fp_pad_nums}
    fp_pad_int_norm = {p.lstrip("0") or "0": p for p in fp_pad_nums if p.isdigit()}

    raw_to_fp_pad: dict[str, str] = {}
    for clean_pad, raw_pad in (fp_extra.get("pad_number_map") or {}).items():
        if raw_pad and raw_pad not in raw_to_fp_pad and clean_pad in fp_pad_set:
            raw_to_fp_pad[raw_pad] = clean_pad

    sym_pin_raw_map = sym_extra.get("pin_number_map") or {}
    pin_map: dict[str, str] = {}
    unmatched_pins: list[str] = []

    for pin in symbol.pins:
        pnum = pin.pin_number
        raw_pnum = str(sym_pin_raw_map.get(pnum, pnum))
        if pnum in fp_pad_set:
            pin_map[pnum] = pnum
        elif raw_pnum in fp_pad_set:
            pin_map[pnum] = raw_pnum
        elif raw_pnum in raw_to_fp_pad:
            pin_map[pnum] = raw_to_fp_pad[raw_pnum]
        elif pnum.lower() in fp_pad_lower:
            pin_map[pnum] = fp_pad_lower[pnum.lower()]
        elif pnum.isdigit() and (pnum.lstrip("0") or "0") in fp_pad_int_norm:
            pin_map[pnum] = fp_pad_int_norm[pnum.lstrip("0") or "0"]
        else:
            unmatched_pins.append(pnum)

    if not unmatched_pins:
        return (pin_map, True)

    # Positional fallback only if exact 1-to-1 unmatched remainder aligns cleanly.
    used_pads = set(pin_map.values())
    remaining_pads = [p for p in fp_pad_nums if p not in used_pads]
    if len(unmatched_pins) == len(remaining_pads) and len(symbol.pins) == len(footprint.pads):
        for pnum, pad_num in zip(unmatched_pins, remaining_pads):
            pin_map[pnum] = pad_num
        return (pin_map, True)

    return (pin_map, False)


def import_native_library(
    devices_meta: dict[str, Any],
    symbols_meta: dict[str, Any],
    footprints_meta: dict[str, Any],
    symbol_records: dict[str, list[list[Any]]],
    footprint_records: dict[str, list[list[Any]]],
    *,
    warnings: list[NativeConversionWarning],
) -> tuple[LIB_LibrariesList, dict[str, Any]]:
    """Import native symbols, footprints, and devices into a LIB_LibrariesList + roundtrip metadata."""
    registry = LIB_LibrariesList(include_standard_parts=False)

    sym_uuid_map: dict[str, str] = {}
    fp_uuid_map: dict[str, str] = {}
    dev_uuid_map: dict[str, str] = {}
    symbol_types: dict[str, int] = {}
    symbols_extra: dict[str, dict[str, Any]] = {}
    footprints_extra: dict[str, dict[str, Any]] = {}
    devices_extra: dict[str, dict[str, Any]] = {}

    # 1. Import symbols
    used_sym_names: set[str] = set()
    all_sym_keys = list(dict.fromkeys([*symbols_meta.keys(), *symbol_records.keys()]))
    for raw_sym_uuid in all_sym_keys:
        meta = symbols_meta.get(raw_sym_uuid) if isinstance(symbols_meta.get(raw_sym_uuid), dict) else {}
        recs = symbol_records.get(raw_sym_uuid, [])
        sym, sym_extra = import_v2_symbol(raw_sym_uuid, meta, recs, warnings=warnings)
        if sym.name in used_sym_names:
            orig_name = sym.name
            sym.properties.setdefault("_original_name", orig_name)
            sym_extra["original_name"] = orig_name
            candidate = f"{orig_name}__{sym.uuid[:8]}"
            suffix = 2
            while candidate in used_sym_names:
                candidate = f"{orig_name}__{sym.uuid[:8]}_{suffix}"
                suffix += 1
            sym.name = candidate
            warnings.append(
                NativeConversionWarning(
                    code="SYMBOL_NAME_DISAMBIGUATED",
                    message=f"Duplicate symbol name {orig_name!r} disambiguated to {sym.name!r}",
                    source=f"symbol:{raw_sym_uuid}",
                )
            )
        used_sym_names.add(sym.name)
        registry.register_symbol(sym, overwrite=False)
        sym_uuid_map[raw_sym_uuid] = sym.uuid
        sym_type = _safe_int(sym_extra.get("symbol_type"), 2)
        symbol_types[raw_sym_uuid] = sym_type
        symbol_types[sym.uuid] = sym_type
        symbols_extra[sym.uuid] = sym_extra

    # 2. Import footprints
    used_fp_names: set[str] = set()
    all_fp_keys = list(dict.fromkeys([*footprints_meta.keys(), *footprint_records.keys()]))
    for raw_fp_uuid in all_fp_keys:
        meta = footprints_meta.get(raw_fp_uuid) if isinstance(footprints_meta.get(raw_fp_uuid), dict) else {}
        recs = footprint_records.get(raw_fp_uuid, [])
        fp, fp_extra = import_v2_footprint(raw_fp_uuid, meta, recs, warnings=warnings)
        if fp.name in used_fp_names:
            orig_name = fp.name
            fp_extra["original_name"] = orig_name
            candidate = f"{orig_name}__{fp.uuid[:8]}"
            suffix = 2
            while candidate in used_fp_names:
                candidate = f"{orig_name}__{fp.uuid[:8]}_{suffix}"
                suffix += 1
            fp.name = candidate
            warnings.append(
                NativeConversionWarning(
                    code="FOOTPRINT_NAME_DISAMBIGUATED",
                    message=f"Duplicate footprint name {orig_name!r} disambiguated to {fp.name!r}",
                    source=f"footprint:{raw_fp_uuid}",
                )
            )
        used_fp_names.add(fp.name)
        registry.register_footprint(fp, overwrite=False)
        fp_uuid_map[raw_fp_uuid] = fp.uuid
        footprints_extra[fp.uuid] = fp_extra

    # 3. Import devices
    used_dev_names: set[str] = set()
    for raw_dev_uuid, raw_dev_meta in devices_meta.items():
        dev_meta = raw_dev_meta if isinstance(raw_dev_meta, dict) else {}
        dev_uuid = sanitize_uuid(raw_dev_uuid, prefix="dev")
        attrs = dict(dev_meta.get("attributes") or {})

        raw_name = dev_meta.get("display_title") or dev_meta.get("title") or f"DEV_{dev_uuid[:8]}"
        dev_name = str(raw_name).strip() or f"DEV_{dev_uuid[:8]}"
        if dev_name in used_dev_names:
            orig_name = dev_name
            attrs.setdefault("original_name", orig_name)
            candidate = f"{orig_name}__{dev_uuid[:8]}"
            suffix = 2
            while candidate in used_dev_names:
                candidate = f"{orig_name}__{dev_uuid[:8]}_{suffix}"
                suffix += 1
            dev_name = candidate
            warnings.append(
                NativeConversionWarning(
                    code="DEVICE_NAME_DISAMBIGUATED",
                    message=f"Duplicate device name {orig_name!r} disambiguated to {dev_name!r}",
                    source=f"device:{raw_dev_uuid}",
                )
            )
        used_dev_names.add(dev_name)

        raw_sym_ref = str(attrs.get("Symbol") or dev_meta.get("symbol_uuid") or "").strip()
        sym_uuid = sym_uuid_map.get(raw_sym_ref) if raw_sym_ref else None
        if sym_uuid is None:
            # Synthesize placeholder symbol so device still registers without crashing.
            placeholder_uuid = sanitize_uuid(raw_sym_ref or f"placeholder_{dev_uuid}", prefix="sym")
            if placeholder_uuid not in sym_uuid_map.values():
                placeholder_name = f"PLACEHOLDER_SYM_{placeholder_uuid[:8]}"
                while placeholder_name in used_sym_names:
                    placeholder_name = f"{placeholder_name}_x"
                used_sym_names.add(placeholder_name)
                placeholder_sym = LIB_Symbol(
                    uuid=placeholder_uuid,
                    name=placeholder_name,
                    designator_prefix=_clean_designator_prefix(attrs.get("Designator"), 2),
                )
                registry.register_symbol(placeholder_sym, overwrite=False)
                symbols_extra[placeholder_uuid] = {
                    "original_uuid": raw_sym_ref or placeholder_uuid,
                    "original_name": placeholder_name,
                    "symbol_type": 2,
                    "synthetic": True,
                }
                symbol_types[placeholder_uuid] = 2
            sym_uuid = placeholder_uuid
            if raw_sym_ref:
                sym_uuid_map[raw_sym_ref] = sym_uuid
            warnings.append(
                NativeConversionWarning(
                    code="MISSING_DEVICE_SYMBOL",
                    message=f"Device {dev_name!r} references missing symbol {raw_sym_ref!r}; synthesized placeholder",
                    source=f"device:{raw_dev_uuid}",
                )
            )

        raw_fp_ref = str(attrs.get("Footprint") or dev_meta.get("footprint_uuid") or "").strip()
        fp_uuid = fp_uuid_map.get(raw_fp_ref) if raw_fp_ref else None
        if raw_fp_ref and fp_uuid is None:
            warnings.append(
                NativeConversionWarning(
                    code="MISSING_DEVICE_FOOTPRINT",
                    message=f"Device {dev_name!r} references missing footprint {raw_fp_ref!r}; marked virtual",
                    source=f"device:{raw_dev_uuid}",
                )
            )

        sym_obj = registry.get_symbol(sym_uuid)
        sym_type = symbol_types.get(sym_uuid, 2)
        convert_to_pcb = str(attrs.get("Convert to PCB", "yes")).strip().lower()
        is_virtual = (
            sym_type in _VIRTUAL_SYMBOL_TYPES
            or convert_to_pcb in ("no", "false", "0")
            or fp_uuid is None
        )

        pin_map: dict[str, str] = {}
        if not is_virtual and fp_uuid is not None:
            fp_obj = registry.get_footprint(fp_uuid)
            built_map, is_complete = _build_pin_map(
                sym_obj,
                fp_obj,
                symbols_extra.get(sym_uuid, {}),
                footprints_extra.get(fp_uuid, {}),
            )
            if is_complete:
                pin_map = built_map
            else:
                is_virtual = True
                if built_map:
                    attrs["_native_pin_map"] = built_map
                warnings.append(
                    NativeConversionWarning(
                        code="DEVICE_PIN_MAP_INCOMPLETE",
                        message=(
                            f"Device {dev_name!r} symbol pins ({len(sym_obj.pins)}) could not fully map "
                            f"to footprint pads ({len(fp_obj.pads)}); imported as virtual with footprint ref preserved"
                        ),
                        source=f"device:{raw_dev_uuid}",
                    )
                )

        designator_prefix = _clean_designator_prefix(attrs.get("Designator"), sym_type)
        classification = _infer_classification(
            designator_prefix,
            dev_name,
            str(dev_meta.get("description") or ""),
            sym_type,
        )
        lcsc_part = str(attrs.get("Supplier Part") or "").strip() or None
        mpn = str(attrs.get("Manufacturer Part") or "").strip() or None
        manufacturer = str(attrs.get("Manufacturer") or "").strip() or None

        device = LIB_Device(
            uuid=dev_uuid,
            name=dev_name,
            lcsc_part=lcsc_part,
            mpn=mpn,
            manufacturer=manufacturer,
            classification=classification,
            symbol_uuid=sym_uuid,
            footprint_uuid=fp_uuid,
            is_virtual=is_virtual,
            pin_map=pin_map,
            attributes=attrs,
        )
        registry.register_device(device, overwrite=False)
        dev_uuid_map[raw_dev_uuid] = dev_uuid
        devices_extra[dev_uuid] = {
            "original_uuid": raw_dev_uuid,
            "original_meta": copy.deepcopy(dev_meta),
        }

    lib_native_meta: dict[str, Any] = {
        "symbol_uuid_map": sym_uuid_map,
        "footprint_uuid_map": fp_uuid_map,
        "device_uuid_map": dev_uuid_map,
        "symbol_types": symbol_types,
        "symbols_extra": symbols_extra,
        "footprints_extra": footprints_extra,
        "devices_extra": devices_extra,
    }
    return (registry, lib_native_meta)


def export_v2_library(
    lib_registry: LIB_LibrariesList,
    lib_native_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Export a LIB_LibrariesList to V2 native project.json sections and .esym/.efoo record maps."""
    meta = lib_native_meta or {}
    symbols_extra = meta.get("symbols_extra") if isinstance(meta.get("symbols_extra"), dict) else {}
    footprints_extra = meta.get("footprints_extra") if isinstance(meta.get("footprints_extra"), dict) else {}
    devices_extra = meta.get("devices_extra") if isinstance(meta.get("devices_extra"), dict) else {}

    exported = lib_registry.export_library()
    symbols_out: dict[str, dict[str, Any]] = {}
    footprints_out: dict[str, dict[str, Any]] = {}
    devices_out: dict[str, dict[str, Any]] = {}
    symbol_records: dict[str, list[list[Any]]] = {}
    footprint_records: dict[str, list[list[Any]]] = {}

    sym_out_uuid_map: dict[str, str] = {}
    fp_out_uuid_map: dict[str, str] = {}

    for sym_dict in exported.get("symbols", []):
        sym = LIB_Symbol.model_validate(sym_dict)
        extra = symbols_extra.get(sym.uuid, {})
        if extra.get("synthetic"):
            continue
        out_uuid = str(extra.get("original_uuid") or sym.uuid)
        sym_out_uuid_map[sym.uuid] = out_uuid
        orig_meta = extra.get("meta") if isinstance(extra.get("meta"), dict) else {}
        orig_name = str(extra.get("original_name") or sym.properties.get("_original_name") or sym.name)
        sym_type = _safe_int(extra.get("symbol_type"), 18 if any(p.net_override for p in sym.pins) else 2)
        symbols_out[out_uuid] = {
            **copy.deepcopy(orig_meta),
            "uuid": out_uuid,
            "title": str(orig_meta.get("title") or orig_name),
            "display_title": orig_name,
            "type": sym_type,
            "desc": str(orig_meta.get("desc") or ""),
        }
        symbol_records[out_uuid] = export_v2_symbol(sym, extra)

    for fp_dict in exported.get("footprints", []):
        fp = LIB_Footprint.model_validate(fp_dict)
        extra = footprints_extra.get(fp.uuid, {})
        out_uuid = str(extra.get("original_uuid") or fp.uuid)
        fp_out_uuid_map[fp.uuid] = out_uuid
        orig_meta = extra.get("meta") if isinstance(extra.get("meta"), dict) else {}
        orig_name = str(extra.get("original_name") or fp.name)
        footprints_out[out_uuid] = {
            **copy.deepcopy(orig_meta),
            "uuid": out_uuid,
            "title": str(orig_meta.get("title") or orig_name),
            "display_title": orig_name,
            "type": 4,
            "desc": str(orig_meta.get("desc") or ""),
        }
        footprint_records[out_uuid] = export_v2_footprint(fp, extra)

    for dev_dict in exported.get("devices", []):
        dev = LIB_Device.model_validate(dev_dict)
        extra = devices_extra.get(dev.uuid, {})
        out_uuid = str(extra.get("original_uuid") or dev.uuid)
        orig_meta = extra.get("original_meta") if isinstance(extra.get("original_meta"), dict) else {}
        attrs = {
            str(k): str(v)
            for k, v in dev.attributes.items()
            if not str(k).startswith("_") and str(k) != "original_name"
        }
        sym_extra = symbols_extra.get(dev.symbol_uuid, {})
        if sym_extra.get("synthetic"):
            orig_sym_attr = (orig_meta.get("attributes") or {}).get("Symbol", "")
            attrs["Symbol"] = str(orig_sym_attr)
        else:
            sym_ref = sym_out_uuid_map.get(dev.symbol_uuid, dev.symbol_uuid)
            attrs["Symbol"] = sym_ref
        if dev.footprint_uuid:
            attrs["Footprint"] = fp_out_uuid_map.get(dev.footprint_uuid, dev.footprint_uuid)
        if dev.lcsc_part:
            attrs["Supplier Part"] = dev.lcsc_part
        if dev.mpn:
            attrs["Manufacturer Part"] = dev.mpn
        if dev.manufacturer:
            attrs["Manufacturer"] = dev.manufacturer
        if "Designator" not in attrs:
            sym_obj = lib_registry.get_symbol(dev.symbol_uuid)
            attrs["Designator"] = (
                sym_obj.designator_prefix
                if sym_obj.designator_prefix.endswith("?")
                else f"{sym_obj.designator_prefix}?"
            )
        orig_name = str(
            dev.attributes.get("original_name")
            or orig_meta.get("display_title")
            or dev.name
        )
        devices_out[out_uuid] = {
            "uuid": out_uuid,
            "title": str(orig_meta.get("title") or orig_name),
            "display_title": orig_name,
            "description": str(orig_meta.get("description") or ""),
            "attributes": attrs,
        }

    return {
        "symbols": symbols_out,
        "footprints": footprints_out,
        "devices": devices_out,
        "symbol_records": symbol_records,
        "footprint_records": footprint_records,
    }


def _effective_y_down(rec_data: dict[str, Any], default_y_down: bool) -> bool:
    axis = rec_data.get("yAxisDirection")
    if axis == "up":
        return False
    if axis == "down":
        return True
    return default_y_down


def import_v3_symbol_doc(
    v3_doc: dict[str, Any],
    *,
    y_down: bool = True,
    warnings: list[NativeConversionWarning],
) -> tuple[LIB_Symbol, dict[str, Any]]:
    """Convert a parsed V3 SYMBOL log-document into a LIB_Symbol plus raw metadata."""
    doc_head = v3_doc.get("doc_head") if isinstance(v3_doc.get("doc_head"), dict) else {}
    raw_uuid = str(doc_head.get("uuid") or "")
    clean_uuid = sanitize_uuid(raw_uuid or "v3_sym", prefix="sym")
    source_label = f"v3_symbol:{raw_uuid}"

    ordered = _iter_v3_records(v3_doc)
    meta_data: dict[str, Any] = {}
    part_ids: set[str] = set()
    pin_items: list[dict[str, Any]] = []
    attrs_by_parent: dict[str, dict[str, str]] = {}
    graphics: list[dict[str, Any]] = []
    unmapped_records: list[dict[str, Any]] = []

    for rec in ordered:
        rec_type = rec["type"]
        rec_id = rec["id"]
        data = rec["data"]
        rec_y_down = _effective_y_down(data, y_down)

        if rec_type == "META":
            meta_data = copy.deepcopy(data)
            continue
        if rec_type == "PART":
            if rec_id:
                part_ids.add(rec_id)
            unmapped_records.append(copy.deepcopy(rec))
            continue
        if rec_type == "ATTR":
            parent_id = str(data.get("parentId") or "")
            key = data.get("key")
            if key is not None:
                attrs_by_parent.setdefault(parent_id, {})[str(key)] = (
                    "" if data.get("value") is None else str(data.get("value"))
                )
            continue
        if rec_type == "PIN":
            pin_items.append(rec)
            continue
        if rec_type == "POLY":
            raw_pts = data.get("points", [])
            pts: list[list[float]] = []
            for pt in raw_pts:
                if isinstance(pt, dict):
                    pts.append(
                        [
                            sch_to_mm(_safe_float(pt.get("x"))),
                            sch_y_to_mm(_safe_float(pt.get("y")), y_down=rec_y_down),
                        ]
                    )
                elif isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    pts.append(
                        [
                            sch_to_mm(_safe_float(pt[0])),
                            sch_y_to_mm(_safe_float(pt[1]), y_down=rec_y_down),
                        ]
                    )
            graphics.append(
                {
                    "type": "poly",
                    "id": rec_id,
                    "points": pts,
                    "closed": bool(data.get("closed", False)),
                }
            )
            continue
        if rec_type == "RECT":
            graphics.append(
                {
                    "type": "rect",
                    "id": rec_id,
                    "x1": sch_to_mm(_safe_float(data.get("dotX1", data.get("x1")))),
                    "y1": sch_y_to_mm(_safe_float(data.get("dotY1", data.get("y1"))), y_down=rec_y_down),
                    "x2": sch_to_mm(_safe_float(data.get("dotX2", data.get("x2")))),
                    "y2": sch_y_to_mm(_safe_float(data.get("dotY2", data.get("y2"))), y_down=rec_y_down),
                    "rx": sch_to_mm(_safe_float(data.get("radiusX", 0.0))),
                    "ry": sch_to_mm(_safe_float(data.get("radiusY", 0.0))),
                    "rotation": _safe_float(data.get("rotation", 0.0)),
                }
            )
            continue
        if rec_type == "CIRCLE":
            graphics.append(
                {
                    "type": "circle",
                    "id": rec_id,
                    "cx": sch_to_mm(_safe_float(data.get("centerX", data.get("cx")))),
                    "cy": sch_y_to_mm(_safe_float(data.get("centerY", data.get("cy"))), y_down=rec_y_down),
                    "r": abs(sch_to_mm(_safe_float(data.get("radius", data.get("r"))))),
                }
            )
            continue
        if rec_type == "ARC":
            p1 = Point2D(
                x=sch_to_mm(_safe_float(data.get("startX"))),
                y=sch_y_to_mm(_safe_float(data.get("startY")), y_down=rec_y_down),
            )
            pm = Point2D(
                x=sch_to_mm(_safe_float(data.get("referX"))),
                y=sch_y_to_mm(_safe_float(data.get("referY")), y_down=rec_y_down),
            )
            p2 = Point2D(
                x=sch_to_mm(_safe_float(data.get("endX"))),
                y=sch_y_to_mm(_safe_float(data.get("endY")), y_down=rec_y_down),
            )
            arc_entry: dict[str, Any] = {
                "type": "arc",
                "id": rec_id,
                "start": [p1.x, p1.y],
                "refer": [pm.x, pm.y],
                "end": [p2.x, p2.y],
            }
            arc_geom = arc_from_three_points(p1, pm, p2)
            if arc_geom is not None:
                center, radius, start_deg, end_deg = arc_geom
                arc_entry["center"] = [center.x, center.y]
                arc_entry["radius"] = radius
                arc_entry["start_deg"] = start_deg
                arc_entry["end_deg"] = end_deg
            graphics.append(arc_entry)
            continue
        if rec_type == "TEXT":
            graphics.append(
                {
                    "type": "text",
                    "id": rec_id,
                    "x": sch_to_mm(_safe_float(data.get("x"))),
                    "y": sch_y_to_mm(_safe_float(data.get("y")), y_down=rec_y_down),
                    "rotation": _safe_float(data.get("rotation", 0.0)),
                    "text": str(data.get("value", data.get("text", ""))),
                }
            )
            continue

        unmapped_records.append(copy.deepcopy(rec))

    sym_attrs: dict[str, str] = {}
    for root_key in ("", "$$root", *sorted(part_ids)):
        sym_attrs.update(attrs_by_parent.get(root_key, {}))

    symbol_type = _safe_int(meta_data.get("docType"), 2)
    raw_name = (
        meta_data.get("title")
        or sym_attrs.get("Symbol")
        or f"SYM_{clean_uuid[:8]}"
    )
    name = str(raw_name).strip() or f"SYM_{clean_uuid[:8]}"
    designator_prefix = _clean_designator_prefix(sym_attrs.get("Designator"), symbol_type)
    global_net = sym_attrs.get("Global Net Name", "").strip() or None

    pins: list[LIB_SymbolPin] = []
    used_pin_numbers: set[str] = set()
    pin_number_map: dict[str, str] = {}
    pin_meta: dict[str, dict[str, Any]] = {}

    for idx, rec in enumerate(pin_items, start=1):
        pin_id = rec["id"] or f"ie{idx}"
        data = rec["data"]
        rec_y_down = _effective_y_down(data, y_down)
        p_attrs = attrs_by_parent.get(pin_id, {})

        raw_num = (
            p_attrs.get("Pin Number")
            or p_attrs.get("NUMBER")
            or str(data.get("pinNumber") or "")
            or str(idx)
        )
        pin_num, was_changed = _disambiguate_label(raw_num, used_pin_numbers, "P", idx)
        if was_changed:
            warnings.append(
                NativeConversionWarning(
                    code="DUPLICATE_PIN_NUMBER",
                    message=f"V3 symbol {name!r} pin {raw_num!r} disambiguated to {pin_num!r}",
                    source=source_label,
                    record_tag="PIN",
                    record_id=pin_id,
                )
            )
        pin_number_map[pin_num] = raw_num

        raw_pin_name = (
            p_attrs.get("Pin Name")
            or p_attrs.get("NAME")
            or str(data.get("pinName") or "")
            or pin_num
        )
        pin_name = raw_pin_name.strip() or pin_num
        elec_type = _map_pin_electrical(
            p_attrs.get("Pin Type"),
            source=source_label,
            record_id=pin_id,
            warnings=warnings,
        )
        # V3 TSchPin.rotation on disk is (model.rotation + 180) % 360.
        disk_rot = _safe_float(data.get("rotation", 0.0))
        model_rot = (disk_rot + 180.0) % 360.0
        pin_len_mm = abs(sch_to_mm(_safe_float(data.get("length", 10.0))))

        pins.append(
            LIB_SymbolPin(
                pin_number=pin_num,
                pin_name=pin_name,
                electrical_type=elec_type,
                x=sch_to_mm(_safe_float(data.get("x"))),
                y=sch_y_to_mm(_safe_float(data.get("y")), y_down=rec_y_down),
                rotation=model_rot,
                length=pin_len_mm,
                net_override=global_net if symbol_type == 18 else None,
            )
        )
        pin_meta[pin_num] = {
            "id": pin_id,
            "display": bool(data.get("display", True)),
            "color": data.get("color", None),
            "pinShape": data.get("pinShape", "NONE"),
            "locked": bool(data.get("locked", False)),
        }

    symbol = LIB_Symbol(
        uuid=clean_uuid,
        name=name,
        designator_prefix=designator_prefix,
        pins=pins,
        graphics=graphics,
        properties={str(k): str(v) for k, v in sym_attrs.items()},
    )
    raw_extra: dict[str, Any] = {
        "original_uuid": raw_uuid or clean_uuid,
        "original_name": name,
        "symbol_type": symbol_type,
        "doc_head": copy.deepcopy(doc_head),
        "meta": meta_data,
        "pin_number_map": pin_number_map,
        "pin_meta": pin_meta,
        "unmapped_records": unmapped_records,
    }
    return (symbol, raw_extra)


def export_v3_symbol_doc(
    symbol: LIB_Symbol,
    *,
    y_down: bool = True,
    raw_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Export a LIB_Symbol to a V3 log-document dict ready for serialize_v3_stream."""
    extra = raw_extra or {}
    orig_uuid = str(extra.get("original_uuid") or symbol.uuid)
    symbol_type = _safe_int(extra.get("symbol_type"), 18 if any(p.net_override for p in symbol.pins) else 2)
    orig_name = str(extra.get("original_name") or symbol.properties.get("_original_name") or symbol.name)

    doc_head = copy.deepcopy(extra.get("doc_head")) if isinstance(extra.get("doc_head"), dict) else {}
    doc_head["docType"] = "SYMBOL"
    doc_head["uuid"] = orig_uuid
    doc_head.setdefault("client", "jlceda")
    doc_head.setdefault("updateTime", 0)
    doc_head.setdefault("version", "1")

    records_map: dict[tuple[str, str], dict[str, Any]] = {}
    ordered_records: list[dict[str, Any]] = []
    ticket = 1

    def _emit(rec_type: str, rec_id: str, data: dict[str, Any]) -> None:
        nonlocal ticket
        ticket += 1
        records_map[(rec_type, rec_id)] = data
        ordered_records.append(
            {
                "type": rec_type,
                "id": rec_id,
                "ticket": ticket,
                "data": data,
            }
        )

    meta_base = copy.deepcopy(extra.get("meta")) if isinstance(extra.get("meta"), dict) else {}
    meta_out = {
        **meta_base,
        "title": orig_name,
        "description": str(meta_base.get("description", "")),
        "tags": list(meta_base.get("tags", [])),
        "source": str(meta_base.get("source", "")),
        "docType": symbol_type,
    }
    _emit("META", "META", meta_out)
    part_id = f"{orig_name}.1"
    _emit("PART", part_id, {"BBOX": [0, 0, 0, 0], "title": part_id})

    elem_idx = 1

    def _next_id() -> str:
        nonlocal elem_idx
        eid = f"ie{elem_idx}"
        elem_idx += 1
        return eid

    axis_extra = {"yAxisDirection": "up"} if not y_down else {}

    designator_val = (
        symbol.designator_prefix
        if symbol.designator_prefix.endswith("?")
        else f"{symbol.designator_prefix}?"
    )
    sym_attrs: dict[str, str] = {"Symbol": orig_name, "Designator": designator_val}
    for k, v in symbol.properties.items():
        if not k.startswith("_"):
            sym_attrs[k] = v
    first_net_override = next((p.net_override for p in symbol.pins if p.net_override), None)
    if first_net_override and "Global Net Name" not in sym_attrs:
        sym_attrs["Global Net Name"] = first_net_override

    for k, v in sym_attrs.items():
        _emit(
            "ATTR",
            _next_id(),
            {
                "parentId": part_id,
                "key": k,
                "value": v,
                "keyVisible": False,
                "valueVisible": False,
                "x": None,
                "y": None,
                "rotation": 0,
                "zIndex": None,
                "locked": False,
                **axis_extra,
            },
        )

    pin_number_map = extra.get("pin_number_map") if isinstance(extra.get("pin_number_map"), dict) else {}
    pin_meta_map = extra.get("pin_meta") if isinstance(extra.get("pin_meta"), dict) else {}

    for pin in symbol.pins:
        p_meta = pin_meta_map.get(pin.pin_number, {})
        pin_id = str(p_meta.get("id") or _next_id())
        orig_num = str(pin_number_map.get(pin.pin_number, pin.pin_number))
        # V3 disk rotation is (model.rotation + 180) % 360.
        disk_rot = _round_num((pin.rotation + 180.0) % 360.0)
        _emit(
            "PIN",
            pin_id,
            {
                "partId": part_id,
                "display": bool(p_meta.get("display", True)),
                "x": _round_num(mm_to_sch(pin.x)),
                "y": _round_num(mm_to_sch_y(pin.y, y_down=y_down)),
                "length": _round_num(mm_to_sch(pin.length)),
                "rotation": disk_rot,
                "color": p_meta.get("color", None),
                "pinShape": str(p_meta.get("pinShape", "NONE")),
                "locked": bool(p_meta.get("locked", False)),
                "zIndex": None,
                **axis_extra,
            },
        )
        for attr_key, attr_val in (
            ("Pin Name", pin.pin_name),
            ("Pin Number", orig_num),
            ("Pin Type", _PIN_ELECTRICAL_TO_NATIVE.get(pin.electrical_type, "PASSIVE")),
        ):
            _emit(
                "ATTR",
                _next_id(),
                {
                    "parentId": pin_id,
                    "key": attr_key,
                    "value": attr_val,
                    "keyVisible": False,
                    "valueVisible": attr_key != "Pin Type",
                    "x": None,
                    "y": None,
                    "rotation": 0,
                    "zIndex": None,
                    "locked": False,
                    **axis_extra,
                },
            )

    for g in symbol.graphics:
        g_type = g.get("type")
        g_id = str(g.get("id") or _next_id())
        if g_type == "poly":
            pts = [
                {
                    "x": _round_num(mm_to_sch(_safe_float(pt[0]))),
                    "y": _round_num(mm_to_sch_y(_safe_float(pt[1]), y_down=y_down)),
                }
                for pt in g.get("points", [])
                if isinstance(pt, (list, tuple)) and len(pt) >= 2
            ]
            if len(pts) >= 2:
                _emit(
                    "POLY",
                    g_id,
                    {
                        "partId": part_id,
                        "points": pts,
                        "closed": bool(g.get("closed", False)),
                        "locked": False,
                        "zIndex": None,
                        **axis_extra,
                    },
                )
        elif g_type == "rect":
            _emit(
                "RECT",
                g_id,
                {
                    "partId": part_id,
                    "dotX1": _round_num(mm_to_sch(_safe_float(g.get("x1")))),
                    "dotY1": _round_num(mm_to_sch_y(_safe_float(g.get("y1")), y_down=y_down)),
                    "dotX2": _round_num(mm_to_sch(_safe_float(g.get("x2")))),
                    "dotY2": _round_num(mm_to_sch_y(_safe_float(g.get("y2")), y_down=y_down)),
                    "radiusX": _round_num(mm_to_sch(_safe_float(g.get("rx")))),
                    "radiusY": _round_num(mm_to_sch(_safe_float(g.get("ry")))),
                    "rotation": _round_num(_safe_float(g.get("rotation"))),
                    "locked": False,
                    "zIndex": None,
                    **axis_extra,
                },
            )
        elif g_type == "circle":
            _emit(
                "CIRCLE",
                g_id,
                {
                    "partId": part_id,
                    "centerX": _round_num(mm_to_sch(_safe_float(g.get("cx")))),
                    "centerY": _round_num(mm_to_sch_y(_safe_float(g.get("cy")), y_down=y_down)),
                    "radius": _round_num(mm_to_sch(_safe_float(g.get("r")))),
                    "locked": False,
                    "zIndex": None,
                    **axis_extra,
                },
            )
        elif g_type == "arc":
            st = g.get("start", [0.0, 0.0])
            rf = g.get("refer", [0.0, 0.0])
            en = g.get("end", [0.0, 0.0])
            _emit(
                "ARC",
                g_id,
                {
                    "partId": part_id,
                    "startX": _round_num(mm_to_sch(_safe_float(st[0]))),
                    "startY": _round_num(mm_to_sch_y(_safe_float(st[1]), y_down=y_down)),
                    "referX": _round_num(mm_to_sch(_safe_float(rf[0]))),
                    "referY": _round_num(mm_to_sch_y(_safe_float(rf[1]), y_down=y_down)),
                    "endX": _round_num(mm_to_sch(_safe_float(en[0]))),
                    "endY": _round_num(mm_to_sch_y(_safe_float(en[1]), y_down=y_down)),
                    "locked": False,
                    "zIndex": None,
                    **axis_extra,
                },
            )
        elif g_type == "text":
            _emit(
                "TEXT",
                g_id,
                {
                    "partId": part_id,
                    "x": _round_num(mm_to_sch(_safe_float(g.get("x")))),
                    "y": _round_num(mm_to_sch_y(_safe_float(g.get("y")), y_down=y_down)),
                    "rotation": _round_num(_safe_float(g.get("rotation"))),
                    "value": str(g.get("text", "")),
                    "locked": False,
                    "zIndex": None,
                    **axis_extra,
                },
            )

    return {
        "doc_head": doc_head,
        "records": records_map,
        "ordered_records": ordered_records,
    }


def _decode_pad_def_v3(
    pad_def: Any,
    *,
    source: str,
    record_id: str,
    warnings: list[NativeConversionWarning],
) -> tuple[PadShape, float, float, dict[str, Any]]:
    meta: dict[str, Any] = {}
    if isinstance(pad_def, list):
        return _decode_pad_def_v2(pad_def, source=source, record_id=record_id, warnings=warnings)
    if not isinstance(pad_def, dict):
        return (PadShape.RECT, 0.0, 0.0, meta)

    meta["raw_pad_def"] = copy.deepcopy(pad_def)
    shape_tag = str(pad_def.get("padType", "RECT")).upper()

    if shape_tag == "RECT":
        w = abs(pcb_to_mm(_safe_float(pad_def.get("width"), 0.0)))
        h = abs(pcb_to_mm(_safe_float(pad_def.get("height"), 0.0)))
        if "radius" in pad_def:
            meta["corner_radius_mm"] = abs(pcb_to_mm(_safe_float(pad_def.get("radius"), 0.0)))
        return (PadShape.RECT, w, h, meta)

    if shape_tag in ("ELLIPSE", "ROUND"):
        w = abs(pcb_to_mm(_safe_float(pad_def.get("width"), 0.0)))
        h = abs(pcb_to_mm(_safe_float(pad_def.get("height"), 0.0)))
        shape = PadShape.ROUND if abs(w - h) <= 1e-6 else PadShape.OVAL
        return (shape, w, h, meta)

    if shape_tag == "OVAL":
        w = abs(pcb_to_mm(_safe_float(pad_def.get("width"), 0.0)))
        h = abs(pcb_to_mm(_safe_float(pad_def.get("height"), 0.0)))
        return (PadShape.OVAL, w, h, meta)

    if shape_tag in ("POLYGON", "POLY"):
        pts, _ = decode_v2_single_path(pad_def.get("path", []), to_mm_fn=pcb_to_mm)
        if pts:
            xs = [pt.x for pt in pts]
            ys = [pt.y for pt in pts]
            w = max(xs) - min(xs)
            h = max(ys) - min(ys)
        else:
            w, h = 1.0, 1.0
        w = w if w > 1e-6 else 1.0
        h = h if h > 1e-6 else 1.0
        warnings.append(
            NativeConversionWarning(
                code="POLYGON_PAD_ENVELOPE",
                message=f"V3 polygon pad {record_id!r} approximated by bounding box ({w:.3f}x{h:.3f} mm)",
                source=source,
                record_tag="PAD",
                record_id=record_id,
            )
        )
        return (PadShape.POLYGON, w, h, meta)

    warnings.append(
        NativeConversionWarning(
            code="UNSUPPORTED_PAD_SHAPE",
            message=f"Unsupported V3 pad shape {shape_tag!r}; defaulted to RECT",
            source=source,
            record_tag="PAD",
            record_id=record_id,
        )
    )
    return (PadShape.RECT, 1.0, 1.0, meta)


def import_v3_footprint_doc(
    v3_doc: dict[str, Any],
    *,
    warnings: list[NativeConversionWarning],
) -> tuple[LIB_Footprint, dict[str, Any]]:
    """Convert a parsed V3 FOOTPRINT log-document into a LIB_Footprint plus raw metadata."""
    doc_head = v3_doc.get("doc_head") if isinstance(v3_doc.get("doc_head"), dict) else {}
    raw_uuid = str(doc_head.get("uuid") or "")
    clean_uuid = sanitize_uuid(raw_uuid or "v3_fp", prefix="fp")
    source_label = f"v3_footprint:{raw_uuid}"

    ordered = _iter_v3_records(v3_doc)
    meta_data: dict[str, Any] = {}
    pads: list[LIB_FootprintPad] = []
    silkscreen: list[dict[str, Any]] = []
    courtyard_pts: list[tuple[float, float]] = []
    used_pad_numbers: set[str] = set()
    pad_number_map: dict[str, str] = {}
    pad_meta: dict[str, dict[str, Any]] = {}
    unmapped_records: list[dict[str, Any]] = []
    step_model: str | None = None
    mech_counter = 1

    for rec in ordered:
        rec_type = rec["type"]
        rec_id = rec["id"]
        data = rec["data"]

        if rec_type == "META":
            meta_data = copy.deepcopy(data)
            continue
        if rec_type == "ATTR":
            if str(data.get("key", "")) in ("3D Model", "3D Model Title") and data.get("value"):
                step_model = str(data["value"])
            unmapped_records.append(copy.deepcopy(rec))
            continue
        if rec_type == "PAD":
            raw_pad_num = str(
                data.get("num") if data.get("num") is not None else data.get("padNumber", "")
            ).strip()
            pad_num, was_changed = _disambiguate_label(raw_pad_num, used_pad_numbers, "M", mech_counter)
            if not raw_pad_num:
                mech_counter += 1
                warnings.append(
                    NativeConversionWarning(
                        code="UNNUMBERED_PAD",
                        message=f"V3 footprint mechanical pad {rec_id!r} assigned pad_number {pad_num!r}",
                        source=source_label,
                        record_tag="PAD",
                        record_id=rec_id,
                    )
                )
            elif was_changed:
                warnings.append(
                    NativeConversionWarning(
                        code="DUPLICATE_PAD_NUMBER",
                        message=f"V3 footprint duplicate pad {raw_pad_num!r} disambiguated to {pad_num!r}",
                        source=source_label,
                        record_tag="PAD",
                        record_id=rec_id,
                    )
                )
            pad_number_map[pad_num] = raw_pad_num

            layer_id = _safe_int(data.get("layerId"), 1)
            x_mm = pcb_to_mm(_safe_float(data.get("centerX", data.get("x"))))
            y_mm = pcb_to_mm(_safe_float(data.get("centerY", data.get("y"))))
            rot_deg = _safe_float(data.get("padAngle", data.get("angle", 0.0)))
            plated = bool(data.get("plated", True))
            hole_def = data.get("hole") if "hole" in data else data.get("holeDef")
            pad_def = data.get("defaultPad") if "defaultPad" in data else data.get("padDef")

            shape, w_mm, h_mm, shape_meta = _decode_pad_def_v3(
                pad_def,
                source=source_label,
                record_id=rec_id,
                warnings=warnings,
            )
            pad_type, drill_mm, w_mm, h_mm, hole_meta = _decode_hole_and_pad_type(
                hole_def,
                plated,
                w_mm,
                h_mm,
                source=source_label,
                record_id=rec_id,
                warnings=warnings,
            )
            pads.append(
                LIB_FootprintPad(
                    pad_number=pad_num,
                    shape=shape,
                    pad_type=pad_type,
                    x=x_mm,
                    y=y_mm,
                    width=w_mm,
                    height=h_mm,
                    drill_diameter=drill_mm,
                    layer=layer_id,
                    rotation=rot_deg,
                )
            )
            courtyard_pts.extend(_pad_bbox_corners(x_mm, y_mm, w_mm, h_mm, rot_deg))
            pad_meta[pad_num] = {
                "id": rec_id,
                "layer": layer_id,
                "plated": plated,
                "raw_v3_pad": copy.deepcopy(data),
                **shape_meta,
                **hole_meta,
            }
            continue
        if rec_type == "LINE":
            layer_id = _safe_int(data.get("layerId"), 3)
            x1 = pcb_to_mm(_safe_float(data.get("startX")))
            y1 = pcb_to_mm(_safe_float(data.get("startY")))
            x2 = pcb_to_mm(_safe_float(data.get("endX")))
            y2 = pcb_to_mm(_safe_float(data.get("endY")))
            w = abs(pcb_to_mm(_safe_float(data.get("width"), 6.0)))
            if layer_id in _COURTYARD_LAYERS:
                courtyard_pts.extend(((x1, y1), (x2, y2)))
            if layer_id in _SILKSCREEN_LAYERS:
                silkscreen.append(
                    {
                        "type": "line",
                        "id": rec_id,
                        "layer": layer_id,
                        "x1": x1,
                        "y1": y1,
                        "x2": x2,
                        "y2": y2,
                        "width": w,
                    }
                )
            else:
                unmapped_records.append(copy.deepcopy(rec))
            continue
        if rec_type == "POLY":
            layer_id = _safe_int(data.get("layerId"), 3)
            w = abs(pcb_to_mm(_safe_float(data.get("width"), 6.0)))
            pts, is_closed = decode_v2_single_path(data.get("path", []), to_mm_fn=pcb_to_mm)
            if layer_id in _COURTYARD_LAYERS:
                courtyard_pts.extend((pt.x, pt.y) for pt in pts)
            if layer_id in _SILKSCREEN_LAYERS and pts:
                silkscreen.append(
                    {
                        "type": "poly",
                        "id": rec_id,
                        "layer": layer_id,
                        "width": w,
                        "points": [[pt.x, pt.y] for pt in pts],
                        "closed": is_closed,
                    }
                )
            else:
                unmapped_records.append(copy.deepcopy(rec))
            continue
        if rec_type in ("ARC", "CARC"):
            layer_id = _safe_int(data.get("layerId"), 3)
            sx = pcb_to_mm(_safe_float(data.get("startX")))
            sy = pcb_to_mm(_safe_float(data.get("startY")))
            ex = pcb_to_mm(_safe_float(data.get("endX")))
            ey = pcb_to_mm(_safe_float(data.get("endY")))
            angle = _safe_float(data.get("angle"))
            w = abs(pcb_to_mm(_safe_float(data.get("width"), 6.0)))
            if layer_id in _COURTYARD_LAYERS:
                courtyard_pts.extend(((sx, sy), (ex, ey)))
            if layer_id in _SILKSCREEN_LAYERS:
                silkscreen.append(
                    {
                        "type": "arc",
                        "id": rec_id,
                        "layer": layer_id,
                        "start": [sx, sy],
                        "end": [ex, ey],
                        "angle": angle,
                        "width": w,
                    }
                )
            else:
                unmapped_records.append(copy.deepcopy(rec))
            continue
        if rec_type == "STRING":
            layer_id = _safe_int(data.get("layerId"), 3)
            text_val = str(data.get("text", ""))
            if layer_id in _SILKSCREEN_LAYERS and text_val.strip():
                silkscreen.append(
                    {
                        "type": "text",
                        "id": rec_id,
                        "layer": layer_id,
                        "x": pcb_to_mm(_safe_float(data.get("x"))),
                        "y": pcb_to_mm(_safe_float(data.get("y"))),
                        "text": text_val,
                        "height": abs(pcb_to_mm(_safe_float(data.get("fontSize"), 40.0))),
                        "stroke_width": abs(pcb_to_mm(_safe_float(data.get("strokeWidth"), 6.0))),
                        "rotation": _safe_float(data.get("angle", 0.0)),
                    }
                )
            else:
                unmapped_records.append(copy.deepcopy(rec))
            continue

        unmapped_records.append(copy.deepcopy(rec))

    raw_name = meta_data.get("title") or f"FP_{clean_uuid[:8]}"
    name = str(raw_name).strip() or f"FP_{clean_uuid[:8]}"
    footprint = LIB_Footprint(
        uuid=clean_uuid,
        name=name,
        pads=pads,
        silkscreen=silkscreen,
        courtyard=_extract_bbox_from_points(courtyard_pts),
        step_model=step_model,
    )
    raw_extra: dict[str, Any] = {
        "original_uuid": raw_uuid or clean_uuid,
        "original_name": name,
        "doc_head": copy.deepcopy(doc_head),
        "meta": meta_data,
        "pad_number_map": pad_number_map,
        "pad_meta": pad_meta,
        "unmapped_records": unmapped_records,
    }
    return (footprint, raw_extra)


def export_v3_footprint_doc(
    footprint: LIB_Footprint,
    *,
    raw_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Export a LIB_Footprint to a V3 log-document dict ready for serialize_v3_stream."""
    extra = raw_extra or {}
    orig_uuid = str(extra.get("original_uuid") or footprint.uuid)
    orig_name = str(extra.get("original_name") or footprint.name)

    doc_head = copy.deepcopy(extra.get("doc_head")) if isinstance(extra.get("doc_head"), dict) else {}
    doc_head["docType"] = "FOOTPRINT"
    doc_head["uuid"] = orig_uuid
    doc_head.setdefault("client", "jlceda")
    doc_head.setdefault("updateTime", 0)
    doc_head.setdefault("version", "1")

    records_map: dict[tuple[str, str], dict[str, Any]] = {}
    ordered_records: list[dict[str, Any]] = []
    ticket = 1

    def _emit(rec_type: str, rec_id: str, data: dict[str, Any]) -> None:
        nonlocal ticket
        ticket += 1
        records_map[(rec_type, rec_id)] = data
        ordered_records.append(
            {
                "type": rec_type,
                "id": rec_id,
                "ticket": ticket,
                "data": data,
            }
        )

    meta_base = copy.deepcopy(extra.get("meta")) if isinstance(extra.get("meta"), dict) else {}
    _emit(
        "META",
        "META",
        {
            **meta_base,
            "title": orig_name,
            "description": str(meta_base.get("description", "")),
            "tags": list(meta_base.get("tags", [])),
            "source": str(meta_base.get("source", "")),
        },
    )

    pad_number_map = extra.get("pad_number_map") if isinstance(extra.get("pad_number_map"), dict) else {}
    pad_meta_map = extra.get("pad_meta") if isinstance(extra.get("pad_meta"), dict) else {}

    elem_idx = 1

    def _next_id() -> str:
        nonlocal elem_idx
        eid = f"ie{elem_idx}"
        elem_idx += 1
        return eid

    for pad in footprint.pads:
        p_meta = pad_meta_map.get(pad.pad_number, {})
        pad_id = str(p_meta.get("id") or _next_id())
        orig_num = str(pad_number_map.get(pad.pad_number, pad.pad_number))
        layer_id = pad.layer
        if pad.pad_type in (PadType.THT, PadType.NPTH) and layer_id in (1, 2):
            layer_id = _safe_int(p_meta.get("layer"), 12)

        w_mil = _round_num(mm_to_pcb(pad.width))
        h_mil = _round_num(mm_to_pcb(pad.height))
        if pad.shape == PadShape.POLYGON and isinstance(p_meta.get("raw_pad_def"), dict):
            default_pad = copy.deepcopy(p_meta["raw_pad_def"])
        elif pad.shape == PadShape.ROUND:
            default_pad = {"padType": "ELLIPSE", "width": w_mil, "height": h_mil}
        elif pad.shape == PadShape.OVAL:
            default_pad = {"padType": "OVAL", "width": w_mil, "height": h_mil}
        else:
            default_pad = {
                "padType": "RECT",
                "width": w_mil,
                "height": h_mil,
                "radius": _round_num(mm_to_pcb(_safe_float(p_meta.get("corner_radius_mm"), 0.0))),
            }

        hole_obj: dict[str, Any] | None = None
        if pad.pad_type != PadType.SMD and pad.drill_diameter > 0.0:
            raw_hole = p_meta.get("raw_hole_def")
            if isinstance(raw_hole, dict) and str(raw_hole.get("holeType", "")).upper() == "SLOT":
                hole_obj = copy.deepcopy(raw_hole)
            else:
                d_mil = _round_num(mm_to_pcb(pad.drill_diameter))
                hole_obj = {"holeType": "ROUND", "width": d_mil, "height": d_mil}

        _emit(
            "PAD",
            pad_id,
            {
                "groupId": 0,
                "layerId": layer_id,
                "locked": False,
                "zIndex": None,
                "netName": "",
                "num": orig_num,
                "centerX": _round_num(mm_to_pcb(pad.x)),
                "centerY": _round_num(mm_to_pcb(pad.y)),
                "padAngle": _round_num(pad.rotation),
                "hole": hole_obj,
                "defaultPad": default_pad,
                "specialPad": [],
                "padOffsetX": 0,
                "padOffsetY": 0,
                "relativeAngle": 0,
                "plated": pad.pad_type != PadType.NPTH,
                "padType": "NORMAL",
                "topSolderExpansion": None,
                "bottomSolderExpansion": None,
                "topPasteExpansion": None,
                "bottomPasteExpansion": None,
            },
        )

    for item in footprint.silkscreen:
        item_type = item.get("type")
        item_id = str(item.get("id") or _next_id())
        layer_id = _safe_int(item.get("layer"), 3)
        if item_type == "line":
            _emit(
                "LINE",
                item_id,
                {
                    "groupId": 0,
                    "layerId": layer_id,
                    "locked": False,
                    "zIndex": None,
                    "netName": "",
                    "startX": _round_num(mm_to_pcb(_safe_float(item.get("x1")))),
                    "startY": _round_num(mm_to_pcb(_safe_float(item.get("y1")))),
                    "endX": _round_num(mm_to_pcb(_safe_float(item.get("x2")))),
                    "endY": _round_num(mm_to_pcb(_safe_float(item.get("y2")))),
                    "width": _round_num(mm_to_pcb(_safe_float(item.get("width"), 0.15))),
                },
            )
        elif item_type == "poly":
            pts = [
                Point2D(x=_safe_float(pt[0]), y=_safe_float(pt[1]))
                for pt in item.get("points", [])
                if isinstance(pt, (list, tuple)) and len(pt) >= 2
            ]
            if pts:
                _emit(
                    "POLY",
                    item_id,
                    {
                        "groupId": 0,
                        "layerId": layer_id,
                        "locked": False,
                        "zIndex": None,
                        "netName": "",
                        "width": _round_num(mm_to_pcb(_safe_float(item.get("width"), 0.15))),
                        "path": encode_v2_polyline_path(
                            pts,
                            from_mm_fn=mm_to_pcb,
                            closed=bool(item.get("closed", False)),
                        ),
                    },
                )
        elif item_type == "arc":
            st = item.get("start", [0.0, 0.0])
            en = item.get("end", [0.0, 0.0])
            _emit(
                "ARC",
                item_id,
                {
                    "groupId": 0,
                    "layerId": layer_id,
                    "locked": False,
                    "zIndex": None,
                    "netName": "",
                    "startX": _round_num(mm_to_pcb(_safe_float(st[0]))),
                    "startY": _round_num(mm_to_pcb(_safe_float(st[1]))),
                    "endX": _round_num(mm_to_pcb(_safe_float(en[0]))),
                    "endY": _round_num(mm_to_pcb(_safe_float(en[1]))),
                    "angle": _round_num(_safe_float(item.get("angle"), 90.0)),
                    "width": _round_num(mm_to_pcb(_safe_float(item.get("width"), 0.15))),
                },
            )
        elif item_type == "text":
            _emit(
                "STRING",
                item_id,
                {
                    "groupId": 0,
                    "layerId": layer_id,
                    "locked": False,
                    "zIndex": None,
                    "x": _round_num(mm_to_pcb(_safe_float(item.get("x")))),
                    "y": _round_num(mm_to_pcb(_safe_float(item.get("y")))),
                    "text": str(item.get("text", "")),
                    "fontFamily": "default",
                    "fontSize": _round_num(mm_to_pcb(_safe_float(item.get("height"), 1.0))),
                    "strokeWidth": _round_num(mm_to_pcb(_safe_float(item.get("stroke_width"), 0.15))),
                    "angle": _round_num(_safe_float(item.get("rotation"))),
                },
            )

    return {
        "doc_head": doc_head,
        "records": records_map,
        "ordered_records": ordered_records,
    }
