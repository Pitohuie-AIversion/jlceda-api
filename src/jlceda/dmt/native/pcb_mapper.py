"""Bidirectional EasyEDA Pro V2 (.epcb) and V3 (.epru/.epcb2) PCB mapper."""

from __future__ import annotations

import copy
import json
import math
import time
from collections.abc import Sequence
from typing import Any

from jlceda.core.errors import NotFoundError, ValidationError
from jlceda.core.geometry import (
    Point2D,
    arc_to_polyline,
    distance_point_to_point,
    distance_point_to_segment,
    point_in_polygon,
    polygon_area,
)
from jlceda.dmt.native.models import (
    NATIVE_HOLE_LAYER_ID,
    NativeConversionWarning,
    arc_from_endpoints_and_sweep,
    clean_simple_polygon,
    decode_v2_single_path,
    encode_v2_polyline_path,
    mm_to_pcb,
    pcb_to_mm,
    sanitize_uuid,
)
from jlceda.lib.models import LIB_Device, LIB_Footprint, LIB_FootprintPad, PadShape, PadType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.net import PCB_Net
from jlceda.pcb.primitives import (
    PCB_PrimitiveArc,
    PCB_PrimitiveComponent,
    PCB_PrimitiveHole,
    PCB_PrimitiveLine,
    PCB_PrimitivePad,
    PCB_PrimitivePour,
    PCB_PrimitiveRegion,
    PCB_PrimitiveText,
    PCB_PrimitiveVia,
)

# ---------------------------------------------------------------------------
# Constants and bidirectional code maps
# ---------------------------------------------------------------------------

_OUTLINE_LAYER_ID = int(PCB_LayerId.BOARD_OUTLINE)  # 11
_MULTI_LAYER_ID = int(PCB_LayerId.MULTI_LAYER)  # 12
_DOCUMENT_LAYER_ID = int(PCB_LayerId.DOCUMENT)  # 13
_KEEPOUT_JLC_LAYER_ID = int(PCB_LayerId.KEEPOUT)  # 47 (jlceda keepout; native HOLE!)

_V2_DEFAULT_PROHIBIT_CODES: list[int] = [1, 3, 4]
_V3_DEFAULT_PROHIBIT_TYPES: list[str] = ["TRACK", "VIA", "COPPER", "FILL"]

_V2_PROHIBIT_CODE_TO_V3: dict[int, list[str]] = {
    1: ["TRACK", "FILL"],
    2: ["COMPONENT"],
    3: ["VIA"],
    4: ["COPPER", "PLANE"],
    5: ["TRACK"],
    6: ["FILL"],
    7: ["COPPER"],
    8: ["PLANE"],
}

_V2_KEEP_PROHIBIT_CODES = frozenset({1, 2, 3, 4, 5, 6, 7, 8})
_V3_VALID_PROHIBIT_TYPES = frozenset({"COMPONENT", "VIA", "TRACK", "FILL", "COPPER", "PLANE"})

_V2_ALIGN_TO_V3: dict[int, str] = {
    0: "LEFT_BOTTOM",
    1: "CENTER_BOTTOM",
    2: "RIGHT_BOTTOM",
    3: "LEFT_MIDDLE",
    4: "CENTER_MIDDLE",
    5: "RIGHT_MIDDLE",
    6: "LEFT_TOP",
    7: "CENTER_TOP",
    8: "RIGHT_TOP",
}
_V3_ALIGN_TO_V2: dict[str, int] = {v: k for k, v in _V2_ALIGN_TO_V3.items()}

_V2_VIA_TYPE_TO_V3: dict[int, str] = {0: "NORMAL", 1: "BLIND", 2: "SUTURE"}
_V3_VIA_TYPE_TO_V2: dict[str, int] = {v: k for k, v in _V2_VIA_TYPE_TO_V3.items()}

_V2_FILL_STYLE_TO_V3: dict[int, str] = {0: "SOLID", 1: "GRID", 2: "PLANE"}
_V3_FILL_STYLE_TO_V2: dict[str, int] = {v: k for k, v in _V2_FILL_STYLE_TO_V3.items()}

_DEFAULT_LAYER_SPECS: tuple[tuple[int, str, str, str, str], ...] = (
    (1, "TOP", "Top Layer", "#ff0000", "#7f0000"),
    (2, "BOTTOM", "Bottom Layer", "#0000ff", "#00007f"),
    (3, "TOP_SILK", "Top Silkscreen Layer", "#ffcc00", "#7f6600"),
    (4, "BOT_SILK", "Bottom Silkscreen Layer", "#66cc33", "#336619"),
    (5, "TOP_SOLDER_MASK", "Top Solder Mask Layer", "#800080", "#400040"),
    (6, "BOT_SOLDER_MASK", "Bottom Solder Mask Layer", "#aa00ff", "#55007f"),
    (7, "TOP_PASTE_MASK", "Top Paste Mask Layer", "#808080", "#404040"),
    (8, "BOT_PASTE_MASK", "Bottom Paste Mask Layer", "#800000", "#400000"),
    (9, "TOP_ASSEMBLY", "Top Assembly Layer", "#33cc99", "#19664c"),
    (10, "BOT_ASSEMBLY", "Bottom Assembly Layer", "#5555ff", "#2a2a7f"),
    (11, "OUTLINE", "Board Outline Layer", "#ff00ff", "#7f007f"),
    (12, "MULTI", "Multi-Layer", "#c0c0c0", "#606060"),
    (13, "DOCUMENT", "Document Layer", "#ffffff", "#7f7f7f"),
    (15, "SIGNAL", "Inner1", "#808000", "#404000"),
    (16, "SIGNAL", "Inner2", "#008080", "#004040"),
    (17, "SIGNAL", "Inner3", "#9900ff", "#4c007f"),
    (18, "SIGNAL", "Inner4", "#ff6600", "#7f3300"),
    (47, "HOLE", "Hole Layer", "#ffffff", "#7f7f7f"),
)

_V2_HEADER_VERBATIM_TAGS = frozenset(
    {
        "LAYER_PHYS",
        "ACTIVE_LAYER",
        "RULE_TEMPLATE",
        "RULE",
        "RULE_SELECTOR",
        "PRIMITIVE",
        "SILK_OPTS",
        "PREFERENCE",
        "PANELIZE",
        "PANELIZE_STAMP",
        "PANELIZE_SIDE",
        "PANELIZE_VCUT",
        "GROUP",
    }
)

_V2_BODY_VERBATIM_TAGS = frozenset(
    {
        "CONNECT",
        "TEARDROP",
        "FPC_FILL",
        "OBJ",
        "IMAGE",
        "PROP",
        "DIMENSION",
        "SHELL",
        "CREASE",
        "SHELLCUT",
        "SHELL_ENTITY",
        "BOSS",
        "PARTITION",
        "X_NET_GROUP",
        "X_NET",
        "POURED",
        "EQLEN_GRP",
        "LAYER_3D",
        "D3_ATTRIBUTE",
        "FOOTPRINT_NET",
        "ELE_PLACEHOLDER",
        "LAYER_FILL",
    }
)

_V3_PASSTHROUGH_TYPES = frozenset(
    {
        "D3_ATTRIBUTE",
        "LAYER_3D",
        "LAYER_PHYS",
        "ACTIVE_LAYER",
        "PARTITION",
        "PRIMITIVE",
        "GROUP",
        "SILK_OPTS",
        "PREFERENCE",
        "OBJ",
        "EQLEN_GRP",
        "LAYER_FILL",
        "POURED",
        "IMAGE",
        "TEARDROP",
        "FPC_FILL",
        "SHELL",
        "CREASE",
        "SHELLCUT",
        "SHELL_ENTITY",
        "BOSS",
        "DIMENSION",
        "FOOTPRINT_NET",
        "RULE_TEMPLATE",
        "RULE",
        "RULE_SELECTOR",
        "PANELIZE",
        "X_NET_GROUP",
        "X_NET",
        "ELE_PLACEHOLDER",
    }
)

_CHAIN_TIGHT_TOL_MM = 1e-3
_CHAIN_LOOSE_TOL_MM = 0.05


# ---------------------------------------------------------------------------
# Generic utility helpers
# ---------------------------------------------------------------------------


def _warn(
    warnings: list[NativeConversionWarning] | None,
    *,
    code: str,
    message: str,
    source: str = "",
    record_tag: str = "",
    record_id: str = "",
) -> None:
    if warnings is not None:
        warnings.append(
            NativeConversionWarning(
                code=code,
                message=message,
                source=source,
                record_tag=record_tag,
                record_id=record_id,
            )
        )


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return default
            return int(float(stripped))
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes"):
            return True
        if low in ("0", "false", "no", ""):
            return False
    return bool(value)


def _clean_net(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _round_mil(value: float) -> float:
    rounded = round(float(value), 4)
    return 0.0 if rounded == 0.0 else rounded


def _is_modeled_non_hole_layer(board: PCB_Document, layer_id: int) -> bool:
    """Return True if native layer_id maps directly to a jlceda layer (excluding native 47 HOLE)."""
    return layer_id != NATIVE_HOLE_LAYER_ID and board.layer_stack.is_valid_layer(layer_id)


def _determine_copper_layers(
    used_layers: set[int],
    *,
    warnings: list[NativeConversionWarning],
    source: str,
) -> int:
    """Determine active jlceda copper layer count ({2, 4, 6}) from native layer usage."""
    unsupported_inner = sorted(lid for lid in used_layers if 19 <= lid <= 46)
    if unsupported_inner:
        _warn(
            warnings,
            code="UNSUPPORTED_COPPER_LAYER",
            message=(
                f"PCB uses Inner5+ layers {unsupported_inner}, exceeding PCB_Layer 6-layer limit; "
                "clamping stackup to 6 copper layers and preserving Inner5+ data in pcb_native_meta"
            ),
            source=source,
            record_tag="LAYER",
        )
        return 6
    if 17 in used_layers or 18 in used_layers:
        return 6
    if 15 in used_layers or 16 in used_layers:
        return 4
    return 2


def _parse_circle_path_mm(path: Any) -> tuple[float, float, float] | None:
    """If path is ['CIRCLE', cx, cy, r] with r > 0, return (cx_mm, cy_mm, r_mm)."""
    if (
        isinstance(path, list)
        and len(path) >= 4
        and isinstance(path[0], str)
        and path[0].upper() == "CIRCLE"
    ):
        cx = _safe_float(path[1], float("nan"))
        cy = _safe_float(path[2], float("nan"))
        r = _safe_float(path[3], 0.0)
        if math.isfinite(cx) and math.isfinite(cy) and r > 0.0:
            return (pcb_to_mm(cx), pcb_to_mm(cy), pcb_to_mm(r))
    return None


def _safe_decode_single_path(
    path: Any,
    *,
    to_mm_fn: Any = pcb_to_mm,
    arc_segments: int = 16,
) -> tuple[list[Point2D], bool]:
    """Decode singlePath safely, returning ([], False) on malformed native path data."""
    try:
        return decode_v2_single_path(path, to_mm_fn=to_mm_fn, arc_segments=arc_segments)
    except ValidationError:
        return ([], False)


def _prohibit_codes_to_v3(codes: Sequence[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in codes:
        if isinstance(raw, str):
            upper = raw.strip().upper()
            if upper in _V3_VALID_PROHIBIT_TYPES and upper not in seen:
                seen.add(upper)
                result.append(upper)
            continue
        code_int = _safe_int(raw, -1)
        for name in _V2_PROHIBIT_CODE_TO_V3.get(code_int, []):
            if name not in seen:
                seen.add(name)
                result.append(name)
    return result


def _prohibit_v3_to_codes(types: Sequence[Any]) -> list[int]:
    names: set[str] = set()
    for raw in types:
        if isinstance(raw, str):
            upper = raw.strip().upper()
            if upper in _V3_VALID_PROHIBIT_TYPES:
                names.add(upper)
        else:
            for mapped in _V2_PROHIBIT_CODE_TO_V3.get(_safe_int(raw, -1), []):
                names.add(mapped)
    codes: list[int] = []
    if "TRACK" in names and "FILL" in names:
        codes.append(1)
    else:
        if "TRACK" in names:
            codes.append(5)
        if "FILL" in names:
            codes.append(6)
    if "COMPONENT" in names:
        codes.append(2)
    if "VIA" in names:
        codes.append(3)
    if "COPPER" in names and "PLANE" in names:
        codes.append(4)
    else:
        if "COPPER" in names:
            codes.append(7)
        if "PLANE" in names:
            codes.append(8)
    return codes


def _v2_has_keepout_prohibit(codes: Sequence[Any]) -> bool:
    for item in codes:
        if isinstance(item, str) and item.strip().upper() in _V3_VALID_PROHIBIT_TYPES:
            return True
        if _safe_int(item, -1) in _V2_KEEP_PROHIBIT_CODES:
            return True
    return False


def _ensure_net(board: PCB_Document, net_name: str | None) -> None:
    if net_name and net_name not in board._nets:
        board._nets[net_name] = PCB_Net(name=net_name)


def _new_meta(source_format: str) -> dict[str, Any]:
    return {
        "source_format": source_format,
        "doctype": None,
        "canvas": None,
        "layers": [],
        "header_v2_records": [],
        "unmapped_v2_records": [],
        "unmapped_v3_records": [],
        "nets": {},
        "component_meta": {},
        "pad_meta": {},
        "line_meta": {},
        "arc_meta": {},
        "via_meta": {},
        "pour_meta": {},
        "region_meta": {},
        "hole_meta": {},
        "text_meta": {},
        "outline_meta": {},
        "v3_doc_head": {},
        "v3_meta": {},
    }


# ---------------------------------------------------------------------------
# Layer-11 outline chaining & loop classification
# ---------------------------------------------------------------------------


def _loops_equivalent(loop_a: Sequence[Point2D], loop_b: Sequence[Point2D], tol: float = 0.05) -> bool:
    area_a = polygon_area(loop_a)
    area_b = polygon_area(loop_b)
    max_area = max(area_a, area_b, 1e-9)
    if abs(area_a - area_b) > max(0.1, 0.01 * max_area):
        return False

    def _all_near_boundary(pts: Sequence[Point2D], poly: Sequence[Point2D]) -> bool:
        n = len(poly)
        for pt in pts:
            min_d = min(
                distance_point_to_segment(pt, poly[i], poly[(i + 1) % n])
                for i in range(n)
            )
            if min_d > tol:
                return False
        return True

    return _all_near_boundary(loop_a, loop_b) and _all_near_boundary(loop_b, loop_a)


def _find_best_chain_match(
    target: Point2D,
    remaining: list[tuple[list[Point2D], Any]],
    tol: float,
) -> tuple[int, bool, float] | None:
    """Return (index, reverse_needed, distance) for the closest remaining chain endpoint."""
    best: tuple[int, bool, float] | None = None
    for idx, (pts, _) in enumerate(remaining):
        d_start = distance_point_to_point(target, pts[0])
        if d_start <= tol and (best is None or d_start < best[2]):
            best = (idx, False, d_start)
        d_end = distance_point_to_point(target, pts[-1])
        if d_end <= tol and (best is None or d_end < best[2]):
            best = (idx, True, d_end)
    return best


def _chain_open_outline_segments(
    open_chains: list[tuple[list[Point2D], Any]],
) -> tuple[list[tuple[list[Point2D], list[Any]]], list[tuple[list[Point2D], list[Any]]]]:
    """Chain unordered open polyline/line/arc segments on layer 11 into closed loops."""
    remaining = [(list(pts), raw) for pts, raw in open_chains if len(pts) >= 2]
    closed_loops: list[tuple[list[Point2D], list[Any]]] = []
    unclosed_chains: list[tuple[list[Point2D], list[Any]]] = []

    while remaining:
        current_pts, first_raw = remaining.pop(0)
        current_raws: list[Any] = [first_raw]

        while True:
            if (
                len(current_pts) >= 3
                and distance_point_to_point(current_pts[0], current_pts[-1]) <= _CHAIN_LOOSE_TOL_MM
            ):
                closed_loops.append((current_pts, current_raws))
                break

            # Try tight tolerance first, then loose tolerance on tail, then head
            match_tail = _find_best_chain_match(current_pts[-1], remaining, _CHAIN_TIGHT_TOL_MM)
            if match_tail is None:
                match_tail = _find_best_chain_match(current_pts[-1], remaining, _CHAIN_LOOSE_TOL_MM)

            if match_tail is not None:
                idx, rev, _ = match_tail
                seg_pts, seg_raw = remaining.pop(idx)
                ordered = list(reversed(seg_pts)) if rev else seg_pts
                current_pts.extend(ordered[1:])
                current_raws.append(seg_raw)
                continue

            match_head = _find_best_chain_match(current_pts[0], remaining, _CHAIN_TIGHT_TOL_MM)
            if match_head is None:
                match_head = _find_best_chain_match(current_pts[0], remaining, _CHAIN_LOOSE_TOL_MM)

            if match_head is not None:
                idx, rev, _ = match_head
                seg_pts, seg_raw = remaining.pop(idx)
                # To attach to head (current_pts[0]), we want ordered[-1] == current_pts[0]
                ordered = seg_pts if rev else list(reversed(seg_pts))
                current_pts = ordered[:-1] + current_pts
                current_raws.append(seg_raw)
                continue

            unclosed_chains.append((current_pts, current_raws))
            break

    return closed_loops, unclosed_chains


def _apply_outline_and_cutouts(
    board: PCB_Document,
    closed_candidates: list[tuple[list[Point2D], list[Any]]],
    open_chains: list[tuple[list[Point2D], Any]],
    *,
    stash_list: list[Any],
    warnings: list[NativeConversionWarning],
    source: str,
) -> None:
    """Resolve all layer-11 shapes into one outer board outline and inner CUTOUT regions."""
    chained_closed, unclosed = _chain_open_outline_segments(open_chains)
    for _, raws in unclosed:
        for raw in raws:
            stash_list.append(raw)
        _warn(
            warnings,
            code="UNCLOSED_OUTLINE_SEGMENT",
            message="Layer-11 board outline segment(s) did not form a closed loop; stashed in pcb_native_meta",
            source=source,
            record_tag="OUTLINE",
        )

    all_closed = list(closed_candidates) + chained_closed
    cleaned_loops: list[tuple[list[Point2D], float, list[Any]]] = []

    for pts, raws in all_closed:
        cleaned = clean_simple_polygon(pts)
        if cleaned is None:
            for raw in raws:
                stash_list.append(raw)
            _warn(
                warnings,
                code="INVALID_OUTLINE_POLYGON",
                message="Layer-11 closed polygon failed simplicity check; stashed in pcb_native_meta",
                source=source,
                record_tag="OUTLINE",
            )
            continue
        area = polygon_area(cleaned)
        if any(_loops_equivalent(cleaned, existing[0]) for existing in cleaned_loops):
            continue
        cleaned_loops.append((cleaned, area, raws))

    if not cleaned_loops:
        return

    cleaned_loops.sort(key=lambda item: item[1], reverse=True)
    outer_pts, _, outer_raws = cleaned_loops[0]
    try:
        board.set_board_outline(outer_pts, auto_close=True)
    except ValidationError as exc:
        for raw in outer_raws:
            stash_list.append(raw)
        _warn(
            warnings,
            code="INVALID_OUTLINE_POLYGON",
            message=f"Could not set board outline from layer-11 outer loop: {exc}",
            source=source,
            record_tag="OUTLINE",
        )
        return

    for inner_pts, _, inner_raws in cleaned_loops[1:]:
        inside = any(point_in_polygon(pt, outer_pts, tol=1e-3) for pt in inner_pts)
        try:
            board.create_region(
                inner_pts,
                region_type="CUTOUT",
                layer=_OUTLINE_LAYER_ID,
            )
            if not inside:
                _warn(
                    warnings,
                    code="SECONDARY_OUTLINE_LOOP",
                    message=(
                        "Additional closed loop on layer 11 lies outside largest board outline; "
                        "imported as CUTOUT region on layer 11"
                    ),
                    source=source,
                    record_tag="OUTLINE",
                )
        except ValidationError as exc:
            for raw in inner_raws:
                stash_list.append(raw)
            _warn(
                warnings,
                code="INVALID_CUTOUT_POLYGON",
                message=f"Could not create CUTOUT region from layer-11 inner loop: {exc}",
                source=source,
                record_tag="OUTLINE",
            )


def _sample_native_arc_to_chain(
    start_mm: Point2D,
    end_mm: Point2D,
    sweep_deg: float,
) -> list[Point2D] | None:
    """Discretize a native endpoints+sweep arc into a polyline with exact endpoints."""
    arc_params = arc_from_endpoints_and_sweep(start_mm, end_mm, sweep_deg)
    if arc_params is None:
        return None
    center, radius, start_deg, end_deg = arc_params
    segments = max(4, min(64, int(math.ceil(abs(end_deg - start_deg) / 10.0))))
    pts = arc_to_polyline(center, radius, start_deg, end_deg, segments=segments)
    pts[0] = Point2D(x=start_mm.x, y=start_mm.y)
    pts[-1] = Point2D(x=end_mm.x, y=end_mm.y)
    return pts


# ---------------------------------------------------------------------------
# Footprint lookup, component placement, and pad parsing helpers
# ---------------------------------------------------------------------------


def _try_get_device(lib_registry: LIB_LibrariesList, raw_id: str | None) -> LIB_Device | None:
    if not raw_id:
        return None
    for candidate in (raw_id, sanitize_uuid(raw_id)):
        try:
            return lib_registry.get_device(candidate)
        except (NotFoundError, ValidationError):
            continue
    return None


def _try_get_footprint(lib_registry: LIB_LibrariesList, raw_id: str | None) -> LIB_Footprint | None:
    if not raw_id:
        return None
    candidates: list[str] = [raw_id, sanitize_uuid(raw_id)]
    if "_" in raw_id:
        base = raw_id.split("_", 1)[0]
        if base:
            candidates.extend([base, sanitize_uuid(base)])
    seen: set[str] = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        try:
            return lib_registry.get_footprint(cand)
        except (NotFoundError, ValidationError):
            continue
    return None


def _synthesize_fallback_footprint(
    comp_id: str,
    raw_fp: str | None,
    raw_dev: str | None,
    pad_numbers: Sequence[str],
) -> LIB_Footprint:
    fp_uuid = sanitize_uuid(raw_fp or raw_dev or f"fallback-fp-{comp_id}", prefix="fp")
    fp_name = (raw_fp or raw_dev or f"MISSING_FP_{comp_id}").strip() or f"MISSING_FP_{comp_id}"
    pads: list[LIB_FootprintPad] = []
    seen_nums: set[str] = set()
    for idx, pnum in enumerate(pad_numbers):
        cleaned = str(pnum).strip()
        if not cleaned or cleaned in seen_nums:
            continue
        seen_nums.add(cleaned)
        pads.append(
            LIB_FootprintPad(
                pad_number=cleaned,
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=idx * 1.27,
                y=0.0,
                width=0.6,
                height=0.6,
                layer=1,
            )
        )
    return LIB_Footprint(uuid=fp_uuid, name=fp_name, pads=pads)


def _allocate_unique_designator(
    raw_des: str,
    used_designators: set[str],
    *,
    warnings: list[NativeConversionWarning],
    source: str,
    comp_id: str,
) -> tuple[str, bool]:
    """Return (unique_designator, was_synthesized)."""
    cleaned = raw_des.strip()
    if not cleaned:
        idx = 1
        while f"M{idx}" in used_designators:
            idx += 1
        synth = f"M{idx}"
        used_designators.add(synth)
        _warn(
            warnings,
            code="SYNTHESIZED_DESIGNATOR",
            message=f"Component {comp_id!r} missing designator; synthesized {synth!r}",
            source=source,
            record_tag="COMPONENT",
            record_id=comp_id,
        )
        return synth, True

    if cleaned not in used_designators:
        used_designators.add(cleaned)
        return cleaned, False

    suffix = 2
    while f"{cleaned}_{suffix}" in used_designators:
        suffix += 1
    synth = f"{cleaned}_{suffix}"
    used_designators.add(synth)
    _warn(
        warnings,
        code="DUPLICATE_DESIGNATOR",
        message=f"Duplicate designator {cleaned!r} on component {comp_id!r}; renamed to {synth!r}",
        source=source,
        record_tag="COMPONENT",
        record_id=comp_id,
    )
    return synth, True


def _decode_v2_pad_shape(
    pad_def: Any,
    drill_mm: float,
    *,
    warnings: list[NativeConversionWarning],
    source: str,
    pad_id: str,
) -> tuple[PadShape, float, float]:
    fallback_dim = max(drill_mm + 0.4, 1.0)
    if not isinstance(pad_def, list) or not pad_def:
        return PadShape.ROUND, fallback_dim, fallback_dim

    kind = str(pad_def[0]).strip().upper()
    if kind == "RECT" and len(pad_def) >= 3:
        w = pcb_to_mm(_safe_float(pad_def[1], 0.0))
        h = pcb_to_mm(_safe_float(pad_def[2], 0.0))
        return PadShape.RECT, (w if w > 0 else fallback_dim), (h if h > 0 else fallback_dim)
    if kind == "ELLIPSE" and len(pad_def) >= 3:
        w = pcb_to_mm(_safe_float(pad_def[1], 0.0))
        h = pcb_to_mm(_safe_float(pad_def[2], 0.0))
        w = w if w > 0 else fallback_dim
        h = h if h > 0 else fallback_dim
        shape = PadShape.ROUND if abs(w - h) <= 1e-6 else PadShape.OVAL
        return shape, w, h
    if kind == "OVAL" and len(pad_def) >= 3:
        w = pcb_to_mm(_safe_float(pad_def[1], 0.0))
        h = pcb_to_mm(_safe_float(pad_def[2], 0.0))
        return PadShape.OVAL, (w if w > 0 else fallback_dim), (h if h > 0 else fallback_dim)
    if kind == "POLYGON" and len(pad_def) >= 2:
        pts, _ = _safe_decode_single_path(pad_def[1], to_mm_fn=pcb_to_mm)
        _warn(
            warnings,
            code="POLYGON_PAD_APPROXIMATED",
            message=f"Polygon standalone pad {pad_id!r} approximated by bounding box; raw shape stashed in pcb_native_meta",
            source=source,
            record_tag="PAD",
            record_id=pad_id,
        )
        if pts:
            xs = [p.x for p in pts]
            ys = [p.y for p in pts]
            w = max(xs) - min(xs)
            h = max(ys) - min(ys)
            return PadShape.POLYGON, (w if w > 1e-6 else fallback_dim), (h if h > 1e-6 else fallback_dim)
        return PadShape.POLYGON, fallback_dim, fallback_dim

    return PadShape.RECT, fallback_dim, fallback_dim


def _decode_v3_pad_shape(
    pad_def: Any,
    drill_mm: float,
    *,
    warnings: list[NativeConversionWarning],
    source: str,
    pad_id: str,
) -> tuple[PadShape, float, float]:
    fallback_dim = max(drill_mm + 0.4, 1.0)
    if not isinstance(pad_def, dict):
        return PadShape.ROUND, fallback_dim, fallback_dim
    kind = str(pad_def.get("padType") or "").strip().upper()
    if kind == "RECT":
        w = pcb_to_mm(_safe_float(pad_def.get("width"), 0.0))
        h = pcb_to_mm(_safe_float(pad_def.get("height"), 0.0))
        return PadShape.RECT, (w if w > 0 else fallback_dim), (h if h > 0 else fallback_dim)
    if kind == "ELLIPSE":
        w = pcb_to_mm(_safe_float(pad_def.get("width"), 0.0))
        h = pcb_to_mm(_safe_float(pad_def.get("height"), 0.0))
        w = w if w > 0 else fallback_dim
        h = h if h > 0 else fallback_dim
        shape = PadShape.ROUND if abs(w - h) <= 1e-6 else PadShape.OVAL
        return shape, w, h
    if kind == "OVAL":
        w = pcb_to_mm(_safe_float(pad_def.get("width"), 0.0))
        h = pcb_to_mm(_safe_float(pad_def.get("height"), 0.0))
        return PadShape.OVAL, (w if w > 0 else fallback_dim), (h if h > 0 else fallback_dim)
    if kind == "POLYGON":
        pts, _ = _safe_decode_single_path(pad_def.get("path"), to_mm_fn=pcb_to_mm)
        _warn(
            warnings,
            code="POLYGON_PAD_APPROXIMATED",
            message=f"Polygon standalone pad {pad_id!r} approximated by bounding box; raw shape stashed in pcb_native_meta",
            source=source,
            record_tag="PAD",
            record_id=pad_id,
        )
        if pts:
            xs = [p.x for p in pts]
            ys = [p.y for p in pts]
            w = max(xs) - min(xs)
            h = max(ys) - min(ys)
            return PadShape.POLYGON, (w if w > 1e-6 else fallback_dim), (h if h > 1e-6 else fallback_dim)
        return PadShape.POLYGON, fallback_dim, fallback_dim
    return PadShape.RECT, fallback_dim, fallback_dim


def _build_and_register_pad(
    board: PCB_Document,
    *,
    pad_id: str,
    raw_pad_number: str,
    layer_id: int,
    x_mm: float,
    y_mm: float,
    rotation: float,
    shape: PadShape,
    width_mm: float,
    height_mm: float,
    drill_mm: float,
    plated: bool,
    net_name: str | None,
    warnings: list[NativeConversionWarning],
    source: str,
) -> PCB_PrimitivePad | None:
    if drill_mm > 0.0:
        pad_type = PadType.THT if plated else PadType.NPTH
        target_layer = _MULTI_LAYER_ID
    else:
        pad_type = PadType.SMD
        target_layer = layer_id

    if not _is_modeled_non_hole_layer(board, target_layer):
        _warn(
            warnings,
            code="UNMODELED_LAYER",
            message=f"Standalone pad {pad_id!r} on unmodeled layer {layer_id}; stashed in pcb_native_meta",
            source=source,
            record_tag="PAD",
            record_id=pad_id,
        )
        return None

    adj_w = width_mm
    adj_h = height_mm
    if pad_type == PadType.THT and drill_mm >= min(adj_w, adj_h):
        min_pad = drill_mm + 0.05
        adj_w = max(adj_w, min_pad)
        adj_h = max(adj_h, min_pad)
        _warn(
            warnings,
            code="PAD_ANNULAR_CLAMPED",
            message=(
                f"THT pad {pad_id!r} had drill ({drill_mm:.3f} mm) >= pad size "
                f"({width_mm:.3f}x{height_mm:.3f} mm); expanded pad size for validation"
            ),
            source=source,
            record_tag="PAD",
            record_id=pad_id,
        )

    pad_num = raw_pad_number.strip()
    if not pad_num:
        pad_num = pad_id or "1"

    pad = PCB_PrimitivePad(
        pad_number=pad_num,
        shape=shape,
        pad_type=pad_type,
        layer=target_layer,
        x=x_mm,
        y=y_mm,
        width=adj_w,
        height=adj_h,
        drill_diameter=drill_mm,
        rotation=rotation,
        net_name=net_name,
        component_uuid=None,
    )
    return board.create_pad(pad)


# ---------------------------------------------------------------------------
# Shared geometry import helpers (POLY, FILL, REGION, POUR, LINE, ARC, VIA, STRING)
# ---------------------------------------------------------------------------


def _import_non_outline_poly(
    board: PCB_Document,
    *,
    rec_id: str,
    layer_id: int,
    net_name: str | None,
    width_mil: float,
    single_path: Any,
    locked: bool,
    raw_record: Any,
    meta: dict[str, Any],
    stash_list: list[Any],
    warnings: list[NativeConversionWarning],
    source: str,
) -> None:
    """Import a POLY on layer != 11 (handles Layer 47 HOLE, circles, and line decomposition)."""
    if layer_id == NATIVE_HOLE_LAYER_ID:
        circle = _parse_circle_path_mm(single_path)
        if circle is not None:
            cx_mm, cy_mm, r_mm = circle
            hole = board.create_hole(x=cx_mm, y=cy_mm, diameter=2.0 * r_mm, plated=False)
            meta["hole_meta"][hole.uuid] = {
                "native_id": rec_id,
                "source_kind": "POLY",
                "native_layer": NATIVE_HOLE_LAYER_ID,
                "width_mil": width_mil,
                "locked": locked,
            }
            return
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="NON_CIRCULAR_HOLE_LAYER",
            message=(
                f"Non-circular POLY {rec_id!r} on native Hole Layer 47 stashed in pcb_native_meta "
                "(never imported as KEEPOUT)"
            ),
            source=source,
            record_tag="POLY",
            record_id=rec_id,
        )
        return

    if not _is_modeled_non_hole_layer(board, layer_id):
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="UNMODELED_LAYER",
            message=f"POLY {rec_id!r} on unmodeled layer {layer_id} stashed in pcb_native_meta",
            source=source,
            record_tag="POLY",
            record_id=rec_id,
        )
        return

    width_mm = pcb_to_mm(width_mil) if width_mil > 0.0 else pcb_to_mm(1.0)
    circle = _parse_circle_path_mm(single_path)
    if circle is not None:
        cx_mm, cy_mm, r_mm = circle
        arc = board.create_arc(
            center=Point2D(x=cx_mm, y=cy_mm),
            radius=r_mm,
            start_angle=0.0,
            end_angle=360.0,
            width=width_mm,
            layer=layer_id,
            net_name=net_name,
        )
        meta["arc_meta"][arc.uuid] = {
            "native_id": rec_id,
            "source_kind": "POLY_CIRCLE",
            "locked": locked,
            "width_mil": width_mil,
        }
        return

    pts, is_closed = _safe_decode_single_path(single_path, to_mm_fn=pcb_to_mm, arc_segments=16)
    if len(pts) < 2:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="DEGENERATE_POLY",
            message=f"POLY {rec_id!r} decoded to < 2 vertices; stashed in pcb_native_meta",
            source=source,
            record_tag="POLY",
            record_id=rec_id,
        )
        return

    segments: list[tuple[Point2D, Point2D]] = [
        (pts[i], pts[i + 1]) for i in range(len(pts) - 1)
    ]
    if is_closed and distance_point_to_point(pts[-1], pts[0]) > 1e-6:
        segments.append((pts[-1], pts[0]))

    created_any = False
    for p1, p2 in segments:
        if distance_point_to_point(p1, p2) <= 1e-9:
            continue
        line = board.create_track(
            start=p1,
            end=p2,
            width=width_mm,
            layer=layer_id,
            net_name=net_name,
        )
        meta["line_meta"][line.uuid] = {
            "native_id": rec_id if not created_any else "",
            "source_kind": "POLY_SEGMENT",
            "locked": locked,
        }
        created_any = True

    if not created_any:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="DEGENERATE_POLY",
            message=f"POLY {rec_id!r} had zero-length segments; stashed in pcb_native_meta",
            source=source,
            record_tag="POLY",
            record_id=rec_id,
        )


def _import_fill_record(
    board: PCB_Document,
    *,
    rec_id: str,
    layer_id: int,
    net_name: str | None,
    width_mil: float,
    fill_style_str: str,
    complex_paths: Sequence[Any],
    locked: bool,
    raw_record: Any,
    outline_closed: list[tuple[list[Point2D], list[Any]]],
    meta: dict[str, Any],
    stash_list: list[Any],
    warnings: list[NativeConversionWarning],
    source: str,
) -> None:
    """Import a V2/V3 FILL record (mounting hole circles on 12/47, outline on 11, or SOLID region)."""
    if not complex_paths:
        stash_list.append(raw_record)
        return

    # Layer 47 (HOLE) or Layer 12 (MULTI) unnetted circular mounting holes
    if layer_id == NATIVE_HOLE_LAYER_ID or (layer_id == _MULTI_LAYER_ID and net_name is None):
        all_circles = [_parse_circle_path_mm(sp) for sp in complex_paths]
        if all(c is not None for c in all_circles):
            for idx, circle in enumerate(all_circles):
                assert circle is not None
                cx_mm, cy_mm, r_mm = circle
                hole = board.create_hole(x=cx_mm, y=cy_mm, diameter=2.0 * r_mm, plated=False)
                meta["hole_meta"][hole.uuid] = {
                    "native_id": rec_id if idx == 0 else "",
                    "source_kind": "FILL",
                    "native_layer": layer_id,
                    "width_mil": width_mil,
                    "fill_style": fill_style_str,
                    "locked": locked,
                }
            return
        if layer_id == NATIVE_HOLE_LAYER_ID:
            stash_list.append(raw_record)
            _warn(
                warnings,
                code="NON_CIRCULAR_HOLE_LAYER",
                message=(
                    f"Non-circular FILL {rec_id!r} on native Hole Layer 47 stashed in pcb_native_meta "
                    "(never imported as KEEPOUT)"
                ),
                source=source,
                record_tag="FILL",
                record_id=rec_id,
            )
            return

    if layer_id == _OUTLINE_LAYER_ID:
        for sp in complex_paths:
            pts, _ = _safe_decode_single_path(sp, to_mm_fn=pcb_to_mm, arc_segments=16)
            if len(pts) >= 3:
                outline_closed.append((pts, [raw_record]))
        return

    if not _is_modeled_non_hole_layer(board, layer_id):
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="UNMODELED_LAYER",
            message=f"FILL {rec_id!r} on unmodeled layer {layer_id} stashed in pcb_native_meta",
            source=source,
            record_tag="FILL",
            record_id=rec_id,
        )
        return

    outer_pts, _ = _safe_decode_single_path(complex_paths[0], to_mm_fn=pcb_to_mm, arc_segments=16)
    cleaned = clean_simple_polygon(outer_pts)
    if cleaned is None:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="NON_SIMPLE_FILL_POLYGON",
            message=f"FILL {rec_id!r} outer polygon failed simplicity check; stashed in pcb_native_meta",
            source=source,
            record_tag="FILL",
            record_id=rec_id,
        )
        return

    if len(complex_paths) > 1:
        _warn(
            warnings,
            code="FILL_HOLES_STASHED",
            message=f"FILL {rec_id!r} has {len(complex_paths) - 1} inner hole(s); outer polygon imported and full paths saved in pcb_native_meta",
            source=source,
            record_tag="FILL",
            record_id=rec_id,
        )

    region = board.create_region(cleaned, region_type="SOLID", layer=layer_id)
    meta["region_meta"][region.uuid] = {
        "native_id": rec_id,
        "source_kind": "FILL",
        "native_layer": layer_id,
        "net_name": net_name or "",
        "width_mil": width_mil,
        "fill_style": fill_style_str,
        "complex_paths": copy.deepcopy(list(complex_paths)),
        "locked": locked,
    }


def _import_pour_record(
    board: PCB_Document,
    *,
    rec_id: str,
    layer_id: int,
    net_name: str | None,
    width_mil: float,
    pour_name: str,
    order: int,
    complex_paths: Sequence[Any],
    pour_def: Any,
    keep_island: bool,
    locked: bool,
    raw_record: Any,
    meta: dict[str, Any],
    stash_list: list[Any],
    warnings: list[NativeConversionWarning],
    source: str,
) -> None:
    if not board.layer_stack.is_copper_layer(layer_id):
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="UNMODELED_POUR_LAYER",
            message=f"POUR {rec_id!r} on non-active copper layer {layer_id} stashed in pcb_native_meta",
            source=source,
            record_tag="POUR",
            record_id=rec_id,
        )
        return

    if not net_name:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="POUR_MISSING_NET",
            message=f"POUR {rec_id!r} has empty net name; stashed in pcb_native_meta",
            source=source,
            record_tag="POUR",
            record_id=rec_id,
        )
        return

    if not complex_paths:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="EMPTY_POUR_POLYGON",
            message=f"POUR {rec_id!r} has empty path; stashed in pcb_native_meta",
            source=source,
            record_tag="POUR",
            record_id=rec_id,
        )
        return

    outer_pts, _ = _safe_decode_single_path(complex_paths[0], to_mm_fn=pcb_to_mm, arc_segments=16)
    cleaned = clean_simple_polygon(outer_pts)
    if cleaned is None:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="NON_SIMPLE_POUR_POLYGON",
            message=f"POUR {rec_id!r} polygon failed simplicity check; stashed in pcb_native_meta",
            source=source,
            record_tag="POUR",
            record_id=rec_id,
        )
        return

    if len(complex_paths) > 1:
        _warn(
            warnings,
            code="POUR_HOLES_STASHED",
            message=f"POUR {rec_id!r} has {len(complex_paths) - 1} inner hole(s); outer ring imported and full paths saved in pcb_native_meta",
            source=source,
            record_tag="POUR",
            record_id=rec_id,
        )

    pour = board.create_pour(
        points=cleaned,
        net_name=net_name,
        layer=layer_id,
        clearance_mm=0.2,
        thermal_relief=True,
        priority=order,
    )
    meta["pour_meta"][pour.uuid] = {
        "native_id": rec_id,
        "width_mil": width_mil,
        "name": pour_name,
        "pour_def": copy.deepcopy(pour_def),
        "keep_island": keep_island,
        "locked": locked,
        "complex_paths": copy.deepcopy(list(complex_paths)),
    }


def _import_region_record(
    board: PCB_Document,
    *,
    rec_id: str,
    layer_id: int,
    width_mil: float,
    prohibit_codes: list[int],
    prohibit_types: list[str],
    is_keepout: bool,
    region_name: str,
    complex_paths: Sequence[Any],
    locked: bool,
    raw_record: Any,
    meta: dict[str, Any],
    stash_list: list[Any],
    warnings: list[NativeConversionWarning],
    source: str,
) -> None:
    if not is_keepout:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="CONSTRAINT_REGION_STASHED",
            message=f"Non-keepout REGION {rec_id!r} (constraint/rule region) stashed in pcb_native_meta",
            source=source,
            record_tag="REGION",
            record_id=rec_id,
        )
        return

    if not complex_paths:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="EMPTY_REGION_POLYGON",
            message=f"REGION {rec_id!r} has empty path; stashed in pcb_native_meta",
            source=source,
            record_tag="REGION",
            record_id=rec_id,
        )
        return

    outer_pts, _ = _safe_decode_single_path(complex_paths[0], to_mm_fn=pcb_to_mm, arc_segments=16)
    cleaned = clean_simple_polygon(outer_pts)
    if cleaned is None:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="NON_SIMPLE_REGION_POLYGON",
            message=f"REGION {rec_id!r} polygon failed simplicity check; stashed in pcb_native_meta",
            source=source,
            record_tag="REGION",
            record_id=rec_id,
        )
        return

    if _is_modeled_non_hole_layer(board, layer_id):
        target_layer = layer_id
    else:
        target_layer = _KEEPOUT_JLC_LAYER_ID
        _warn(
            warnings,
            code="KEEPOUT_UNMODELED_LAYER_MAPPED",
            message=(
                f"Keepout REGION {rec_id!r} on unmodeled native layer {layer_id} "
                f"mapped to jlceda PCB_LayerId.KEEPOUT ({_KEEPOUT_JLC_LAYER_ID})"
            ),
            source=source,
            record_tag="REGION",
            record_id=rec_id,
        )

    region = board.create_region(cleaned, region_type="KEEPOUT", layer=target_layer)
    meta["region_meta"][region.uuid] = {
        "native_id": rec_id,
        "source_kind": "REGION",
        "native_layer": layer_id,
        "width_mil": width_mil,
        "prohibit_codes": list(prohibit_codes),
        "prohibit_types": list(prohibit_types),
        "name": region_name,
        "locked": locked,
        "complex_paths": copy.deepcopy(list(complex_paths)),
    }


def _import_line_record(
    board: PCB_Document,
    *,
    rec_id: str,
    layer_id: int,
    net_name: str | None,
    x1_mil: float,
    y1_mil: float,
    x2_mil: float,
    y2_mil: float,
    width_mil: float,
    locked: bool,
    raw_record: Any,
    outline_open: list[tuple[list[Point2D], Any]],
    meta: dict[str, Any],
    stash_list: list[Any],
    warnings: list[NativeConversionWarning],
    source: str,
) -> None:
    p1 = Point2D(x=pcb_to_mm(x1_mil), y=pcb_to_mm(y1_mil))
    p2 = Point2D(x=pcb_to_mm(x2_mil), y=pcb_to_mm(y2_mil))

    if layer_id == _OUTLINE_LAYER_ID:
        if distance_point_to_point(p1, p2) > 1e-6:
            outline_open.append(([p1, p2], raw_record))
        else:
            stash_list.append(raw_record)
        return

    if layer_id == NATIVE_HOLE_LAYER_ID:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="NON_CIRCULAR_HOLE_LAYER",
            message=f"LINE {rec_id!r} on native Hole Layer 47 stashed in pcb_native_meta (never imported as KEEPOUT)",
            source=source,
            record_tag="LINE",
            record_id=rec_id,
        )
        return

    if not _is_modeled_non_hole_layer(board, layer_id):
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="UNMODELED_LAYER",
            message=f"LINE {rec_id!r} on unmodeled layer {layer_id} stashed in pcb_native_meta",
            source=source,
            record_tag="LINE",
            record_id=rec_id,
        )
        return

    if width_mil <= 0.0:
        width_mm = pcb_to_mm(1.0)
        _warn(
            warnings,
            code="NON_POSITIVE_WIDTH",
            message=f"LINE {rec_id!r} had width <= 0 ({width_mil} mil); clamped to 1 mil",
            source=source,
            record_tag="LINE",
            record_id=rec_id,
        )
    else:
        width_mm = pcb_to_mm(width_mil)

    line = board.create_track(start=p1, end=p2, width=width_mm, layer=layer_id, net_name=net_name)
    meta["line_meta"][line.uuid] = {
        "native_id": rec_id,
        "locked": locked,
        "raw_width_mil": width_mil,
    }


def _import_arc_record(
    board: PCB_Document,
    *,
    rec_id: str,
    rec_tag: str,
    layer_id: int,
    net_name: str | None,
    sx_mil: float,
    sy_mil: float,
    ex_mil: float,
    ey_mil: float,
    sweep_deg: float,
    width_mil: float,
    arc_type: str,
    locked: bool,
    raw_record: Any,
    outline_open: list[tuple[list[Point2D], Any]],
    meta: dict[str, Any],
    stash_list: list[Any],
    warnings: list[NativeConversionWarning],
    source: str,
) -> None:
    p1 = Point2D(x=pcb_to_mm(sx_mil), y=pcb_to_mm(sy_mil))
    p2 = Point2D(x=pcb_to_mm(ex_mil), y=pcb_to_mm(ey_mil))

    if layer_id == _OUTLINE_LAYER_ID:
        chain = _sample_native_arc_to_chain(p1, p2, sweep_deg)
        if chain is not None:
            outline_open.append((chain, raw_record))
        else:
            stash_list.append(raw_record)
            _warn(
                warnings,
                code="DEGENERATE_OUTLINE_ARC",
                message=f"{rec_tag} {rec_id!r} on layer 11 could not be resolved; stashed in pcb_native_meta",
                source=source,
                record_tag=rec_tag,
                record_id=rec_id,
            )
        return

    if layer_id == NATIVE_HOLE_LAYER_ID:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="NON_CIRCULAR_HOLE_LAYER",
            message=f"{rec_tag} {rec_id!r} on native Hole Layer 47 stashed in pcb_native_meta (never imported as KEEPOUT)",
            source=source,
            record_tag=rec_tag,
            record_id=rec_id,
        )
        return

    if not _is_modeled_non_hole_layer(board, layer_id):
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="UNMODELED_LAYER",
            message=f"{rec_tag} {rec_id!r} on unmodeled layer {layer_id} stashed in pcb_native_meta",
            source=source,
            record_tag=rec_tag,
            record_id=rec_id,
        )
        return

    arc_params = arc_from_endpoints_and_sweep(p1, p2, sweep_deg)
    if arc_params is None:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="DEGENERATE_ARC",
            message=f"{rec_tag} {rec_id!r} is degenerate (sweep={sweep_deg}); stashed in pcb_native_meta",
            source=source,
            record_tag=rec_tag,
            record_id=rec_id,
        )
        return

    center, radius, start_deg, end_deg = arc_params
    width_mm = pcb_to_mm(width_mil) if width_mil > 0.0 else pcb_to_mm(1.0)
    arc = board.create_arc(
        center=center,
        radius=radius,
        start_angle=start_deg,
        end_angle=end_deg,
        width=width_mm,
        layer=layer_id,
        net_name=net_name,
    )
    meta["arc_meta"][arc.uuid] = {
        "native_id": rec_id,
        "arc_type": arc_type,
        "locked": locked,
    }


def _import_via_record(
    board: PCB_Document,
    *,
    rec_id: str,
    net_name: str | None,
    rule_name: str,
    cx_mil: float,
    cy_mil: float,
    hole_mil: float,
    dia_mil: float,
    via_type_str: str,
    top_solder_exp: Any,
    bot_solder_exp: Any,
    locked: bool,
    unused_inner_layers: list[int],
    raw_record: Any,
    meta: dict[str, Any],
    stash_list: list[Any],
    warnings: list[NativeConversionWarning],
    source: str,
) -> None:
    hole_mm = pcb_to_mm(hole_mil)
    dia_mm = pcb_to_mm(dia_mil)
    if hole_mm <= 0.0 or dia_mm <= 0.0:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="DEGENERATE_VIA",
            message=f"VIA {rec_id!r} has non-positive diameter/hole ({dia_mil}/{hole_mil} mil); stashed",
            source=source,
            record_tag="VIA",
            record_id=rec_id,
        )
        return

    if hole_mm > dia_mm:
        dia_mm = hole_mm
        _warn(
            warnings,
            code="VIA_DIAMETER_CLAMPED",
            message=f"VIA {rec_id!r} drill ({hole_mil} mil) exceeded diameter ({dia_mil} mil); clamped",
            source=source,
            record_tag="VIA",
            record_id=rec_id,
        )

    if via_type_str == "BLIND":
        _warn(
            warnings,
            code="BLIND_VIA_SPAN_APPROXIMATED",
            message=f"Blind/buried VIA {rec_id!r} imported with Top-Bottom span; rule/type preserved in pcb_native_meta",
            source=source,
            record_tag="VIA",
            record_id=rec_id,
        )

    via = board.create_via(
        x=pcb_to_mm(cx_mil),
        y=pcb_to_mm(cy_mil),
        diameter=dia_mm,
        drill_diameter=hole_mm,
        net_name=net_name,
        start_layer=int(PCB_LayerId.TOP_LAYER),
        end_layer=int(PCB_LayerId.BOTTOM_LAYER),
    )
    meta["via_meta"][via.uuid] = {
        "native_id": rec_id,
        "rule_name": rule_name,
        "via_type": via_type_str,
        "top_solder_exp": top_solder_exp,
        "bot_solder_exp": bot_solder_exp,
        "locked": locked,
        "unused_inner_layers": list(unused_inner_layers),
    }


def _import_text_record(
    board: PCB_Document,
    *,
    rec_id: str,
    layer_id: int,
    x_mil: float,
    y_mil: float,
    text: str,
    font_family: str,
    font_size_mil: float,
    stroke_width_mil: float,
    bold: bool,
    italic: bool,
    origin_v2: int,
    angle: float,
    reverse: bool,
    expansion: float,
    mirror: bool,
    locked: bool,
    raw_record: Any,
    meta: dict[str, Any],
    stash_list: list[Any],
    warnings: list[NativeConversionWarning],
    source: str,
) -> None:
    if not isinstance(text, str) or not text.strip():
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="EMPTY_TEXT",
            message=f"STRING {rec_id!r} has empty/whitespace text; stashed in pcb_native_meta",
            source=source,
            record_tag="STRING",
            record_id=rec_id,
        )
        return

    if layer_id == NATIVE_HOLE_LAYER_ID:
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="NON_CIRCULAR_HOLE_LAYER",
            message=f"STRING {rec_id!r} on native Hole Layer 47 stashed in pcb_native_meta (never imported as KEEPOUT)",
            source=source,
            record_tag="STRING",
            record_id=rec_id,
        )
        return

    if not _is_modeled_non_hole_layer(board, layer_id):
        stash_list.append(raw_record)
        _warn(
            warnings,
            code="UNMODELED_LAYER",
            message=f"STRING {rec_id!r} on unmodeled layer {layer_id} stashed in pcb_native_meta",
            source=source,
            record_tag="STRING",
            record_id=rec_id,
        )
        return

    height_mm = pcb_to_mm(font_size_mil) if font_size_mil > 0.0 else 1.0
    stroke_mm = pcb_to_mm(stroke_width_mil) if stroke_width_mil > 0.0 else 0.15
    txt = board.create_text(
        text=text,
        x=pcb_to_mm(x_mil),
        y=pcb_to_mm(y_mil),
        layer=layer_id,
        height=height_mm,
        stroke_width=stroke_mm,
        rotation=angle,
        mirrored=mirror,
    )
    meta["text_meta"][txt.uuid] = {
        "native_id": rec_id,
        "font_family": font_family,
        "bold": bold,
        "italic": italic,
        "origin_v2": origin_v2,
        "origin_v3": _V2_ALIGN_TO_V3.get(origin_v2, "LEFT_MIDDLE"),
        "reverse": reverse,
        "expansion": expansion,
        "locked": locked,
    }


def _place_native_component(
    board: PCB_Document,
    lib_registry: LIB_LibrariesList,
    *,
    comp_id: str,
    group_id: Any,
    layer_id: int,
    x_mil: float,
    y_mil: float,
    angle: float,
    raw_attrs_dict: dict[str, Any],
    locked: bool,
    attr_map: dict[str, str],
    raw_attr_records: list[Any],
    pad_nets: list[tuple[str, str, str]],
    used_designators: set[str],
    meta: dict[str, Any],
    warnings: list[NativeConversionWarning],
    source: str,
    v3_extra: dict[str, Any] | None = None,
) -> PCB_PrimitiveComponent:
    raw_fp = str(attr_map.get("Footprint") or "").strip() or None
    raw_dev = str(attr_map.get("Device") or "").strip() or None

    device = _try_get_device(lib_registry, raw_dev)
    footprint = _try_get_footprint(lib_registry, raw_fp)
    if footprint is None and device is not None and device.footprint_uuid:
        footprint = _try_get_footprint(lib_registry, device.footprint_uuid)

    if footprint is None:
        footprint = _synthesize_fallback_footprint(
            comp_id,
            raw_fp,
            raw_dev,
            [pnum for pnum, _, _ in pad_nets],
        )
        _warn(
            warnings,
            code="MISSING_FOOTPRINT",
            message=(
                f"Footprint {raw_fp or raw_dev or comp_id!r} for component {comp_id!r} "
                "not found in library; synthesized fallback footprint"
            ),
            source=source,
            record_tag="COMPONENT",
            record_id=comp_id,
        )

    raw_des = str(attr_map.get("Designator") or "")
    designator, synthesized = _allocate_unique_designator(
        raw_des,
        used_designators,
        warnings=warnings,
        source=source,
        comp_id=comp_id,
    )

    comp_layer = layer_id
    if comp_layer not in (int(PCB_LayerId.TOP_LAYER), int(PCB_LayerId.BOTTOM_LAYER)):
        _warn(
            warnings,
            code="INVALID_COMPONENT_LAYER",
            message=f"Component {comp_id!r} on invalid layer {comp_layer}; coerced to TopLayer (1)",
            source=source,
            record_tag="COMPONENT",
            record_id=comp_id,
        )
        comp_layer = int(PCB_LayerId.TOP_LAYER)

    value = str(
        attr_map.get("Value")
        or raw_attrs_dict.get("Value")
        or raw_attrs_dict.get("value")
        or (device.attributes.get("value", "") if device is not None else "")
        or ""
    )
    lcsc_raw = (
        attr_map.get("Supplier Part")
        or attr_map.get("LCSC Part")
        or raw_attrs_dict.get("Supplier Part")
        or (device.lcsc_part if device is not None else None)
    )
    lcsc_part = str(lcsc_raw).strip() if lcsc_raw and str(lcsc_raw).strip() else None

    comp_attributes: dict[str, Any] = copy.deepcopy(raw_attrs_dict)
    for k, v in attr_map.items():
        if k not in ("Designator", "Value"):
            comp_attributes[k] = v
    if synthesized:
        comp_attributes["native_raw_designator"] = raw_des

    comp = board.place_component(
        designator=designator,
        footprint=footprint,
        x=pcb_to_mm(x_mil),
        y=pcb_to_mm(y_mil),
        rotation=angle,
        layer=comp_layer,
        value=value,
        lcsc_part=lcsc_part,
        attributes=comp_attributes,
    )
    comp.locked = bool(locked)

    pad_net_fp_ids: dict[str, str] = {}
    for pad_num, net_raw, fp_pad_id in pad_nets:
        pnum_str = str(pad_num).strip()
        if pnum_str:
            pad_net_fp_ids[pnum_str] = str(fp_pad_id)
        cleaned_net = _clean_net(net_raw)
        if not cleaned_net or not pnum_str:
            continue
        _ensure_net(board, cleaned_net)
        matched = False
        for pad in comp.pads:
            if pad.pad_number == pnum_str:
                pad.net_name = cleaned_net
                matched = True
        if matched:
            node_pair = (comp.designator, pnum_str)
            if node_pair not in board._nets[cleaned_net].nodes:
                board._nets[cleaned_net].nodes.append(node_pair)
        else:
            _warn(
                warnings,
                code="UNMATCHED_PAD_NET",
                message=(
                    f"PAD_NET references pad {pnum_str!r} on component {comp.designator!r} "
                    f"({comp_id!r}) not found in footprint {footprint.name!r}"
                ),
                source=source,
                record_tag="PAD_NET",
                record_id=comp_id,
            )

    meta["component_meta"][comp.uuid] = {
        "native_id": comp_id,
        "group_id": group_id,
        "raw_attrs_dict": copy.deepcopy(raw_attrs_dict),
        "raw_attr_records": copy.deepcopy(raw_attr_records),
        "pad_net_fp_ids": pad_net_fp_ids,
        "raw_designator": raw_des,
        "native_footprint": raw_fp or "",
        "native_device": raw_dev or "",
        "v3_extra": copy.deepcopy(v3_extra) if v3_extra else {},
    }
    return comp


# ---------------------------------------------------------------------------
# V2 PCB Import
# ---------------------------------------------------------------------------


def _scan_v2_used_layers(records: Sequence[list[Any]]) -> set[int]:
    used: set[int] = set()
    for rec in records:
        if not isinstance(rec, list) or not rec:
            continue
        tag = rec[0]
        if tag == "LAYER" and len(rec) >= 5:
            lid = _safe_int(rec[1], -1)
            status = _safe_int(rec[4], 0)
            if lid > 0 and (status & 1):
                used.add(lid)
        elif tag in ("LINE", "ARC", "CARC", "POLY", "POUR", "FILL", "PAD") and len(rec) >= 5:
            lid = _safe_int(rec[4], -1)
            if lid > 0:
                used.add(lid)
        elif tag in ("REGION", "STRING") and len(rec) >= 4:
            lid = _safe_int(rec[3], -1)
            if lid > 0:
                used.add(lid)
    return used


def import_v2_pcb(
    records: Sequence[list[Any]],
    *,
    doc_uuid: str,
    name: str,
    lib_registry: LIB_LibrariesList,
    warnings: list[NativeConversionWarning],
) -> tuple[PCB_Document, dict[str, Any]]:
    """Import EasyEDA Pro V2 (.epcb) JSON-array records into a PCB_Document and metadata dict."""
    source = f"pcb:{name}"
    meta = _new_meta("v2")

    used_layers = _scan_v2_used_layers(records)
    copper_layers = _determine_copper_layers(used_layers, warnings=warnings, source=source)

    board = PCB_Document(doc_uuid=sanitize_uuid(doc_uuid, prefix="pcb"), name=name, copper_layers=copper_layers)

    # First pass: index COMPONENTs, ATTRs, PAD_NETs, header records, NETs
    comp_ids: set[str] = set()
    comp_attrs_by_parent: dict[str, dict[str, str]] = {}
    comp_raw_attrs_by_parent: dict[str, list[list[Any]]] = {}
    pad_nets_by_comp: dict[str, list[tuple[str, str, str]]] = {}

    for rec in records:
        if not isinstance(rec, list) or not rec:
            continue
        tag = rec[0]
        if tag == "COMPONENT" and len(rec) >= 2:
            comp_ids.add(str(rec[1]))

    for rec in records:
        if not isinstance(rec, list) or not rec:
            continue
        tag = rec[0]
        if tag == "ATTR" and len(rec) >= 9:
            parent_id = str(rec[3])
            if parent_id in comp_ids:
                key = str(rec[7])
                val = "" if rec[8] is None else str(rec[8])
                comp_attrs_by_parent.setdefault(parent_id, {})[key] = val
                comp_raw_attrs_by_parent.setdefault(parent_id, []).append(copy.deepcopy(rec))
            else:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))
        elif tag == "PAD_NET" and len(rec) >= 4:
            cid = str(rec[1])
            pnum = "" if rec[2] is None else str(rec[2])
            net_val = "" if rec[3] is None else str(rec[3])
            fp_pad_id = str(rec[4]) if len(rec) >= 5 and rec[4] is not None else ""
            if cid in comp_ids:
                pad_nets_by_comp.setdefault(cid, []).append((pnum, net_val, fp_pad_id))
            else:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))

    outline_closed: list[tuple[list[Point2D], list[Any]]] = []
    outline_open: list[tuple[list[Point2D], Any]] = []
    used_designators: set[str] = set()

    # Second pass: process all remaining records in order
    for rec in records:
        if not isinstance(rec, list) or not rec:
            continue
        tag = rec[0]

        if tag == "DOCTYPE":
            meta["doctype"] = copy.deepcopy(rec)
            continue
        if tag == "CANVAS":
            meta["canvas"] = copy.deepcopy(rec)
            continue
        if tag == "LAYER":
            meta["layers"].append(copy.deepcopy(rec))
            continue
        if tag in _V2_HEADER_VERBATIM_TAGS:
            meta["header_v2_records"].append(copy.deepcopy(rec))
            continue
        if tag in _V2_BODY_VERBATIM_TAGS:
            meta["unmapped_v2_records"].append(copy.deepcopy(rec))
            continue
        if tag in ("ATTR", "PAD_NET"):
            continue

        if tag == "NET":
            if len(rec) >= 2:
                net_name = _clean_net(rec[1])
                if net_name is None:
                    meta["unmapped_v2_records"].append(copy.deepcopy(rec))
                else:
                    _ensure_net(board, net_name)
                    meta["nets"][net_name] = copy.deepcopy(rec)
            continue

        if tag == "COMPONENT":
            if len(rec) < 7:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))
                continue
            cid = str(rec[1])
            group_id = rec[2]
            layer_id = _safe_int(rec[3], 1)
            x_mil = _safe_float(rec[4], 0.0)
            y_mil = _safe_float(rec[5], 0.0)
            angle = _safe_float(rec[6], 0.0)
            raw_attrs_dict = dict(rec[7]) if len(rec) >= 8 and isinstance(rec[7], dict) else {}
            locked = _safe_bool(rec[8], False) if len(rec) >= 9 else False
            _place_native_component(
                board,
                lib_registry,
                comp_id=cid,
                group_id=group_id,
                layer_id=layer_id,
                x_mil=x_mil,
                y_mil=y_mil,
                angle=angle,
                raw_attrs_dict=raw_attrs_dict,
                locked=locked,
                attr_map=comp_attrs_by_parent.get(cid, {}),
                raw_attr_records=comp_raw_attrs_by_parent.get(cid, []),
                pad_nets=pad_nets_by_comp.get(cid, []),
                used_designators=used_designators,
                meta=meta,
                warnings=warnings,
                source=source,
            )
            continue

        if tag == "PAD":
            if len(rec) < 11:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))
                continue
            pad_id = str(rec[1])
            net_name = _clean_net(rec[3])
            layer_id = _safe_int(rec[4], 1)
            raw_pnum = "" if rec[5] is None else str(rec[5])
            x_mil = _safe_float(rec[6], 0.0)
            y_mil = _safe_float(rec[7], 0.0)
            angle = _safe_float(rec[8], 0.0)
            hole_def = rec[9]
            pad_def = rec[10]
            plated = _safe_bool(rec[15], True) if len(rec) >= 16 else True

            drill_mm = 0.0
            if isinstance(hole_def, list) and len(hole_def) >= 3:
                hkind = str(hole_def[0]).strip().upper()
                hw = _safe_float(hole_def[1], 0.0)
                hh = _safe_float(hole_def[2], 0.0)
                if hkind == "ROUND":
                    drill_mm = pcb_to_mm(max(hw, hh)) if max(hw, hh) > 0.0 else 0.0
                else:
                    dim = min(hw, hh) if (hw > 0.0 and hh > 0.0) else max(hw, hh)
                    drill_mm = pcb_to_mm(dim) if dim > 0.0 else 0.0
                    _warn(
                        warnings,
                        code="SLOTTED_OR_NONROUND_PAD_HOLE",
                        message=f"Standalone pad {pad_id!r} has non-round hole {hole_def!r}; approximated as round drill",
                        source=source,
                        record_tag="PAD",
                        record_id=pad_id,
                    )

            shape, w_mm, h_mm = _decode_v2_pad_shape(
                pad_def, drill_mm, warnings=warnings, source=source, pad_id=pad_id
            )
            pad_obj = _build_and_register_pad(
                board,
                pad_id=pad_id,
                raw_pad_number=raw_pnum,
                layer_id=layer_id,
                x_mm=pcb_to_mm(x_mil),
                y_mm=pcb_to_mm(y_mil),
                rotation=angle,
                shape=shape,
                width_mm=w_mm,
                height_mm=h_mm,
                drill_mm=drill_mm,
                plated=plated,
                net_name=net_name,
                warnings=warnings,
                source=source,
            )
            if pad_obj is None:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))
            else:
                meta["pad_meta"][pad_obj.uuid] = {
                    "native_id": pad_id,
                    "raw_pad_number": raw_pnum,
                    "raw_v2_record": copy.deepcopy(rec),
                }
            continue

        if tag == "LINE":
            if len(rec) < 10:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))
                continue
            _import_line_record(
                board,
                rec_id=str(rec[1]),
                layer_id=_safe_int(rec[4], 1),
                net_name=_clean_net(rec[3]),
                x1_mil=_safe_float(rec[5], 0.0),
                y1_mil=_safe_float(rec[6], 0.0),
                x2_mil=_safe_float(rec[7], 0.0),
                y2_mil=_safe_float(rec[8], 0.0),
                width_mil=_safe_float(rec[9], 10.0),
                locked=_safe_bool(rec[10], False) if len(rec) >= 11 else False,
                raw_record=copy.deepcopy(rec),
                outline_open=outline_open,
                meta=meta,
                stash_list=meta["unmapped_v2_records"],
                warnings=warnings,
                source=source,
            )
            continue

        if tag in ("ARC", "CARC"):
            if len(rec) < 11:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))
                continue
            _import_arc_record(
                board,
                rec_id=str(rec[1]),
                rec_tag=str(tag),
                layer_id=_safe_int(rec[4], 1),
                net_name=_clean_net(rec[3]),
                sx_mil=_safe_float(rec[5], 0.0),
                sy_mil=_safe_float(rec[6], 0.0),
                ex_mil=_safe_float(rec[7], 0.0),
                ey_mil=_safe_float(rec[8], 0.0),
                sweep_deg=_safe_float(rec[9], 0.0),
                width_mil=_safe_float(rec[10], 10.0),
                arc_type="CENT" if tag == "CARC" else "DOT",
                locked=_safe_bool(rec[11], False) if len(rec) >= 12 else False,
                raw_record=copy.deepcopy(rec),
                outline_open=outline_open,
                meta=meta,
                stash_list=meta["unmapped_v2_records"],
                warnings=warnings,
                source=source,
            )
            continue

        if tag == "VIA":
            if len(rec) < 9:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))
                continue
            via_type_int = _safe_int(rec[9], 0) if len(rec) >= 10 else 0
            unused = (
                [_safe_int(x) for x in rec[13]]
                if len(rec) >= 14 and isinstance(rec[13], list)
                else []
            )
            _import_via_record(
                board,
                rec_id=str(rec[1]),
                net_name=_clean_net(rec[3]),
                rule_name=str(rec[4] or ""),
                cx_mil=_safe_float(rec[5], 0.0),
                cy_mil=_safe_float(rec[6], 0.0),
                hole_mil=_safe_float(rec[7], 0.0),
                dia_mil=_safe_float(rec[8], 0.0),
                via_type_str=_V2_VIA_TYPE_TO_V3.get(via_type_int, "NORMAL"),
                top_solder_exp=rec[10] if len(rec) >= 11 else None,
                bot_solder_exp=rec[11] if len(rec) >= 12 else None,
                locked=_safe_bool(rec[12], False) if len(rec) >= 13 else False,
                unused_inner_layers=unused,
                raw_record=copy.deepcopy(rec),
                meta=meta,
                stash_list=meta["unmapped_v2_records"],
                warnings=warnings,
                source=source,
            )
            continue

        if tag == "POLY":
            if len(rec) < 7:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))
                continue
            layer_id = _safe_int(rec[4], 1)
            single_path = rec[6]
            if layer_id == _OUTLINE_LAYER_ID:
                pts, is_closed = _safe_decode_single_path(single_path, to_mm_fn=pcb_to_mm, arc_segments=32)
                if len(pts) >= 3 and (
                    is_closed
                    or distance_point_to_point(pts[0], pts[-1]) <= _CHAIN_LOOSE_TOL_MM
                ):
                    outline_closed.append((pts, [copy.deepcopy(rec)]))
                elif len(pts) >= 2:
                    outline_open.append((pts, copy.deepcopy(rec)))
                else:
                    meta["unmapped_v2_records"].append(copy.deepcopy(rec))
                    _warn(
                        warnings,
                        code="DEGENERATE_OUTLINE_POLY",
                        message=f"Layer-11 POLY {rec[1]!r} decoded to < 2 vertices; stashed",
                        source=source,
                        record_tag="POLY",
                        record_id=str(rec[1]),
                    )
            else:
                _import_non_outline_poly(
                    board,
                    rec_id=str(rec[1]),
                    layer_id=layer_id,
                    net_name=_clean_net(rec[3]),
                    width_mil=_safe_float(rec[5], 10.0),
                    single_path=single_path,
                    locked=_safe_bool(rec[7], False) if len(rec) >= 8 else False,
                    raw_record=copy.deepcopy(rec),
                    meta=meta,
                    stash_list=meta["unmapped_v2_records"],
                    warnings=warnings,
                    source=source,
                )
            continue

        if tag == "POUR":
            if len(rec) < 9:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))
                continue
            complex_paths = rec[8] if isinstance(rec[8], list) else []
            _import_pour_record(
                board,
                rec_id=str(rec[1]),
                layer_id=_safe_int(rec[4], 1),
                net_name=_clean_net(rec[3]),
                width_mil=_safe_float(rec[5], 10.0),
                pour_name=str(rec[6] or ""),
                order=_safe_int(rec[7], 0),
                complex_paths=complex_paths,
                pour_def=rec[9] if len(rec) >= 10 else ["SOLID", 6],
                keep_island=_safe_bool(rec[10], False) if len(rec) >= 11 else False,
                locked=_safe_bool(rec[11], False) if len(rec) >= 12 else False,
                raw_record=copy.deepcopy(rec),
                meta=meta,
                stash_list=meta["unmapped_v2_records"],
                warnings=warnings,
                source=source,
            )
            continue

        if tag == "FILL":
            if len(rec) < 8:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))
                continue
            fill_style_int = _safe_int(rec[6], 0)
            complex_paths = rec[7] if isinstance(rec[7], list) else []
            _import_fill_record(
                board,
                rec_id=str(rec[1]),
                layer_id=_safe_int(rec[4], 1),
                net_name=_clean_net(rec[3]),
                width_mil=_safe_float(rec[5], 10.0),
                fill_style_str=_V2_FILL_STYLE_TO_V3.get(fill_style_int, "SOLID"),
                complex_paths=complex_paths,
                locked=_safe_bool(rec[8], False) if len(rec) >= 9 else False,
                raw_record=copy.deepcopy(rec),
                outline_closed=outline_closed,
                meta=meta,
                stash_list=meta["unmapped_v2_records"],
                warnings=warnings,
                source=source,
            )
            continue

        if tag == "REGION":
            if len(rec) < 7:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))
                continue
            raw_codes = rec[5] if isinstance(rec[5], list) else []
            is_keepout = _v2_has_keepout_prohibit(raw_codes)
            p_types = _prohibit_codes_to_v3(raw_codes)
            p_codes = [
                _safe_int(c) for c in raw_codes if _safe_int(c, -1) in _V2_KEEP_PROHIBIT_CODES
            ]
            complex_paths = rec[6] if isinstance(rec[6], list) else []
            _import_region_record(
                board,
                rec_id=str(rec[1]),
                layer_id=_safe_int(rec[3], _MULTI_LAYER_ID),
                width_mil=_safe_float(rec[4], 10.0),
                prohibit_codes=p_codes or list(_V2_DEFAULT_PROHIBIT_CODES),
                prohibit_types=p_types or list(_V3_DEFAULT_PROHIBIT_TYPES),
                is_keepout=is_keepout,
                region_name=str(rec[8] or "") if len(rec) >= 9 else "",
                complex_paths=complex_paths,
                locked=_safe_bool(rec[7], False) if len(rec) >= 8 else False,
                raw_record=copy.deepcopy(rec),
                meta=meta,
                stash_list=meta["unmapped_v2_records"],
                warnings=warnings,
                source=source,
            )
            continue

        if tag == "STRING":
            if len(rec) < 7:
                meta["unmapped_v2_records"].append(copy.deepcopy(rec))
                continue
            _import_text_record(
                board,
                rec_id=str(rec[1]),
                layer_id=_safe_int(rec[3], int(PCB_LayerId.TOP_SILK)),
                x_mil=_safe_float(rec[4], 0.0),
                y_mil=_safe_float(rec[5], 0.0),
                text="" if rec[6] is None else str(rec[6]),
                font_family=str(rec[7] or "default") if len(rec) >= 8 else "default",
                font_size_mil=_safe_float(rec[8], 45.0) if len(rec) >= 9 else 45.0,
                stroke_width_mil=_safe_float(rec[9], 6.0) if len(rec) >= 10 else 6.0,
                bold=_safe_bool(rec[10], False) if len(rec) >= 11 else False,
                italic=_safe_bool(rec[11], False) if len(rec) >= 12 else False,
                origin_v2=_safe_int(rec[12], 3) if len(rec) >= 13 else 3,
                angle=_safe_float(rec[13], 0.0) if len(rec) >= 14 else 0.0,
                reverse=_safe_bool(rec[14], False) if len(rec) >= 15 else False,
                expansion=_safe_float(rec[15], 0.0) if len(rec) >= 16 else 0.0,
                mirror=_safe_bool(rec[16], False) if len(rec) >= 17 else False,
                locked=_safe_bool(rec[17], False) if len(rec) >= 18 else False,
                raw_record=copy.deepcopy(rec),
                meta=meta,
                stash_list=meta["unmapped_v2_records"],
                warnings=warnings,
                source=source,
            )
            continue

        # Unknown V2 record tag -> preserve verbatim
        meta["unmapped_v2_records"].append(copy.deepcopy(rec))

    _apply_outline_and_cutouts(
        board,
        outline_closed,
        outline_open,
        stash_list=meta["unmapped_v2_records"],
        warnings=warnings,
        source=source,
    )
    return board, meta


# ---------------------------------------------------------------------------
# V2 PCB Export
# ---------------------------------------------------------------------------


class _IdAllocator:
    """Deterministic unique EasyEDA Pro element ID allocator."""

    def __init__(
        self,
        external_reserved: set[str] | None = None,
        preferred_pool: set[str] | None = None,
        prefix: str = "e",
    ) -> None:
        self._external_reserved: set[str] = set(external_reserved or set())
        self._preferred_pool: set[str] = set(preferred_pool or set())
        self._claimed: set[str] = set()
        self._prefix = prefix
        self._counter = 1

    def claim(self, preferred: str | None) -> str:
        if (
            preferred
            and preferred not in self._claimed
            and preferred not in self._external_reserved
        ):
            self._claimed.add(preferred)
            return preferred
        while True:
            candidate = f"{self._prefix}{self._counter}"
            self._counter += 1
            if (
                candidate not in self._claimed
                and candidate not in self._external_reserved
                and candidate not in self._preferred_pool
            ):
                self._claimed.add(candidate)
                return candidate


def _collect_meta_id_sets(meta: dict[str, Any], *, target_format: str) -> tuple[set[str], set[str]]:
    """Collect (external_reserved_ids, modeled_preferred_ids) to guarantee zero ID collisions."""
    external: set[str] = set()
    preferred: set[str] = set()

    if target_format == "v2" and meta.get("source_format") == "v2":
        for rec in meta.get("unmapped_v2_records", []):
            if isinstance(rec, list) and len(rec) >= 2 and isinstance(rec[1], str) and rec[1]:
                external.add(rec[1])
        for rec in meta.get("header_v2_records", []):
            if isinstance(rec, list) and len(rec) >= 2 and isinstance(rec[1], str) and rec[1]:
                external.add(rec[1])
    elif target_format == "v3" and meta.get("source_format") == "v3":
        for entry in meta.get("unmapped_v3_records", []):
            if isinstance(entry, dict) and entry.get("id"):
                external.add(str(entry["id"]))

    for bucket in (
        "component_meta",
        "pad_meta",
        "line_meta",
        "arc_meta",
        "via_meta",
        "pour_meta",
        "region_meta",
        "hole_meta",
        "text_meta",
    ):
        mapping = meta.get(bucket)
        if not isinstance(mapping, dict):
            continue
        for entry in mapping.values():
            if not isinstance(entry, dict):
                continue
            nid = entry.get("native_id")
            if isinstance(nid, str) and nid:
                preferred.add(nid)
            for raw_attr in entry.get("raw_attr_records", []) or []:
                if isinstance(raw_attr, list) and len(raw_attr) >= 2 and isinstance(raw_attr[1], str):
                    preferred.add(raw_attr[1])
                elif isinstance(raw_attr, dict) and raw_attr.get("id"):
                    preferred.add(str(raw_attr["id"]))

    return external, preferred


def _build_default_v2_layers(copper_layers: int) -> list[list[Any]]:
    active_inner = set(range(15, 15 + max(0, copper_layers - 2)))
    result: list[list[Any]] = []
    for lid, ltype, lname, act_col, inact_col in _DEFAULT_LAYER_SPECS:
        if 15 <= lid <= 18:
            status = 3 if lid in active_inner else 0
        else:
            status = 3
        result.append([
            "LAYER",
            lid,
            ltype,
            lname,
            status,
            act_col,
            1,
            inact_col,
            0.5,
        ])
    return result


def _sync_v2_layers_with_board(
    raw_layers: Sequence[list[Any]],
    copper_layers: int,
) -> list[list[Any]]:
    active_inner = set(range(15, 15 + max(0, copper_layers - 2)))
    synced: list[list[Any]] = []
    seen_ids: set[int] = set()
    for rec in raw_layers:
        if not isinstance(rec, list) or len(rec) < 5 or rec[0] != "LAYER":
            continue
        item = copy.deepcopy(rec)
        lid = _safe_int(item[1], -1)
        seen_ids.add(lid)
        if 15 <= lid <= 18:
            status = _safe_int(item[4], 0)
            if lid in active_inner:
                item[4] = status | 3
            else:
                item[4] = status & ~1
        synced.append(item)

    for lid, ltype, lname, act_col, inact_col in _DEFAULT_LAYER_SPECS:
        if lid in seen_ids:
            continue
        if 15 <= lid <= 18 and lid not in active_inner:
            continue
        synced.append(["LAYER", lid, ltype, lname, 3, act_col, 1, inact_col, 0.5])
    return synced


def _encode_v2_pad(
    pad: PCB_PrimitivePad,
    pad_id: str,
    pad_meta: dict[str, Any],
) -> list[Any]:
    if pad.pad_type == PadType.SMD or pad.drill_diameter <= 0.0:
        hole_def: Any = None
    else:
        d_mil = _round_mil(mm_to_pcb(pad.drill_diameter))
        hole_def = ["ROUND", d_mil, d_mil]

    w_mil = _round_mil(mm_to_pcb(pad.width))
    h_mil = _round_mil(mm_to_pcb(pad.height))
    if pad.shape == PadShape.RECT:
        pad_def: Any = ["RECT", w_mil, h_mil, 0]
    elif pad.shape == PadShape.ROUND:
        pad_def = ["ELLIPSE", w_mil, h_mil]
    elif pad.shape == PadShape.OVAL:
        pad_def = ["OVAL", w_mil, h_mil]
    else:
        raw_rec = pad_meta.get("raw_v2_record")
        if isinstance(raw_rec, list) and len(raw_rec) >= 11:
            pad_def = copy.deepcopy(raw_rec[10])
        else:
            pad_def = ["RECT", w_mil, h_mil, 0]

    plated_int = 0 if pad.pad_type == PadType.NPTH else 1
    out_layer = _MULTI_LAYER_ID if pad.pad_type in (PadType.THT, PadType.NPTH) else pad.layer
    raw_pnum = pad_meta.get("raw_pad_number")
    out_pnum = raw_pnum if (raw_pnum == "" and pad.pad_number == pad_id) else pad.pad_number

    return [
        "PAD",
        pad_id,
        0,
        pad.net_name or "",
        out_layer,
        out_pnum,
        _round_mil(mm_to_pcb(pad.x)),
        _round_mil(mm_to_pcb(pad.y)),
        pad.rotation,
        hole_def,
        pad_def,
        [],
        0,
        0,
        0,
        plated_int,
        0,
        None,
        None,
        None,
        None,
        0,
        None,
        None,
        None,
        None,
        [],
    ]


def _resolve_keepout_export_layer(region: PCB_PrimitiveRegion, rmeta: dict[str, Any]) -> int:
    """Resolve safe native layer for KEEPOUT region (NEVER emit native layer 47 HOLE!)."""
    if region.layer != _KEEPOUT_JLC_LAYER_ID:
        return region.layer
    saved = rmeta.get("native_layer")
    if isinstance(saved, int) and saved != NATIVE_HOLE_LAYER_ID and saved > 0:
        return saved
    return _MULTI_LAYER_ID


def _build_export_component_attrs_dict(
    prim: PCB_PrimitiveComponent,
    cmeta: dict[str, Any],
) -> dict[str, Any]:
    """Build synced inline COMPONENT attrs dict from raw_attrs_dict, prim.attributes, and prim.lcsc_part."""
    attrs_dict = copy.deepcopy(cmeta.get("raw_attrs_dict") or {})
    excluded_keys = {
        "native_raw_designator",
        "Footprint",
        "Device",
        "Designator",
        "Value",
        "Supplier Part",
        "LCSC Part",
    }
    for k, v in prim.attributes.items():
        if k not in excluded_keys:
            attrs_dict[k] = v

    if "Value" in attrs_dict:
        attrs_dict["Value"] = prim.value
    elif "value" in attrs_dict and prim.value:
        attrs_dict["value"] = prim.value

    lcsc_clean = str(prim.lcsc_part).strip() if prim.lcsc_part and str(prim.lcsc_part).strip() else None
    for lcsc_key in ("Supplier Part", "LCSC Part"):
        if lcsc_key in attrs_dict:
            if lcsc_clean is not None:
                attrs_dict[lcsc_key] = lcsc_clean
            else:
                attrs_dict.pop(lcsc_key, None)
    return attrs_dict


def export_v2_pcb(
    board: PCB_Document,
    *,
    lib_registry: LIB_LibrariesList | None = None,
    pcb_native_meta: dict[str, Any] | None = None,
    warnings: list[NativeConversionWarning] | None = None,
) -> list[list[Any]]:
    """Export a PCB_Document to EasyEDA Pro V2 (.epcb) JSON-array records."""
    meta = pcb_native_meta or {}
    is_v2_source = meta.get("source_format") == "v2"
    records: list[list[Any]] = []
    ext_ids, pref_ids = _collect_meta_id_sets(meta, target_format="v2")
    alloc = _IdAllocator(external_reserved=ext_ids, preferred_pool=pref_ids)

    # 1. DOCTYPE & CANVAS
    raw_doctype = meta.get("doctype")
    if isinstance(raw_doctype, list) and raw_doctype and raw_doctype[0] == "DOCTYPE":
        records.append(copy.deepcopy(raw_doctype))
    else:
        records.append(["DOCTYPE", "PCB", "1.7"])

    raw_canvas = meta.get("canvas")
    if isinstance(raw_canvas, list) and raw_canvas and raw_canvas[0] == "CANVAS":
        records.append(copy.deepcopy(raw_canvas))
    else:
        records.append(["CANVAS", 0, 0, "mm", 20, 20, 5, 5, 1, 1, 2, 0, 5])

    # 2. LAYER stackup
    raw_layers = meta.get("layers")
    if is_v2_source and isinstance(raw_layers, list) and raw_layers:
        records.extend(_sync_v2_layers_with_board(raw_layers, board.copper_layers))
    else:
        records.extend(_build_default_v2_layers(board.copper_layers))

    # 3. Preserved V2 header records (LAYER_PHYS, ACTIVE_LAYER, RULE*, PREFERENCE, etc.)
    if is_v2_source:
        for hdr in meta.get("header_v2_records", []):
            if isinstance(hdr, list) and hdr:
                records.append(copy.deepcopy(hdr))

    # 4. NET definitions
    net_meta_map: dict[str, Any] = meta.get("nets") or {}
    for net in board.list_nets():
        saved_net = net_meta_map.get(net.name)
        if is_v2_source and isinstance(saved_net, list) and saved_net and saved_net[0] == "NET":
            records.append(copy.deepcopy(saved_net))
        else:
            records.append(["NET", net.name, None, None, 1, None, 0, None])

    # 5. Board outline on layer 11
    outline = board.get_board_outline()
    if len(outline) >= 4:
        outline_id = alloc.claim(None)
        outline_path = encode_v2_polyline_path(outline, from_mm_fn=mm_to_pcb, closed=True)
        records.append(["POLY", outline_id, 0, "", _OUTLINE_LAYER_ID, 10, outline_path, 0])

    # 6. Top-level primitives (never iterate component pads as standalone pads!)
    comp_meta_map: dict[str, Any] = meta.get("component_meta") or {}
    pad_meta_map: dict[str, Any] = meta.get("pad_meta") or {}
    line_meta_map: dict[str, Any] = meta.get("line_meta") or {}
    arc_meta_map: dict[str, Any] = meta.get("arc_meta") or {}
    via_meta_map: dict[str, Any] = meta.get("via_meta") or {}
    pour_meta_map: dict[str, Any] = meta.get("pour_meta") or {}
    region_meta_map: dict[str, Any] = meta.get("region_meta") or {}
    hole_meta_map: dict[str, Any] = meta.get("hole_meta") or {}
    text_meta_map: dict[str, Any] = meta.get("text_meta") or {}

    for prim in board.list_primitives():
        if isinstance(prim, PCB_PrimitiveComponent):
            cmeta = comp_meta_map.get(prim.uuid, {})
            cid = alloc.claim(cmeta.get("native_id") or None)
            group_id = cmeta.get("group_id", 0)
            attrs_dict = _build_export_component_attrs_dict(prim, cmeta)

            records.append(
                [
                    "COMPONENT",
                    cid,
                    group_id,
                    prim.layer,
                    _round_mil(mm_to_pcb(prim.x)),
                    _round_mil(mm_to_pcb(prim.y)),
                    prim.rotation,
                    attrs_dict,
                    1 if prim.locked else 0,
                ]
            )

            # Determine ATTR values
            fp_val = str(
                prim.attributes.get("Footprint")
                or cmeta.get("native_footprint")
                or prim.footprint_uuid
            )
            if lib_registry is not None and not cmeta.get("native_footprint") and not prim.attributes.get("Footprint"):
                fp_val = prim.footprint_uuid
            dev_val = str(prim.attributes.get("Device") or cmeta.get("native_device") or "")
            lcsc_val = (
                str(prim.lcsc_part).strip()
                if prim.lcsc_part and str(prim.lcsc_part).strip()
                else None
            )
            attr_layer = (
                int(PCB_LayerId.TOP_SILK)
                if prim.layer == int(PCB_LayerId.TOP_LAYER)
                else int(PCB_LayerId.BOTTOM_SILK)
            )

            emitted_keys: set[str] = set()
            if is_v2_source and isinstance(cmeta.get("raw_attr_records"), list):
                for raw_attr in cmeta["raw_attr_records"]:
                    if not isinstance(raw_attr, list) or len(raw_attr) < 9:
                        continue
                    key = str(raw_attr[7])
                    if key in ("Supplier Part", "LCSC Part") and lcsc_val is None:
                        continue
                    attr_copy = copy.deepcopy(raw_attr)
                    attr_copy[1] = alloc.claim(str(attr_copy[1]))
                    attr_copy[3] = cid
                    emitted_keys.add(key)
                    if key == "Designator":
                        attr_copy[8] = prim.designator
                    elif key == "Footprint":
                        attr_copy[8] = fp_val
                    elif key == "Value":
                        attr_copy[8] = prim.value
                    elif key == "Device" and dev_val:
                        attr_copy[8] = dev_val
                    elif key in ("Supplier Part", "LCSC Part"):
                        attr_copy[8] = lcsc_val
                    elif key in prim.attributes:
                        attr_val = prim.attributes[key]
                        attr_copy[8] = "" if attr_val is None else str(attr_val)
                    records.append(attr_copy)

            def _append_v2_attr(k: str, v: str, val_vis: int) -> None:
                aid = alloc.claim(f"{cid}_{k}")
                records.append(
                    [
                        "ATTR",
                        aid,
                        group_id,
                        cid,
                        attr_layer,
                        _round_mil(mm_to_pcb(prim.x)),
                        _round_mil(mm_to_pcb(prim.y)),
                        k,
                        v,
                        0,
                        val_vis,
                        "default",
                        45,
                        6,
                        0,
                        0,
                        3,
                        0,
                        0,
                        0,
                        0,
                        0,
                    ]
                )

            if "Designator" not in emitted_keys:
                _append_v2_attr("Designator", prim.designator, 1)
            if "Footprint" not in emitted_keys and fp_val:
                _append_v2_attr("Footprint", fp_val, 0)
            if "Value" not in emitted_keys and prim.value:
                _append_v2_attr("Value", prim.value, 0)
            if "Device" not in emitted_keys and dev_val:
                _append_v2_attr("Device", dev_val, 0)
            if (
                "Supplier Part" not in emitted_keys
                and "LCSC Part" not in emitted_keys
                and lcsc_val is not None
            ):
                _append_v2_attr("Supplier Part", lcsc_val, 0)

            pad_net_fp_ids: dict[str, str] = cmeta.get("pad_net_fp_ids") or {}
            for pad in prim.pads:
                fp_pid = pad_net_fp_ids.get(pad.pad_number, "")
                if pad.net_name or fp_pid:
                    records.append(["PAD_NET", cid, pad.pad_number, pad.net_name or "", fp_pid])
            continue

        if isinstance(prim, PCB_PrimitivePad):
            if prim.component_uuid is not None:
                continue
            pmeta = pad_meta_map.get(prim.uuid, {})
            pid = alloc.claim(pmeta.get("native_id") or None)
            records.append(_encode_v2_pad(prim, pid, pmeta))
            continue

        if isinstance(prim, PCB_PrimitiveLine):
            lmeta = line_meta_map.get(prim.uuid, {})
            lid = alloc.claim(lmeta.get("native_id") or None)
            out_layer = _DOCUMENT_LAYER_ID if prim.layer == _KEEPOUT_JLC_LAYER_ID else prim.layer
            records.append(
                [
                    "LINE",
                    lid,
                    0,
                    prim.net_name or "",
                    out_layer,
                    _round_mil(mm_to_pcb(prim.start.x)),
                    _round_mil(mm_to_pcb(prim.start.y)),
                    _round_mil(mm_to_pcb(prim.end.x)),
                    _round_mil(mm_to_pcb(prim.end.y)),
                    _round_mil(mm_to_pcb(prim.width)),
                    1 if lmeta.get("locked") else 0,
                ]
            )
            continue

        if isinstance(prim, PCB_PrimitiveArc):
            ameta = arc_meta_map.get(prim.uuid, {})
            aid = alloc.claim(ameta.get("native_id") or None)
            out_layer = _DOCUMENT_LAYER_ID if prim.layer == _KEEPOUT_JLC_LAYER_ID else prim.layer
            sweep = prim.end_angle - prim.start_angle
            if abs(sweep) >= 359.999:
                records.append(
                    [
                        "POLY",
                        aid,
                        0,
                        prim.net_name or "",
                        out_layer,
                        _round_mil(mm_to_pcb(prim.width)),
                        [
                            "CIRCLE",
                            _round_mil(mm_to_pcb(prim.center.x)),
                            _round_mil(mm_to_pcb(prim.center.y)),
                            _round_mil(mm_to_pcb(prim.radius)),
                        ],
                        1 if ameta.get("locked") else 0,
                    ]
                )
            elif abs(sweep) <= 1e-6:
                _warn(
                    warnings,
                    code="ZERO_SWEEP_ARC_SKIPPED",
                    message=f"Skipped zero-sweep arc {prim.uuid} during V2 export",
                    source=board.name,
                    record_tag="ARC",
                    record_id=prim.uuid,
                )
            else:
                s_rad = math.radians(prim.start_angle)
                e_rad = math.radians(prim.end_angle)
                sx = prim.center.x + prim.radius * math.cos(s_rad)
                sy = prim.center.y + prim.radius * math.sin(s_rad)
                ex = prim.center.x + prim.radius * math.cos(e_rad)
                ey = prim.center.y + prim.radius * math.sin(e_rad)
                tag_name = "CARC" if ameta.get("arc_type") == "CENT" else "ARC"
                records.append(
                    [
                        tag_name,
                        aid,
                        0,
                        prim.net_name or "",
                        out_layer,
                        _round_mil(mm_to_pcb(sx)),
                        _round_mil(mm_to_pcb(sy)),
                        _round_mil(mm_to_pcb(ex)),
                        _round_mil(mm_to_pcb(ey)),
                        round(sweep, 6),
                        _round_mil(mm_to_pcb(prim.width)),
                        1 if ameta.get("locked") else 0,
                    ]
                )
            continue

        if isinstance(prim, PCB_PrimitiveVia):
            vmeta = via_meta_map.get(prim.uuid, {})
            vid = alloc.claim(vmeta.get("native_id") or None)
            via_type_int = _V3_VIA_TYPE_TO_V2.get(str(vmeta.get("via_type", "NORMAL")), 0)
            records.append(
                [
                    "VIA",
                    vid,
                    0,
                    prim.net_name or "",
                    str(vmeta.get("rule_name") or ""),
                    _round_mil(mm_to_pcb(prim.x)),
                    _round_mil(mm_to_pcb(prim.y)),
                    _round_mil(mm_to_pcb(prim.drill_diameter)),
                    _round_mil(mm_to_pcb(prim.diameter)),
                    via_type_int,
                    vmeta.get("top_solder_exp", -1000),
                    vmeta.get("bot_solder_exp", -1000),
                    1 if vmeta.get("locked") else 0,
                    list(vmeta.get("unused_inner_layers") or []),
                ]
            )
            continue

        if isinstance(prim, PCB_PrimitivePour):
            pmeta = pour_meta_map.get(prim.uuid, {})
            pid = alloc.claim(pmeta.get("native_id") or None)
            outer_path = encode_v2_polyline_path(prim.points, from_mm_fn=mm_to_pcb, closed=True)
            complex_paths: list[Any] = [outer_path]
            saved_paths = pmeta.get("complex_paths")
            if isinstance(saved_paths, list) and len(saved_paths) > 1:
                complex_paths.extend(copy.deepcopy(saved_paths[1:]))

            pour_def = pmeta.get("pour_def")
            if isinstance(pour_def, dict):
                ptype = str(pour_def.get("pourType") or "SOLID")
                if ptype == "SOLID":
                    v2_pour_def: list[Any] = ["SOLID", _safe_float(pour_def.get("fineness"), 6)]
                else:
                    v2_pour_def = [
                        ptype,
                        _safe_float(pour_def.get("angle"), 0),
                        _safe_float(pour_def.get("strokeWidth"), 10),
                        _safe_float(pour_def.get("strokeSpacing"), 20),
                    ]
            elif isinstance(pour_def, list) and pour_def:
                v2_pour_def = copy.deepcopy(pour_def)
            else:
                v2_pour_def = ["SOLID", 6]

            records.append(
                [
                    "POUR",
                    pid,
                    0,
                    prim.net_name,
                    prim.layer,
                    _safe_float(pmeta.get("width_mil"), 10.0),
                    str(pmeta.get("name") or f"POUR_{pid}"),
                    prim.priority,
                    complex_paths,
                    v2_pour_def,
                    1 if pmeta.get("keep_island") else 0,
                    1 if pmeta.get("locked") else 0,
                ]
            )
            continue

        if isinstance(prim, PCB_PrimitiveRegion):
            rmeta = region_meta_map.get(prim.uuid, {})
            rid = alloc.claim(rmeta.get("native_id") or None)
            path = encode_v2_polyline_path(prim.points, from_mm_fn=mm_to_pcb, closed=True)

            if prim.region_type == "KEEPOUT":
                native_layer = _resolve_keepout_export_layer(prim, rmeta)
                saved_codes = rmeta.get("prohibit_codes")
                if isinstance(saved_codes, list) and saved_codes:
                    p_codes = [_safe_int(c) for c in saved_codes]
                elif isinstance(rmeta.get("prohibit_types"), list) and rmeta["prohibit_types"]:
                    p_codes = _prohibit_v3_to_codes(rmeta["prohibit_types"]) or list(_V2_DEFAULT_PROHIBIT_CODES)
                else:
                    p_codes = list(_V2_DEFAULT_PROHIBIT_CODES)
                rec: list[Any] = [
                    "REGION",
                    rid,
                    0,
                    native_layer,
                    _safe_float(rmeta.get("width_mil"), 10.0),
                    p_codes,
                    [path],
                    1 if rmeta.get("locked") else 0,
                ]
                rname = str(rmeta.get("name") or "")
                if rname:
                    rec.append(rname)
                records.append(rec)
            elif prim.region_type == "CUTOUT":
                records.append(["POLY", rid, 0, "", _OUTLINE_LAYER_ID, 10, path, 0])
            else:
                # SOLID region -> FILL
                out_layer = _DOCUMENT_LAYER_ID if prim.layer == _KEEPOUT_JLC_LAYER_ID else prim.layer
                fstyle_int = _V3_FILL_STYLE_TO_V2.get(str(rmeta.get("fill_style", "SOLID")), 0)
                complex_paths_fill: list[Any] = [path]
                saved_paths = rmeta.get("complex_paths")
                if isinstance(saved_paths, list) and len(saved_paths) > 1:
                    complex_paths_fill.extend(copy.deepcopy(saved_paths[1:]))
                records.append(
                    [
                        "FILL",
                        rid,
                        0,
                        str(rmeta.get("net_name") or ""),
                        out_layer,
                        _safe_float(rmeta.get("width_mil"), 10.0),
                        fstyle_int,
                        complex_paths_fill,
                        1 if rmeta.get("locked") else 0,
                    ]
                )
            continue

        if isinstance(prim, PCB_PrimitiveHole):
            hmeta = hole_meta_map.get(prim.uuid, {})
            hid = alloc.claim(hmeta.get("native_id") or None)
            circle_path = [
                "CIRCLE",
                _round_mil(mm_to_pcb(prim.x)),
                _round_mil(mm_to_pcb(prim.y)),
                _round_mil(mm_to_pcb(prim.diameter * 0.5)),
            ]
            if hmeta.get("source_kind") == "FILL" and hmeta.get("native_layer") == _MULTI_LAYER_ID:
                records.append(
                    [
                        "FILL",
                        hid,
                        0,
                        "",
                        _MULTI_LAYER_ID,
                        _safe_float(hmeta.get("width_mil"), 1.0),
                        0,
                        [circle_path],
                        1 if hmeta.get("locked") else 0,
                    ]
                )
            else:
                if prim.plated:
                    _warn(
                        warnings,
                        code="PLATED_HOLE_EXPORTED_AS_HOLE_LAYER",
                        message=f"Plated hole {prim.uuid} exported on native Hole Layer 47",
                        source=board.name,
                        record_tag="POLY",
                        record_id=prim.uuid,
                    )
                records.append(
                    [
                        "POLY",
                        hid,
                        0,
                        "",
                        NATIVE_HOLE_LAYER_ID,
                        _safe_float(hmeta.get("width_mil"), 10.0),
                        circle_path,
                        1 if hmeta.get("locked") else 0,
                    ]
                )
            continue

        if isinstance(prim, PCB_PrimitiveText):
            tmeta = text_meta_map.get(prim.uuid, {})
            tid = alloc.claim(tmeta.get("native_id") or None)
            out_layer = _DOCUMENT_LAYER_ID if prim.layer == _KEEPOUT_JLC_LAYER_ID else prim.layer
            records.append(
                [
                    "STRING",
                    tid,
                    0,
                    out_layer,
                    _round_mil(mm_to_pcb(prim.x)),
                    _round_mil(mm_to_pcb(prim.y)),
                    prim.text,
                    str(tmeta.get("font_family") or "default"),
                    _round_mil(mm_to_pcb(prim.height)),
                    _round_mil(mm_to_pcb(prim.stroke_width)),
                    1 if tmeta.get("bold") else 0,
                    1 if tmeta.get("italic") else 0,
                    _safe_int(tmeta.get("origin_v2"), 3),
                    prim.rotation,
                    1 if tmeta.get("reverse") else 0,
                    _safe_float(tmeta.get("expansion"), 0.0),
                    1 if prim.mirrored else 0,
                    1 if tmeta.get("locked") else 0,
                ]
            )
            continue

    # 7. Restore stashed unmapped V2 records verbatim
    if is_v2_source:
        for raw in meta.get("unmapped_v2_records", []):
            if isinstance(raw, list) and raw:
                records.append(copy.deepcopy(raw))

    return records


# ---------------------------------------------------------------------------
# V3 PCB Import & Export helpers
# ---------------------------------------------------------------------------


def _iter_v3_records(v3_doc: dict[str, Any]) -> list[tuple[str, str, dict[str, Any], dict[str, Any]]]:
    """Extract normalized (rec_type, rec_id, inner_dict, raw_entry) tuples from a parsed V3 doc."""
    items: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    ordered = v3_doc.get("ordered_records")
    if isinstance(ordered, list) and ordered:
        for entry in ordered:
            if not isinstance(entry, dict):
                continue
            if "outer" in entry and isinstance(entry["outer"], dict):
                outer = entry["outer"]
                rec_type = str(outer.get("type") or "")
                rec_id = str(outer.get("id") or "")
                inner = entry.get("inner") if isinstance(entry.get("inner"), dict) else {}
                items.append((rec_type, rec_id, inner, entry))
            else:
                rec_type = str(entry.get("type") or "")
                rec_id = str(entry.get("id") or "")
                inner = (
                    entry.get("data")
                    if isinstance(entry.get("data"), dict)
                    else entry.get("inner")
                    if isinstance(entry.get("inner"), dict)
                    else entry.get("payload")
                    if isinstance(entry.get("payload"), dict)
                    else {}
                )
                items.append((rec_type, rec_id, inner, entry))
        return items

    recs_map = v3_doc.get("records")
    if isinstance(recs_map, dict):
        for key, val in recs_map.items():
            if isinstance(key, tuple) and len(key) == 2:
                rec_type, rec_id = str(key[0]), str(key[1])
            else:
                rec_type = str(val.get("type") or "") if isinstance(val, dict) else ""
                rec_id = str(key)
            if isinstance(val, dict):
                if "data" in val and isinstance(val["data"], dict) and "type" in val:
                    inner = val["data"]
                elif "inner" in val and isinstance(val["inner"], dict):
                    inner = val["inner"]
                else:
                    inner = val
                raw_entry = {"type": rec_type, "id": rec_id, "data": inner}
                items.append((rec_type, rec_id, inner, raw_entry))
    return items


def _parse_v3_keyed_id(rec_id: str) -> list[Any] | None:
    stripped = rec_id.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                return parsed
        except ValueError:
            return None
    return None


def _scan_v3_used_layers(
    entries: Sequence[tuple[str, str, dict[str, Any], dict[str, Any]]],
) -> set[int]:
    used: set[int] = set()
    for rec_type, rec_id, inner, _ in entries:
        if rec_type == "LAYER":
            lid = _safe_int(inner.get("layerId"), -1)
            if lid <= 0:
                parsed = _parse_v3_keyed_id(rec_id)
                if parsed and len(parsed) >= 2:
                    lid = _safe_int(parsed[1], -1)
            if lid > 0 and _safe_bool(inner.get("use"), False):
                used.add(lid)
        elif rec_type in ("LINE", "ARC", "POLY", "POUR", "FILL", "REGION", "PAD", "STRING"):
            lid = _safe_int(inner.get("layerId"), -1)
            if lid > 0:
                used.add(lid)
    return used


def import_v3_pcb(
    v3_doc: dict[str, Any],
    *,
    doc_uuid: str,
    name: str,
    lib_registry: LIB_LibrariesList,
    warnings: list[NativeConversionWarning],
) -> tuple[PCB_Document, dict[str, Any]]:
    """Import EasyEDA Pro V3 (.epru/.epcb2) parsed document dict into PCB_Document and metadata."""
    source = f"pcb:{name}"
    meta = _new_meta("v3")
    if isinstance(v3_doc.get("doc_head"), dict):
        meta["v3_doc_head"] = copy.deepcopy(v3_doc["doc_head"])

    entries = _iter_v3_records(v3_doc)
    used_layers = _scan_v3_used_layers(entries)
    copper_layers = _determine_copper_layers(used_layers, warnings=warnings, source=source)

    board = PCB_Document(doc_uuid=sanitize_uuid(doc_uuid, prefix="pcb"), name=name, copper_layers=copper_layers)

    # First pass: index COMPONENTs, ATTRs, PAD_NETs
    comp_ids: set[str] = {rec_id for rec_type, rec_id, _, _ in entries if rec_type == "COMPONENT"}
    comp_attrs_by_parent: dict[str, dict[str, str]] = {}
    comp_raw_attrs_by_parent: dict[str, list[dict[str, Any]]] = {}
    pad_nets_by_comp: dict[str, list[tuple[str, str, str]]] = {}

    for rec_type, rec_id, inner, raw_entry in entries:
        if rec_type == "ATTR":
            parent_id = str(inner.get("parentId") or "")
            if parent_id in comp_ids:
                key = str(inner.get("key") or "")
                val = "" if inner.get("value") is None else str(inner.get("value"))
                comp_attrs_by_parent.setdefault(parent_id, {})[key] = val
                comp_raw_attrs_by_parent.setdefault(parent_id, []).append(copy.deepcopy(raw_entry))
            else:
                meta["unmapped_v3_records"].append(copy.deepcopy(raw_entry))
        elif rec_type == "PAD_NET":
            keyed = _parse_v3_keyed_id(rec_id)
            if keyed and len(keyed) >= 3 and str(keyed[0]) == "PAD_NET":
                cid = str(keyed[1])
                pnum = str(keyed[2])
                fp_pad_id = str(keyed[3]) if len(keyed) >= 4 and keyed[3] is not None else ""
            else:
                cid = str(inner.get("componentId") or inner.get("parentId") or "")
                pnum = str(inner.get("padNum") or inner.get("padNumber") or "")
                fp_pad_id = str(inner.get("padId") or "")
            net_val = str(inner.get("padNet") if inner.get("padNet") is not None else inner.get("netName") or "")
            if cid in comp_ids:
                pad_nets_by_comp.setdefault(cid, []).append((pnum, net_val, fp_pad_id))
            else:
                meta["unmapped_v3_records"].append(copy.deepcopy(raw_entry))

    outline_closed: list[tuple[list[Point2D], list[Any]]] = []
    outline_open: list[tuple[list[Point2D], Any]] = []
    used_designators: set[str] = set()

    # Second pass: map all records
    for rec_type, rec_id, inner, raw_entry in entries:
        if rec_type in ("ATTR", "PAD_NET"):
            continue
        if rec_type == "META":
            meta["v3_meta"] = copy.deepcopy(inner)
            continue
        if rec_type == "CANVAS":
            meta["canvas"] = copy.deepcopy(inner)
            continue
        if rec_type == "LAYER":
            meta["layers"].append(copy.deepcopy(raw_entry))
            continue
        if rec_type in _V3_PASSTHROUGH_TYPES:
            meta["unmapped_v3_records"].append(copy.deepcopy(raw_entry))
            continue

        if rec_type == "NET":
            keyed = _parse_v3_keyed_id(rec_id)
            if keyed and len(keyed) >= 2 and str(keyed[0]) == "NET":
                net_raw = str(keyed[1])
            else:
                net_raw = str(inner.get("netName") or rec_id)
            net_name = _clean_net(net_raw)
            if net_name is None:
                meta["unmapped_v3_records"].append(copy.deepcopy(raw_entry))
            else:
                _ensure_net(board, net_name)
                meta["nets"][net_name] = copy.deepcopy(inner)
            continue

        if rec_type == "BOARD":
            cpaths = inner.get("path")
            if isinstance(cpaths, list):
                for sp in cpaths:
                    pts, _ = _safe_decode_single_path(sp, to_mm_fn=pcb_to_mm, arc_segments=32)
                    if len(pts) >= 3:
                        outline_closed.append((pts, [copy.deepcopy(raw_entry)]))
            continue

        if rec_type == "COMPONENT":
            raw_attrs_dict = dict(inner.get("attrs")) if isinstance(inner.get("attrs"), dict) else {}
            v3_extra = {
                k: inner[k]
                for k in (
                    "partitionId",
                    "zIndex",
                    "footprintPrimitives",
                    "specialColor",
                    "pinSwap",
                    "pinSwapInfo",
                    "layerIdReplacements",
                )
                if k in inner
            }
            _place_native_component(
                board,
                lib_registry,
                comp_id=rec_id,
                group_id=inner.get("groupId", 0),
                layer_id=_safe_int(inner.get("layerId"), 1),
                x_mil=_safe_float(inner.get("x"), 0.0),
                y_mil=_safe_float(inner.get("y"), 0.0),
                angle=_safe_float(inner.get("angle"), 0.0),
                raw_attrs_dict=raw_attrs_dict,
                locked=_safe_bool(inner.get("locked"), False),
                attr_map=comp_attrs_by_parent.get(rec_id, {}),
                raw_attr_records=comp_raw_attrs_by_parent.get(rec_id, []),
                pad_nets=pad_nets_by_comp.get(rec_id, []),
                used_designators=used_designators,
                meta=meta,
                warnings=warnings,
                source=source,
                v3_extra=v3_extra,
            )
            continue

        if rec_type == "PAD":
            hole_obj = inner.get("hole")
            drill_mm = 0.0
            if isinstance(hole_obj, dict) and hole_obj:
                hkind = str(hole_obj.get("holeType") or "ROUND").strip().upper()
                hw = _safe_float(hole_obj.get("width"), 0.0)
                hh = _safe_float(hole_obj.get("height"), 0.0)
                if hw > 0.0 or hh > 0.0:
                    if hkind == "ROUND":
                        drill_mm = pcb_to_mm(hh if hh > 0.0 else hw)
                    else:
                        dim = min(hw, hh) if (hw > 0.0 and hh > 0.0) else max(hw, hh)
                        drill_mm = pcb_to_mm(dim)
                        _warn(
                            warnings,
                            code="SLOTTED_OR_NONROUND_PAD_HOLE",
                            message=f"Standalone V3 pad {rec_id!r} has non-round hole {hole_obj!r}; approximated as round drill",
                            source=source,
                            record_tag="PAD",
                            record_id=rec_id,
                        )

            default_pad = inner.get("defaultPad") or inner.get("padDef")
            shape, w_mm, h_mm = _decode_v3_pad_shape(
                default_pad, drill_mm, warnings=warnings, source=source, pad_id=rec_id
            )
            raw_pnum = str(
                inner.get("num") if inner.get("num") is not None else inner.get("padNumber") or ""
            )
            pad_obj = _build_and_register_pad(
                board,
                pad_id=rec_id,
                raw_pad_number=raw_pnum,
                layer_id=_safe_int(inner.get("layerId"), 1),
                x_mm=pcb_to_mm(_safe_float(inner.get("centerX", inner.get("x")), 0.0)),
                y_mm=pcb_to_mm(_safe_float(inner.get("centerY", inner.get("y")), 0.0)),
                rotation=_safe_float(inner.get("padAngle", inner.get("angle")), 0.0),
                shape=shape,
                width_mm=w_mm,
                height_mm=h_mm,
                drill_mm=drill_mm,
                plated=_safe_bool(inner.get("plated"), True),
                net_name=_clean_net(inner.get("netName")),
                warnings=warnings,
                source=source,
            )
            if pad_obj is None:
                meta["unmapped_v3_records"].append(copy.deepcopy(raw_entry))
            else:
                meta["pad_meta"][pad_obj.uuid] = {
                    "native_id": rec_id,
                    "raw_pad_number": raw_pnum,
                    "raw_v3_record": copy.deepcopy(raw_entry),
                }
            continue

        if rec_type == "LINE":
            _import_line_record(
                board,
                rec_id=rec_id,
                layer_id=_safe_int(inner.get("layerId"), 1),
                net_name=_clean_net(inner.get("netName")),
                x1_mil=_safe_float(inner.get("startX"), 0.0),
                y1_mil=_safe_float(inner.get("startY"), 0.0),
                x2_mil=_safe_float(inner.get("endX"), 0.0),
                y2_mil=_safe_float(inner.get("endY"), 0.0),
                width_mil=_safe_float(inner.get("width"), 10.0),
                locked=_safe_bool(inner.get("locked"), False),
                raw_record=copy.deepcopy(raw_entry),
                outline_open=outline_open,
                meta=meta,
                stash_list=meta["unmapped_v3_records"],
                warnings=warnings,
                source=source,
            )
            continue

        if rec_type == "ARC":
            _import_arc_record(
                board,
                rec_id=rec_id,
                rec_tag="ARC",
                layer_id=_safe_int(inner.get("layerId"), 1),
                net_name=_clean_net(inner.get("netName")),
                sx_mil=_safe_float(inner.get("startX"), 0.0),
                sy_mil=_safe_float(inner.get("startY"), 0.0),
                ex_mil=_safe_float(inner.get("endX"), 0.0),
                ey_mil=_safe_float(inner.get("endY"), 0.0),
                sweep_deg=_safe_float(inner.get("angle"), 0.0),
                width_mil=_safe_float(inner.get("width"), 10.0),
                arc_type=str(inner.get("arcType") or "DOT").upper(),
                locked=_safe_bool(inner.get("locked"), False),
                raw_record=copy.deepcopy(raw_entry),
                outline_open=outline_open,
                meta=meta,
                stash_list=meta["unmapped_v3_records"],
                warnings=warnings,
                source=source,
            )
            continue

        if rec_type == "VIA":
            raw_vtype = inner.get("viaType", "NORMAL")
            if isinstance(raw_vtype, int):
                vtype_str = _V2_VIA_TYPE_TO_V3.get(raw_vtype, "NORMAL")
            else:
                vtype_str = str(raw_vtype or "NORMAL").upper()
            unused = (
                [_safe_int(x) for x in inner.get("unusedInnerLayers", [])]
                if isinstance(inner.get("unusedInnerLayers"), list)
                else []
            )
            _import_via_record(
                board,
                rec_id=rec_id,
                net_name=_clean_net(inner.get("netName")),
                rule_name=str(inner.get("ruleName") or ""),
                cx_mil=_safe_float(inner.get("centerX", inner.get("x")), 0.0),
                cy_mil=_safe_float(inner.get("centerY", inner.get("y")), 0.0),
                hole_mil=_safe_float(inner.get("holeDiameter"), 0.0),
                dia_mil=_safe_float(inner.get("viaDiameter"), 0.0),
                via_type_str=vtype_str,
                top_solder_exp=inner.get("topSolderExpansion"),
                bot_solder_exp=inner.get("bottomSolderExpansion"),
                locked=_safe_bool(inner.get("locked"), False),
                unused_inner_layers=unused,
                raw_record=copy.deepcopy(raw_entry),
                meta=meta,
                stash_list=meta["unmapped_v3_records"],
                warnings=warnings,
                source=source,
            )
            continue

        if rec_type == "POLY":
            layer_id = _safe_int(inner.get("layerId"), 1)
            poly_type = str(inner.get("polyType") or "NORMAL").upper()
            single_path = inner.get("path")
            if layer_id == _OUTLINE_LAYER_ID or poly_type == "BOARD_OUTLINE":
                pts, is_closed = _safe_decode_single_path(single_path, to_mm_fn=pcb_to_mm, arc_segments=32)
                if len(pts) >= 3 and (
                    is_closed
                    or distance_point_to_point(pts[0], pts[-1]) <= _CHAIN_LOOSE_TOL_MM
                ):
                    outline_closed.append((pts, [copy.deepcopy(raw_entry)]))
                elif len(pts) >= 2:
                    outline_open.append((pts, copy.deepcopy(raw_entry)))
                else:
                    meta["unmapped_v3_records"].append(copy.deepcopy(raw_entry))
            else:
                _import_non_outline_poly(
                    board,
                    rec_id=rec_id,
                    layer_id=layer_id,
                    net_name=_clean_net(inner.get("netName")),
                    width_mil=_safe_float(inner.get("width"), 10.0),
                    single_path=single_path,
                    locked=_safe_bool(inner.get("locked"), False),
                    raw_record=copy.deepcopy(raw_entry),
                    meta=meta,
                    stash_list=meta["unmapped_v3_records"],
                    warnings=warnings,
                    source=source,
                )
            continue

        if rec_type == "POUR":
            cpaths = inner.get("path") if isinstance(inner.get("path"), list) else []
            _import_pour_record(
                board,
                rec_id=rec_id,
                layer_id=_safe_int(inner.get("layerId"), 1),
                net_name=_clean_net(inner.get("netName")),
                width_mil=_safe_float(inner.get("width"), 10.0),
                pour_name=str(inner.get("name") or ""),
                order=_safe_int(inner.get("order"), 0),
                complex_paths=cpaths,
                pour_def=inner.get("pourType") or {"pourType": "SOLID", "fineness": 6},
                keep_island=_safe_bool(inner.get("keepIsland"), False),
                locked=_safe_bool(inner.get("locked"), False),
                raw_record=copy.deepcopy(raw_entry),
                meta=meta,
                stash_list=meta["unmapped_v3_records"],
                warnings=warnings,
                source=source,
            )
            continue

        if rec_type == "FILL":
            cpaths = inner.get("path") if isinstance(inner.get("path"), list) else []
            fstyle_raw = inner.get("fillStyle", "SOLID")
            fstyle_str = (
                _V2_FILL_STYLE_TO_V3.get(fstyle_raw, "SOLID")
                if isinstance(fstyle_raw, int)
                else str(fstyle_raw or "SOLID").upper()
            )
            _import_fill_record(
                board,
                rec_id=rec_id,
                layer_id=_safe_int(inner.get("layerId"), 1),
                net_name=_clean_net(inner.get("netName")),
                width_mil=_safe_float(inner.get("width"), 10.0),
                fill_style_str=fstyle_str,
                complex_paths=cpaths,
                locked=_safe_bool(inner.get("locked"), False),
                raw_record=copy.deepcopy(raw_entry),
                outline_closed=outline_closed,
                meta=meta,
                stash_list=meta["unmapped_v3_records"],
                warnings=warnings,
                source=source,
            )
            continue

        if rec_type == "REGION":
            raw_ptypes = inner.get("prohibitType") if isinstance(inner.get("prohibitType"), list) else []
            region_type_str = str(inner.get("regionType") or "").upper()
            p_types = _prohibit_codes_to_v3(raw_ptypes)
            is_keepout = (region_type_str == "PROHIBIT") or (
                region_type_str != "CONSTRAINT" and bool(p_types)
            )
            p_codes = _prohibit_v3_to_codes(p_types)
            cpaths = inner.get("path") if isinstance(inner.get("path"), list) else []
            _import_region_record(
                board,
                rec_id=rec_id,
                layer_id=_safe_int(inner.get("layerId"), _MULTI_LAYER_ID),
                width_mil=_safe_float(inner.get("width"), 10.0),
                prohibit_codes=p_codes or list(_V2_DEFAULT_PROHIBIT_CODES),
                prohibit_types=p_types or list(_V3_DEFAULT_PROHIBIT_TYPES),
                is_keepout=is_keepout,
                region_name=str(inner.get("name") or ""),
                complex_paths=cpaths,
                locked=_safe_bool(inner.get("locked"), False),
                raw_record=copy.deepcopy(raw_entry),
                meta=meta,
                stash_list=meta["unmapped_v3_records"],
                warnings=warnings,
                source=source,
            )
            continue

        if rec_type == "STRING":
            raw_origin = inner.get("origin", "LEFT_MIDDLE")
            if isinstance(raw_origin, int):
                origin_v2 = raw_origin
            else:
                origin_v2 = _V3_ALIGN_TO_V2.get(str(raw_origin).upper(), 3)
            _import_text_record(
                board,
                rec_id=rec_id,
                layer_id=_safe_int(inner.get("layerId"), int(PCB_LayerId.TOP_SILK)),
                x_mil=_safe_float(inner.get("x"), 0.0),
                y_mil=_safe_float(inner.get("y"), 0.0),
                text="" if inner.get("text") is None else str(inner.get("text")),
                font_family=str(inner.get("fontFamily") or "default"),
                font_size_mil=_safe_float(inner.get("fontSize"), 45.0),
                stroke_width_mil=_safe_float(inner.get("strokeWidth"), 6.0),
                bold=_safe_bool(inner.get("bold"), False),
                italic=_safe_bool(inner.get("italic"), False),
                origin_v2=origin_v2,
                angle=_safe_float(inner.get("angle"), 0.0),
                reverse=_safe_bool(inner.get("reverse"), False),
                expansion=_safe_float(inner.get("expansion"), 0.0),
                mirror=_safe_bool(inner.get("mirror"), False),
                locked=_safe_bool(inner.get("locked"), False),
                raw_record=copy.deepcopy(raw_entry),
                meta=meta,
                stash_list=meta["unmapped_v3_records"],
                warnings=warnings,
                source=source,
            )
            continue

        meta["unmapped_v3_records"].append(copy.deepcopy(raw_entry))

    _apply_outline_and_cutouts(
        board,
        outline_closed,
        outline_open,
        stash_list=meta["unmapped_v3_records"],
        warnings=warnings,
        source=source,
    )
    return board, meta


# ---------------------------------------------------------------------------
# V3 PCB Export
# ---------------------------------------------------------------------------


def _build_default_v3_layers(copper_layers: int) -> list[tuple[str, dict[str, Any]]]:
    active_inner = set(range(15, 15 + max(0, copper_layers - 2)))
    result: list[tuple[str, dict[str, Any]]] = []
    for lid, ltype, lname, act_col, inact_col in _DEFAULT_LAYER_SPECS:
        is_used = (lid in active_inner) if (15 <= lid <= 18) else True
        rec_id = json.dumps(["LAYER", lid], separators=(",", ":"))
        result.append(
            (
                rec_id,
                {
                    "layerId": lid,
                    "layerType": ltype,
                    "layerName": lname,
                    "use": is_used,
                    "show": is_used,
                    "locked": False,
                    "activeColor": act_col,
                    "activateTransparency": 1,
                    "inactiveColor": inact_col,
                    "inactiveTransparency": 0.5,
                },
            )
        )
    return result


def _encode_v3_pad(
    pad: PCB_PrimitivePad,
    pad_id: str,
    pad_meta: dict[str, Any],
) -> dict[str, Any]:
    if pad.pad_type == PadType.SMD or pad.drill_diameter <= 0.0:
        hole_obj: dict[str, Any] = {}
    else:
        d_mil = _round_mil(mm_to_pcb(pad.drill_diameter))
        hole_obj = {"holeType": "ROUND", "width": d_mil, "height": d_mil}

    w_mil = _round_mil(mm_to_pcb(pad.width))
    h_mil = _round_mil(mm_to_pcb(pad.height))
    if pad.shape == PadShape.RECT:
        pad_def: dict[str, Any] = {"padType": "RECT", "width": w_mil, "height": h_mil, "radius": 0}
    elif pad.shape == PadShape.ROUND:
        pad_def = {"padType": "ELLIPSE", "width": w_mil, "height": h_mil}
    elif pad.shape == PadShape.OVAL:
        pad_def = {"padType": "OVAL", "width": w_mil, "height": h_mil}
    else:
        raw_v3 = pad_meta.get("raw_v3_record")
        raw_data = raw_v3.get("data") if isinstance(raw_v3, dict) else None
        if isinstance(raw_data, dict) and isinstance(raw_data.get("defaultPad"), dict):
            pad_def = copy.deepcopy(raw_data["defaultPad"])
        else:
            pad_def = {"padType": "RECT", "width": w_mil, "height": h_mil, "radius": 0}

    out_layer = _MULTI_LAYER_ID if pad.pad_type in (PadType.THT, PadType.NPTH) else pad.layer
    raw_pnum = pad_meta.get("raw_pad_number")
    out_pnum = raw_pnum if (raw_pnum == "" and pad.pad_number == pad_id) else pad.pad_number

    return {
        "partitionId": None,
        "groupId": 0,
        "layerId": out_layer,
        "locked": False,
        "zIndex": -1,
        "netName": pad.net_name or "",
        "num": out_pnum,
        "centerX": _round_mil(mm_to_pcb(pad.x)),
        "centerY": _round_mil(mm_to_pcb(pad.y)),
        "padAngle": pad.rotation,
        "hole": hole_obj,
        "defaultPad": pad_def,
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
        "connectMode": None,
        "spokeSpace": None,
        "spokeWidth": None,
        "spokeAngle": None,
        "unusedInnerLayers": [],
        "padLen": 0,
        "propagationDelay": 0,
        "attrsMap": {},
        "refs": [],
    }


def export_v3_pcb(
    board: PCB_Document,
    *,
    pcb_uuid: str,
    board_uuid: str = "",
    lib_registry: LIB_LibrariesList | None = None,
    pcb_native_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Export a PCB_Document to an EasyEDA Pro V3 (.epru/.epcb2) parsed document dictionary."""
    meta = pcb_native_meta or {}
    is_v3_source = meta.get("source_format") == "v3"
    now_ms = int(time.time() * 1000)

    saved_head = meta.get("v3_doc_head") if isinstance(meta.get("v3_doc_head"), dict) else {}
    doc_head: dict[str, Any] = {
        "docType": "PCB",
        "uuid": pcb_uuid,
        "client": str(saved_head.get("client") or "jlceda0000000001"),
        "updateTime": saved_head.get("updateTime", now_ms),
        "version": str(saved_head.get("version") or now_ms),
    }

    records_map: dict[tuple[str, str], dict[str, Any]] = {}
    ordered_records: list[dict[str, Any]] = []
    ext_ids, pref_ids = _collect_meta_id_sets(meta, target_format="v3")
    alloc = _IdAllocator(external_reserved=ext_ids, preferred_pool=pref_ids)
    ticket_counter = 1

    def _emit(rec_type: str, rec_id: str, data: dict[str, Any]) -> None:
        nonlocal ticket_counter
        ticket_counter += 1
        records_map[(rec_type, rec_id)] = data
        ordered_records.append(
            {"type": rec_type, "id": rec_id, "ticket": ticket_counter, "data": data}
        )

    # 1. META
    saved_meta = copy.deepcopy(meta.get("v3_meta")) if isinstance(meta.get("v3_meta"), dict) else {}
    meta_payload = {
        "board": board_uuid or str(saved_meta.get("board") or ""),
        "parent": str(saved_meta.get("parent") or ""),
        "title": board.name,
        "source": str(saved_meta.get("source") or ""),
        "zIndex": saved_meta.get("zIndex", None),
    }
    _emit("META", "META", meta_payload)

    # 2. CANVAS
    if is_v3_source and isinstance(meta.get("canvas"), dict):
        _emit("CANVAS", "CANVAS", copy.deepcopy(meta["canvas"]))
    else:
        _emit(
            "CANVAS",
            "CANVAS",
            {
                "originX": 0,
                "originY": 0,
                "unit": "mm",
                "gridXSize": 20,
                "gridYSize": 20,
                "snapXSize": 5,
                "snapYSize": 5,
                "altSnapXSize": 1,
                "altSnapYSize": 1,
                "gridType": "DOT",
                "multiGridType": "LINE",
                "multiGridRatio": 5,
                "highlightValue": 1,
                "layerBrightness": "NORMAL",
            },
        )

    # 3. LAYER records
    active_inner = set(range(15, 15 + max(0, board.copper_layers - 2)))
    if is_v3_source and isinstance(meta.get("layers"), list) and meta["layers"]:
        seen_lids: set[int] = set()
        for raw_layer in meta["layers"]:
            if not isinstance(raw_layer, dict):
                continue
            l_data = copy.deepcopy(raw_layer.get("data") or raw_layer.get("inner") or {})
            lid = _safe_int(l_data.get("layerId"), -1)
            seen_lids.add(lid)
            if 15 <= lid <= 18:
                is_used = lid in active_inner
                l_data["use"] = is_used
                l_data["show"] = is_used
            rec_id = str(raw_layer.get("id") or json.dumps(["LAYER", lid], separators=(",", ":")))
            _emit("LAYER", rec_id, l_data)
        for def_id, def_data in _build_default_v3_layers(board.copper_layers):
            if def_data["layerId"] not in seen_lids:
                _emit("LAYER", def_id, def_data)
    else:
        for def_id, def_data in _build_default_v3_layers(board.copper_layers):
            _emit("LAYER", def_id, def_data)

    # 4. NET records
    net_meta_map: dict[str, Any] = meta.get("nets") or {}
    for net in board.list_nets():
        net_id = json.dumps(["NET", net.name], separators=(",", ":"))
        saved_net = net_meta_map.get(net.name)
        if is_v3_source and isinstance(saved_net, dict):
            _emit("NET", net_id, copy.deepcopy(saved_net))
        else:
            _emit(
                "NET",
                net_id,
                {
                    "netType": None,
                    "specialColor": None,
                    "retLine": True,
                    "differentialName": None,
                    "isPositiveNet": False,
                    "equalLengthGroupName": None,
                },
            )

    # 5. BOARD outline + cutouts
    outline = board.get_board_outline()
    cutout_regions: list[PCB_PrimitiveRegion] = [
        p
        for p in board.list_primitives()
        if isinstance(p, PCB_PrimitiveRegion) and p.region_type == "CUTOUT"
    ]
    if len(outline) >= 4:
        outer_path = encode_v2_polyline_path(outline, from_mm_fn=mm_to_pcb, closed=True)
        board_paths: list[Any] = [outer_path]
        for cutout in cutout_regions:
            board_paths.append(
                encode_v2_polyline_path(cutout.points, from_mm_fn=mm_to_pcb, closed=True)
            )
        _emit("BOARD", "BOARD", {"path": board_paths})
        outline_poly_id = alloc.claim(None)
        _emit(
            "POLY",
            outline_poly_id,
            {
                "partitionId": None,
                "groupId": 0,
                "layerId": _OUTLINE_LAYER_ID,
                "locked": False,
                "zIndex": -1,
                "netName": "",
                "width": 10,
                "path": outer_path,
                "polyType": "BOARD_OUTLINE",
                "specialColor": "",
            },
        )

    # 6. All board primitives
    comp_meta_map: dict[str, Any] = meta.get("component_meta") or {}
    pad_meta_map: dict[str, Any] = meta.get("pad_meta") or {}
    line_meta_map: dict[str, Any] = meta.get("line_meta") or {}
    arc_meta_map: dict[str, Any] = meta.get("arc_meta") or {}
    via_meta_map: dict[str, Any] = meta.get("via_meta") or {}
    pour_meta_map: dict[str, Any] = meta.get("pour_meta") or {}
    region_meta_map: dict[str, Any] = meta.get("region_meta") or {}
    hole_meta_map: dict[str, Any] = meta.get("hole_meta") or {}
    text_meta_map: dict[str, Any] = meta.get("text_meta") or {}

    for prim in board.list_primitives():
        if isinstance(prim, PCB_PrimitiveComponent):
            cmeta = comp_meta_map.get(prim.uuid, {})
            cid = alloc.claim(cmeta.get("native_id") or None)
            group_id = cmeta.get("group_id", 0)
            attrs_dict = _build_export_component_attrs_dict(prim, cmeta)
            v3_extra = cmeta.get("v3_extra") or {}

            _emit(
                "COMPONENT",
                cid,
                {
                    "partitionId": v3_extra.get("partitionId", None),
                    "groupId": group_id,
                    "layerId": prim.layer,
                    "locked": prim.locked,
                    "zIndex": v3_extra.get("zIndex", -1),
                    "x": _round_mil(mm_to_pcb(prim.x)),
                    "y": _round_mil(mm_to_pcb(prim.y)),
                    "angle": prim.rotation,
                    "attrs": attrs_dict,
                    "footprintPrimitives": v3_extra.get("footprintPrimitives", True),
                    "specialColor": str(v3_extra.get("specialColor") or ""),
                    "pinSwap": bool(v3_extra.get("pinSwap", False)),
                    "pinSwapInfo": copy.deepcopy(v3_extra.get("pinSwapInfo") or {}),
                    "layerIdReplacements": copy.deepcopy(v3_extra.get("layerIdReplacements") or {}),
                },
            )

            fp_val = str(
                prim.attributes.get("Footprint")
                or cmeta.get("native_footprint")
                or prim.footprint_uuid
            )
            if lib_registry is not None and not cmeta.get("native_footprint") and not prim.attributes.get("Footprint"):
                fp_val = prim.footprint_uuid
            dev_val = str(prim.attributes.get("Device") or cmeta.get("native_device") or "")
            lcsc_val = (
                str(prim.lcsc_part).strip()
                if prim.lcsc_part and str(prim.lcsc_part).strip()
                else None
            )
            attr_layer = (
                int(PCB_LayerId.TOP_SILK)
                if prim.layer == int(PCB_LayerId.TOP_LAYER)
                else int(PCB_LayerId.BOTTOM_SILK)
            )

            emitted_keys: set[str] = set()
            if is_v3_source and isinstance(cmeta.get("raw_attr_records"), list):
                for raw_attr in cmeta["raw_attr_records"]:
                    if not isinstance(raw_attr, dict):
                        continue
                    adata = copy.deepcopy(raw_attr.get("data") or raw_attr.get("inner") or {})
                    key = str(adata.get("key") or "")
                    if key in ("Supplier Part", "LCSC Part") and lcsc_val is None:
                        continue
                    aid = alloc.claim(str(raw_attr.get("id") or ""))
                    adata["parentId"] = cid
                    emitted_keys.add(key)
                    if key == "Designator":
                        adata["value"] = prim.designator
                    elif key == "Footprint":
                        adata["value"] = fp_val
                    elif key == "Value":
                        adata["value"] = prim.value
                    elif key == "Device" and dev_val:
                        adata["value"] = dev_val
                    elif key in ("Supplier Part", "LCSC Part"):
                        adata["value"] = lcsc_val
                    elif key in prim.attributes:
                        attr_val = prim.attributes[key]
                        adata["value"] = "" if attr_val is None else str(attr_val)
                    _emit("ATTR", aid, adata)

            def _emit_v3_attr(k: str, v: str, val_vis: bool) -> None:
                aid = alloc.claim(f"{cid}_{k}")
                _emit(
                    "ATTR",
                    aid,
                    {
                        "locked": False,
                        "zIndex": -1,
                        "layerId": attr_layer,
                        "partitionId": None,
                        "groupId": group_id,
                        "parentId": cid,
                        "x": _round_mil(mm_to_pcb(prim.x)),
                        "y": _round_mil(mm_to_pcb(prim.y)),
                        "key": k,
                        "value": v,
                        "keyVisible": False,
                        "valueVisible": val_vis,
                        "fontFamily": "default",
                        "fontSize": 45,
                        "strokeWidth": 6,
                        "bold": False,
                        "italic": False,
                        "origin": "LEFT_MIDDLE",
                        "angle": 0,
                        "reverse": False,
                        "expansion": 0,
                        "mirror": False,
                        "specialColor": "",
                    },
                )

            if "Designator" not in emitted_keys:
                _emit_v3_attr("Designator", prim.designator, True)
            if "Footprint" not in emitted_keys and fp_val:
                _emit_v3_attr("Footprint", fp_val, False)
            if "Value" not in emitted_keys and prim.value:
                _emit_v3_attr("Value", prim.value, False)
            if "Device" not in emitted_keys and dev_val:
                _emit_v3_attr("Device", dev_val, False)
            if (
                "Supplier Part" not in emitted_keys
                and "LCSC Part" not in emitted_keys
                and lcsc_val is not None
            ):
                _emit_v3_attr("Supplier Part", lcsc_val, False)

            pad_net_fp_ids: dict[str, str] = cmeta.get("pad_net_fp_ids") or {}
            for pad in prim.pads:
                fp_pid = pad_net_fp_ids.get(pad.pad_number, "")
                if pad.net_name or fp_pid:
                    pn_id = json.dumps(["PAD_NET", cid, pad.pad_number, fp_pid], separators=(",", ":"))
                    _emit(
                        "PAD_NET",
                        pn_id,
                        {
                            "partitionId": None,
                            "padNet": pad.net_name or "",
                            "padLen": 0,
                            "propagationDelay": 0,
                        },
                    )
            continue

        if isinstance(prim, PCB_PrimitivePad):
            if prim.component_uuid is not None:
                continue
            pmeta = pad_meta_map.get(prim.uuid, {})
            pid = alloc.claim(pmeta.get("native_id") or None)
            _emit("PAD", pid, _encode_v3_pad(prim, pid, pmeta))
            continue

        if isinstance(prim, PCB_PrimitiveLine):
            lmeta = line_meta_map.get(prim.uuid, {})
            lid = alloc.claim(lmeta.get("native_id") or None)
            out_layer = _DOCUMENT_LAYER_ID if prim.layer == _KEEPOUT_JLC_LAYER_ID else prim.layer
            _emit(
                "LINE",
                lid,
                {
                    "partitionId": None,
                    "groupId": 0,
                    "layerId": out_layer,
                    "locked": bool(lmeta.get("locked", False)),
                    "zIndex": -1,
                    "netName": prim.net_name or "",
                    "startX": _round_mil(mm_to_pcb(prim.start.x)),
                    "startY": _round_mil(mm_to_pcb(prim.start.y)),
                    "endX": _round_mil(mm_to_pcb(prim.end.x)),
                    "endY": _round_mil(mm_to_pcb(prim.end.y)),
                    "width": _round_mil(mm_to_pcb(prim.width)),
                },
            )
            continue

        if isinstance(prim, PCB_PrimitiveArc):
            ameta = arc_meta_map.get(prim.uuid, {})
            aid = alloc.claim(ameta.get("native_id") or None)
            out_layer = _DOCUMENT_LAYER_ID if prim.layer == _KEEPOUT_JLC_LAYER_ID else prim.layer
            sweep = prim.end_angle - prim.start_angle
            if abs(sweep) >= 359.999:
                _emit(
                    "POLY",
                    aid,
                    {
                        "partitionId": None,
                        "groupId": 0,
                        "layerId": out_layer,
                        "locked": bool(ameta.get("locked", False)),
                        "zIndex": -1,
                        "netName": prim.net_name or "",
                        "width": _round_mil(mm_to_pcb(prim.width)),
                        "path": [
                            "CIRCLE",
                            _round_mil(mm_to_pcb(prim.center.x)),
                            _round_mil(mm_to_pcb(prim.center.y)),
                            _round_mil(mm_to_pcb(prim.radius)),
                        ],
                        "polyType": "NORMAL",
                        "specialColor": "",
                    },
                )
            elif abs(sweep) > 1e-6:
                s_rad = math.radians(prim.start_angle)
                e_rad = math.radians(prim.end_angle)
                sx = prim.center.x + prim.radius * math.cos(s_rad)
                sy = prim.center.y + prim.radius * math.sin(s_rad)
                ex = prim.center.x + prim.radius * math.cos(e_rad)
                ey = prim.center.y + prim.radius * math.sin(e_rad)
                _emit(
                    "ARC",
                    aid,
                    {
                        "partitionId": None,
                        "groupId": 0,
                        "layerId": out_layer,
                        "locked": bool(ameta.get("locked", False)),
                        "zIndex": -1,
                        "netName": prim.net_name or "",
                        "startX": _round_mil(mm_to_pcb(sx)),
                        "startY": _round_mil(mm_to_pcb(sy)),
                        "endX": _round_mil(mm_to_pcb(ex)),
                        "endY": _round_mil(mm_to_pcb(ey)),
                        "angle": round(sweep, 6),
                        "width": _round_mil(mm_to_pcb(prim.width)),
                        "arcType": str(ameta.get("arc_type") or "DOT"),
                        "specialColor": "",
                    },
                )
            continue

        if isinstance(prim, PCB_PrimitiveVia):
            vmeta = via_meta_map.get(prim.uuid, {})
            vid = alloc.claim(vmeta.get("native_id") or None)
            _emit(
                "VIA",
                vid,
                {
                    "groupId": 0,
                    "locked": bool(vmeta.get("locked", False)),
                    "partitionId": None,
                    "zIndex": -1,
                    "netName": prim.net_name or "",
                    "ruleName": str(vmeta.get("rule_name") or ""),
                    "centerX": _round_mil(mm_to_pcb(prim.x)),
                    "centerY": _round_mil(mm_to_pcb(prim.y)),
                    "holeDiameter": _round_mil(mm_to_pcb(prim.drill_diameter)),
                    "viaDiameter": _round_mil(mm_to_pcb(prim.diameter)),
                    "viaType": str(vmeta.get("via_type") or "NORMAL"),
                    "topSolderExpansion": vmeta.get("top_solder_exp"),
                    "bottomSolderExpansion": vmeta.get("bot_solder_exp"),
                    "unusedInnerLayers": list(vmeta.get("unused_inner_layers") or []),
                    "propagationDelay": 0,
                },
            )
            continue

        if isinstance(prim, PCB_PrimitivePour):
            pmeta = pour_meta_map.get(prim.uuid, {})
            pid = alloc.claim(pmeta.get("native_id") or None)
            outer_path = encode_v2_polyline_path(prim.points, from_mm_fn=mm_to_pcb, closed=True)
            complex_paths: list[Any] = [outer_path]
            saved_paths = pmeta.get("complex_paths")
            if isinstance(saved_paths, list) and len(saved_paths) > 1:
                complex_paths.extend(copy.deepcopy(saved_paths[1:]))

            pour_def = pmeta.get("pour_def")
            if isinstance(pour_def, dict) and "pourType" in pour_def:
                v3_pour_def = copy.deepcopy(pour_def)
            elif isinstance(pour_def, list) and pour_def:
                ptype = str(pour_def[0])
                if ptype == "SOLID":
                    v3_pour_def = {
                        "pourType": "SOLID",
                        "fineness": _safe_float(pour_def[1] if len(pour_def) >= 2 else 6, 6),
                    }
                else:
                    v3_pour_def = {
                        "pourType": ptype,
                        "angle": _safe_float(pour_def[1] if len(pour_def) >= 2 else 0, 0),
                        "strokeWidth": _safe_float(pour_def[2] if len(pour_def) >= 3 else 10, 10),
                        "strokeSpacing": _safe_float(pour_def[3] if len(pour_def) >= 4 else 20, 20),
                    }
            else:
                v3_pour_def = {"pourType": "SOLID", "fineness": 6}

            _emit(
                "POUR",
                pid,
                {
                    "partitionId": None,
                    "groupId": 0,
                    "layerId": prim.layer,
                    "locked": bool(pmeta.get("locked", False)),
                    "zIndex": -1,
                    "netName": prim.net_name,
                    "width": _safe_float(pmeta.get("width_mil"), 10.0),
                    "name": str(pmeta.get("name") or f"POUR_{pid}"),
                    "order": prim.priority,
                    "path": complex_paths,
                    "pourType": v3_pour_def,
                    "keepIsland": bool(pmeta.get("keep_island", False)),
                },
            )
            continue

        if isinstance(prim, PCB_PrimitiveRegion):
            rmeta = region_meta_map.get(prim.uuid, {})
            rid = alloc.claim(rmeta.get("native_id") or None)
            path = encode_v2_polyline_path(prim.points, from_mm_fn=mm_to_pcb, closed=True)

            if prim.region_type == "KEEPOUT":
                native_layer = _resolve_keepout_export_layer(prim, rmeta)
                saved_types = rmeta.get("prohibit_types")
                if isinstance(saved_types, list) and saved_types:
                    p_types = list(saved_types)
                elif isinstance(rmeta.get("prohibit_codes"), list) and rmeta["prohibit_codes"]:
                    p_types = _prohibit_codes_to_v3(rmeta["prohibit_codes"]) or list(
                        _V3_DEFAULT_PROHIBIT_TYPES
                    )
                else:
                    p_types = list(_V3_DEFAULT_PROHIBIT_TYPES)
                _emit(
                    "REGION",
                    rid,
                    {
                        "groupId": 0,
                        "locked": bool(rmeta.get("locked", False)),
                        "layerId": native_layer,
                        "partitionId": None,
                        "zIndex": -1,
                        "width": _safe_float(rmeta.get("width_mil"), 10.0),
                        "prohibitType": p_types,
                        "path": [path],
                        "name": str(rmeta.get("name") or ""),
                        "regionType": "PROHIBIT",
                    },
                )
            elif prim.region_type == "CUTOUT":
                _emit(
                    "POLY",
                    rid,
                    {
                        "partitionId": None,
                        "groupId": 0,
                        "layerId": _OUTLINE_LAYER_ID,
                        "locked": False,
                        "zIndex": -1,
                        "netName": "",
                        "width": 10,
                        "path": path,
                        "polyType": "BOARD_OUTLINE",
                        "specialColor": "",
                    },
                )
            else:
                out_layer = _DOCUMENT_LAYER_ID if prim.layer == _KEEPOUT_JLC_LAYER_ID else prim.layer
                complex_paths_fill: list[Any] = [path]
                saved_paths = rmeta.get("complex_paths")
                if isinstance(saved_paths, list) and len(saved_paths) > 1:
                    complex_paths_fill.extend(copy.deepcopy(saved_paths[1:]))
                _emit(
                    "FILL",
                    rid,
                    {
                        "partitionId": None,
                        "groupId": 0,
                        "layerId": out_layer,
                        "locked": bool(rmeta.get("locked", False)),
                        "zIndex": -1,
                        "netName": str(rmeta.get("net_name") or ""),
                        "width": _safe_float(rmeta.get("width_mil"), 10.0),
                        "fillStyle": str(rmeta.get("fill_style") or "SOLID"),
                        "path": complex_paths_fill,
                        "isBridgingCopper": False,
                        "networkList": [],
                        "refs": [],
                        "specialColor": "",
                    },
                )
            continue

        if isinstance(prim, PCB_PrimitiveHole):
            hmeta = hole_meta_map.get(prim.uuid, {})
            hid = alloc.claim(hmeta.get("native_id") or None)
            circle_path = [
                "CIRCLE",
                _round_mil(mm_to_pcb(prim.x)),
                _round_mil(mm_to_pcb(prim.y)),
                _round_mil(mm_to_pcb(prim.diameter * 0.5)),
            ]
            if hmeta.get("source_kind") == "FILL" and hmeta.get("native_layer") == _MULTI_LAYER_ID:
                _emit(
                    "FILL",
                    hid,
                    {
                        "partitionId": None,
                        "groupId": 0,
                        "layerId": _MULTI_LAYER_ID,
                        "locked": bool(hmeta.get("locked", False)),
                        "zIndex": -1,
                        "netName": "",
                        "width": _safe_float(hmeta.get("width_mil"), 1.0),
                        "fillStyle": "SOLID",
                        "path": [circle_path],
                        "isBridgingCopper": False,
                        "networkList": [],
                        "refs": [],
                        "specialColor": "",
                    },
                )
            else:
                _emit(
                    "POLY",
                    hid,
                    {
                        "partitionId": None,
                        "groupId": 0,
                        "layerId": NATIVE_HOLE_LAYER_ID,
                        "locked": bool(hmeta.get("locked", False)),
                        "zIndex": -1,
                        "netName": "",
                        "width": _safe_float(hmeta.get("width_mil"), 10.0),
                        "path": circle_path,
                        "polyType": "NORMAL",
                        "specialColor": "",
                    },
                )
            continue

        if isinstance(prim, PCB_PrimitiveText):
            tmeta = text_meta_map.get(prim.uuid, {})
            tid = alloc.claim(tmeta.get("native_id") or None)
            out_layer = _DOCUMENT_LAYER_ID if prim.layer == _KEEPOUT_JLC_LAYER_ID else prim.layer
            origin_str = str(
                tmeta.get("origin_v3")
                or _V2_ALIGN_TO_V3.get(_safe_int(tmeta.get("origin_v2"), 3), "LEFT_MIDDLE")
            )
            _emit(
                "STRING",
                tid,
                {
                    "partitionId": None,
                    "groupId": 0,
                    "layerId": out_layer,
                    "locked": bool(tmeta.get("locked", False)),
                    "zIndex": -1,
                    "x": _round_mil(mm_to_pcb(prim.x)),
                    "y": _round_mil(mm_to_pcb(prim.y)),
                    "text": prim.text,
                    "fontFamily": str(tmeta.get("font_family") or "default"),
                    "fontSize": _round_mil(mm_to_pcb(prim.height)),
                    "strokeWidth": _round_mil(mm_to_pcb(prim.stroke_width)),
                    "bold": bool(tmeta.get("bold", False)),
                    "italic": bool(tmeta.get("italic", False)),
                    "origin": origin_str,
                    "angle": prim.rotation,
                    "reverse": bool(tmeta.get("reverse", False)),
                    "expansion": _safe_float(tmeta.get("expansion"), 0.0),
                    "mirror": prim.mirrored,
                    "specialColor": "",
                },
            )
            continue

    # 7. Restore stashed unmapped V3 records verbatim
    if is_v3_source:
        for raw_entry in meta.get("unmapped_v3_records", []):
            if not isinstance(raw_entry, dict):
                continue
            rtype = str(raw_entry.get("type") or "")
            rid = str(raw_entry.get("id") or "")
            rdata = copy.deepcopy(raw_entry.get("data") or raw_entry.get("inner") or {})
            if rtype:
                _emit(rtype, rid, rdata)

    return {
        "doc_head": doc_head,
        "records": records_map,
        "ordered_records": ordered_records,
    }


__all__ = [
    "import_v2_pcb",
    "export_v2_pcb",
    "import_v3_pcb",
    "export_v3_pcb",
]
