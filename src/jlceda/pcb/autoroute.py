"""Deterministic PCB auto-placement and multi-layer 3D grid A* auto-routing."""

from __future__ import annotations

import heapq
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import networkx as nx
import numpy as np
from pydantic import Field, ValidationInfo, field_validator, model_validator

from jlceda.core.errors import ValidationError
from jlceda.core.geometry import (
    Point2D,
    arc_to_polyline,
    distance_point_to_point,
    distance_point_to_segment,
    is_closed_polygon,
    point_in_polygon,
    polygon_area,
    polygon_is_simple,
)
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import (
    require_non_empty_str,
    require_non_negative,
    require_positive,
)
from jlceda.lib.models import PadType
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.drc import _shape_edge_clearance_to_outline
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.primitives import (
    PCB_PrimitiveArc,
    PCB_PrimitiveComponent,
    PCB_PrimitiveHole,
    PCB_PrimitiveLine,
    PCB_PrimitivePad,
    PCB_PrimitivePour,
    PCB_PrimitiveRegion,
    PCB_PrimitiveVia,
    distance_between_shapes,
    pad_to_shape,
)

_EPS = 1e-6
_GEOM_EPS = 1e-9
_SQRT2 = math.sqrt(2.0)
_MIN_HOLE_TO_HOLE_MM = 0.25
_CONNECTIVITY_TOL_MM = 1e-3

_DIRS_4: tuple[tuple[int, int, float], ...] = (
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
)
_DIRS_8: tuple[tuple[int, int, float], ...] = (
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
    (1, 1, _SQRT2),
    (1, -1, _SQRT2),
    (-1, 1, _SQRT2),
    (-1, -1, _SQRT2),
)


def _validate_int(value: Any, name: str, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"{name} must be an integer, got {type(value).__name__}",
            details={"field": name},
        )
    if minimum is not None and value < minimum:
        raise ValidationError(
            f"{name} must be >= {minimum}, got {value}",
            details={"field": name, "value": value},
        )
    return int(value)


def _validate_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(
            f"{name} must be a bool, got {type(value).__name__}",
            details={"field": name},
        )
    return value


# ---------------------------------------------------------------------------
# Strict Configuration & Report DTOs
# ---------------------------------------------------------------------------


class AutoPlaceConfig(JlcBaseModel):
    """Configuration for deterministic force-directed PCB component placement."""

    grid_mm: float = 0.5
    edge_margin_mm: float = 2.0
    component_gap_mm: float = 1.0
    iterations: int = 40
    respect_locked: bool = True
    seed: int = 42

    @field_validator("grid_mm", mode="before")
    @classmethod
    def _validate_grid(cls, value: Any) -> float:
        return require_positive(value, "grid_mm")

    @field_validator("edge_margin_mm", "component_gap_mm", mode="before")
    @classmethod
    def _validate_margins(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")

    @field_validator("iterations", mode="before")
    @classmethod
    def _validate_iterations(cls, value: Any) -> int:
        return _validate_int(value, "iterations", minimum=1)

    @field_validator("seed", mode="before")
    @classmethod
    def _validate_seed(cls, value: Any) -> int:
        return _validate_int(value, "seed")

    @field_validator("respect_locked", mode="before")
    @classmethod
    def _validate_respect_locked(cls, value: Any) -> bool:
        return _validate_bool(value, "respect_locked")


class AutoPlaceReport(JlcBaseModel):
    """Result summary for auto_place_components."""

    components_moved: int
    components_locked: int
    hpwl_before_mm: float
    hpwl_after_mm: float
    overlapping_pairs: int
    warnings: list[str] = Field(default_factory=list)

    @field_validator("components_moved", "components_locked", "overlapping_pairs", mode="before")
    @classmethod
    def _validate_counts(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int(value, info.field_name or "value", minimum=0)

    @field_validator("hpwl_before_mm", "hpwl_after_mm", mode="before")
    @classmethod
    def _validate_hpwl(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")


class AutoRouteConfig(JlcBaseModel):
    """Configuration for multi-layer 3D grid A* PCB auto-routing."""

    grid_mm: float = 0.25
    trace_width_mm: float = 0.20
    clearance_mm: float = 0.20
    via_diameter_mm: float = 0.50
    via_drill_mm: float = 0.25
    via_cost: float = 8.0
    bend_cost: float = 0.5
    allow_diagonal: bool = True
    max_ripup_passes: int = 3
    max_expansions_per_net: int = 40000
    edge_clearance_mm: float = 0.40

    @field_validator("grid_mm", "trace_width_mm", "via_diameter_mm", "via_drill_mm", mode="before")
    @classmethod
    def _validate_positive_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator("clearance_mm", "via_cost", "bend_cost", "edge_clearance_mm", mode="before")
    @classmethod
    def _validate_non_negative_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")

    @field_validator("allow_diagonal", mode="before")
    @classmethod
    def _validate_allow_diagonal(cls, value: Any) -> bool:
        return _validate_bool(value, "allow_diagonal")

    @field_validator("max_ripup_passes", mode="before")
    @classmethod
    def _validate_ripup(cls, value: Any) -> int:
        return _validate_int(value, "max_ripup_passes", minimum=0)

    @field_validator("max_expansions_per_net", mode="before")
    @classmethod
    def _validate_expansions(cls, value: Any) -> int:
        return _validate_int(value, "max_expansions_per_net", minimum=1)

    @model_validator(mode="after")
    def _validate_via_geometry(self) -> AutoRouteConfig:
        if self.via_drill_mm >= self.via_diameter_mm:
            raise ValidationError(
                f"via_drill_mm ({self.via_drill_mm}) must be < via_diameter_mm ({self.via_diameter_mm})",
                details={
                    "via_drill_mm": self.via_drill_mm,
                    "via_diameter_mm": self.via_diameter_mm,
                },
            )
        return self


class AutoRouteReport(JlcBaseModel):
    """Result summary for auto_route_board."""

    nets_attempted: int
    nets_routed: int
    failed_nets: list[str] = Field(default_factory=list)
    tracks_created: int
    vias_created: int
    remaining_airwires: int
    total_length_mm: float
    warnings: list[str] = Field(default_factory=list)

    @field_validator(
        "nets_attempted",
        "nets_routed",
        "tracks_created",
        "vias_created",
        "remaining_airwires",
        mode="before",
    )
    @classmethod
    def _validate_counts(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int(value, info.field_name or "value", minimum=0)

    @field_validator("total_length_mm", mode="before")
    @classmethod
    def _validate_length(cls, value: Any) -> float:
        return require_non_negative(value, "total_length_mm")


# ---------------------------------------------------------------------------
# Shared Board & Geometry Helpers
# ---------------------------------------------------------------------------


def _require_valid_outline(board: PCB_Document) -> list[Point2D]:
    outline = board.get_board_outline()
    if (
        len(outline) < 4
        or not is_closed_polygon(outline, tol=1e-4)
        or not polygon_is_simple(outline[:-1])
        or polygon_area(outline[:-1]) <= 0.0
    ):
        raise ValidationError(
            "Board outline is missing, unclosed, self-intersecting, or has zero area",
            details={"board": board.name},
        )
    return outline[:-1]


def _pad_copper_layers(board: PCB_Document, pad: PCB_PrimitivePad) -> set[int]:
    if pad.pad_type == PadType.NPTH:
        return set()
    if pad.layer == int(PCB_LayerId.MULTI_LAYER):
        return set(board.layer_stack.active_copper_layer_ids())
    if board.layer_stack.is_copper_layer(pad.layer):
        return {pad.layer}
    return set()


def _shape_bbox(shape: tuple[Any, ...]) -> tuple[float, float, float, float]:
    kind = shape[0]
    if kind == "circle":
        _, c, r = shape
        return (c.x - r, c.y - r, c.x + r, c.y + r)
    if kind == "capsule":
        _, a, b, r = shape
        return (
            min(a.x, b.x) - r,
            min(a.y, b.y) - r,
            max(a.x, b.x) + r,
            max(a.y, b.y) + r,
        )
    if kind == "polyline":
        _, pts, r = shape
        xs = [p.x for p in pts]
        ys = [p.y for p in pts]
        return (min(xs) - r, min(ys) - r, max(xs) + r, max(ys) + r)
    if kind == "polygon":
        _, verts = shape
        xs = [p.x for p in verts]
        ys = [p.y for p in verts]
        return (min(xs), min(ys), max(xs), max(ys))
    raise ValidationError(f"Unsupported shape kind: {kind!r}")


def _is_axis_aligned_rect(verts: list[Point2D]) -> tuple[float, float, float, float] | None:
    if len(verts) != 4:
        return None
    for i in range(4):
        a = verts[i]
        b = verts[(i + 1) % 4]
        if abs(a.x - b.x) > 1e-7 and abs(a.y - b.y) > 1e-7:
            return None
    xs = [v.x for v in verts]
    ys = [v.y for v in verts]
    return (min(xs), min(ys), max(xs), max(ys))


def _component_relative_bbox(comp: PCB_PrimitiveComponent) -> tuple[float, float, float, float]:
    """Return component pad-extent bbox relative to (comp.x, comp.y)."""
    if not comp.pads:
        return (-1.0, -1.0, 1.0, 1.0)
    min_x = float("inf")
    min_y = float("inf")
    max_x = float("-inf")
    max_y = float("-inf")
    for pad in comp.pads:
        w_pos = comp.world_pad_position(pad.pad_number)
        w_rot = comp.world_pad_rotation(pad)
        shape = pad_to_shape(pad, center=w_pos, rotation_deg=w_rot)
        bx0, by0, bx1, by1 = _shape_bbox(shape)
        if bx0 < min_x:
            min_x = bx0
        if by0 < min_y:
            min_y = by0
        if bx1 > max_x:
            max_x = bx1
        if by1 > max_y:
            max_y = by1
    return (min_x - comp.x, min_y - comp.y, max_x - comp.x, max_y - comp.y)


# ---------------------------------------------------------------------------
# Auto-Placement Engine
# ---------------------------------------------------------------------------


@dataclass
class _PlaceItem:
    comp: PCB_PrimitiveComponent
    x: float
    y: float
    orig_x: float
    orig_y: float
    rel_min_x: float
    rel_min_y: float
    rel_max_x: float
    rel_max_y: float
    fixed: bool
    pad_offsets: list[tuple[str, float, float]]  # (net_name, dx, dy)


def _compute_hpwl_from_state(
    items: list[_PlaceItem],
    standalone_pins: dict[str, list[tuple[float, float]]],
) -> float:
    net_coords: dict[str, list[tuple[float, float]]] = {
        net: list(coords) for net, coords in standalone_pins.items()
    }
    for item in items:
        for net_name, dx, dy in item.pad_offsets:
            net_coords.setdefault(net_name, []).append((item.x + dx, item.y + dy))
    total = 0.0
    for coords in net_coords.values():
        if len(coords) < 2:
            continue
        xs = [c[0] for c in coords]
        ys = [c[1] for c in coords]
        total += (max(xs) - min(xs)) + (max(ys) - min(ys))
    return total


def _rect_inside_outline_with_margin(
    min_x: float,
    min_y: float,
    max_x: float,
    max_y: float,
    outline_ring: list[Point2D],
    margin: float,
) -> bool:
    verts = [
        Point2D(x=min_x, y=min_y),
        Point2D(x=max_x, y=min_y),
        Point2D(x=max_x, y=max_y),
        Point2D(x=min_x, y=max_y),
    ]
    inside, edge_d = _shape_edge_clearance_to_outline(("polygon", verts), outline_ring)
    return inside and edge_d >= margin - _EPS


def _find_polygon_interior_anchor(outline_ring: list[Point2D]) -> Point2D:
    cx = sum(p.x for p in outline_ring) / len(outline_ring)
    cy = sum(p.y for p in outline_ring) / len(outline_ring)
    cand = Point2D(x=cx, y=cy)
    if point_in_polygon(cand, outline_ring):
        return cand
    xs = [p.x for p in outline_ring]
    ys = [p.y for p in outline_ring]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    best_pt = cand
    best_dist = -1.0
    n = len(outline_ring)
    edges = [(outline_ring[i], outline_ring[(i + 1) % n]) for i in range(n)]
    for ix in range(1, 16):
        px = min_x + (max_x - min_x) * (ix / 16.0)
        for iy in range(1, 16):
            py = min_y + (max_y - min_y) * (iy / 16.0)
            pt = Point2D(x=px, y=py)
            if point_in_polygon(pt, outline_ring):
                d = min(distance_point_to_segment(pt, e1, e2) for e1, e2 in edges)
                if d > best_dist:
                    best_dist = d
                    best_pt = pt
    return best_pt


def _clamp_item_position(
    item: _PlaceItem,
    x: float,
    y: float,
    outline_ring: list[Point2D],
    outline_rect: tuple[float, float, float, float] | None,
    outline_bbox: tuple[float, float, float, float],
    interior_anchor: Point2D,
    edge_margin: float,
) -> tuple[float, float]:
    ob_min_x, ob_min_y, ob_max_x, ob_max_y = outline_bbox
    lo_x = ob_min_x + edge_margin - item.rel_min_x
    hi_x = ob_max_x - edge_margin - item.rel_max_x
    lo_y = ob_min_y + edge_margin - item.rel_min_y
    hi_y = ob_max_y - edge_margin - item.rel_max_y

    if lo_x <= hi_x:
        cx = min(max(x, lo_x), hi_x)
    else:
        cx = 0.5 * (lo_x + hi_x)
    if lo_y <= hi_y:
        cy = min(max(y, lo_y), hi_y)
    else:
        cy = 0.5 * (lo_y + hi_y)

    if outline_rect is not None:
        return (cx, cy)

    if _rect_inside_outline_with_margin(
        cx + item.rel_min_x,
        cy + item.rel_min_y,
        cx + item.rel_max_x,
        cy + item.rel_max_y,
        outline_ring,
        edge_margin,
    ):
        return (cx, cy)

    # Pull toward interior anchor via binary search
    anchor_x = interior_anchor.x - 0.5 * (item.rel_min_x + item.rel_max_x)
    anchor_y = interior_anchor.y - 0.5 * (item.rel_min_y + item.rel_max_y)
    lo_t = 0.0
    hi_t = 1.0
    best_x, best_y = anchor_x, anchor_y
    for _ in range(14):
        mid = 0.5 * (lo_t + hi_t)
        tx = cx + mid * (anchor_x - cx)
        ty = cy + mid * (anchor_y - cy)
        if _rect_inside_outline_with_margin(
            tx + item.rel_min_x,
            ty + item.rel_min_y,
            tx + item.rel_max_x,
            ty + item.rel_max_y,
            outline_ring,
            edge_margin,
        ):
            best_x, best_y = tx, ty
            hi_t = mid
        else:
            lo_t = mid
    return (best_x, best_y)


def _items_overlap(a: _PlaceItem, b: _PlaceItem, gap_mm: float) -> bool:
    ax0 = a.x + a.rel_min_x
    ax1 = a.x + a.rel_max_x
    ay0 = a.y + a.rel_min_y
    ay1 = a.y + a.rel_max_y
    bx0 = b.x + b.rel_min_x
    bx1 = b.x + b.rel_max_x
    by0 = b.y + b.rel_min_y
    by1 = b.y + b.rel_max_y
    ov_x = min(ax1, bx1) - max(ax0, bx0) + gap_mm
    ov_y = min(ay1, by1) - max(ay0, by0) + gap_mm
    return ov_x > _EPS and ov_y > _EPS


def _count_overlapping_pairs(items: list[_PlaceItem], gap_mm: float) -> int:
    count = 0
    n = len(items)
    for i in range(n):
        for j in range(i + 1, n):
            if _items_overlap(items[i], items[j], gap_mm):
                count += 1
    return count


def _snap_to_grid_inside_bounds(
    item: _PlaceItem,
    x: float,
    y: float,
    grid_mm: float,
    outline_ring: list[Point2D],
    outline_rect: tuple[float, float, float, float] | None,
    outline_bbox: tuple[float, float, float, float],
    edge_margin: float,
) -> tuple[float, float]:
    ob_min_x, ob_min_y, ob_max_x, ob_max_y = outline_bbox
    lo_x = ob_min_x + edge_margin - item.rel_min_x
    hi_x = ob_max_x - edge_margin - item.rel_max_x
    lo_y = ob_min_y + edge_margin - item.rel_min_y
    hi_y = ob_max_y - edge_margin - item.rel_max_y

    gx_min = math.ceil((lo_x - 1e-9) / grid_mm)
    gx_max = math.floor((hi_x + 1e-9) / grid_mm)
    gy_min = math.ceil((lo_y - 1e-9) / grid_mm)
    gy_max = math.floor((hi_y + 1e-9) / grid_mm)

    if gx_min <= gx_max:
        gx = min(max(round(x / grid_mm), gx_min), gx_max)
        sx = round(gx * grid_mm, 9)
    else:
        sx = round(0.5 * (lo_x + hi_x), 9)

    if gy_min <= gy_max:
        gy = min(max(round(y / grid_mm), gy_min), gy_max)
        sy = round(gy * grid_mm, 9)
    else:
        sy = round(0.5 * (lo_y + hi_y), 9)

    if outline_rect is None and not _rect_inside_outline_with_margin(
        sx + item.rel_min_x,
        sy + item.rel_min_y,
        sx + item.rel_max_x,
        sy + item.rel_max_y,
        outline_ring,
        edge_margin,
    ):
        # Pick closest valid grid cell inside general polygon
        base_gx = round(sx / grid_mm)
        base_gy = round(sy / grid_mm)
        for radius in range(1, 30):
            for dx in range(-radius, radius + 1):
                for dy in range(-radius, radius + 1):
                    if max(abs(dx), abs(dy)) != radius:
                        continue
                    tx = round((base_gx + dx) * grid_mm, 9)
                    ty = round((base_gy + dy) * grid_mm, 9)
                    if _rect_inside_outline_with_margin(
                        tx + item.rel_min_x,
                        ty + item.rel_min_y,
                        tx + item.rel_max_x,
                        ty + item.rel_max_y,
                        outline_ring,
                        edge_margin,
                    ):
                        return (tx, ty)
    return (sx, sy)


def auto_place_components(
    board: PCB_Document,
    config: AutoPlaceConfig | None = None,
) -> AutoPlaceReport:
    """Place unlocked PCB components inside the board outline minimizing HPWL without overlaps."""
    if not isinstance(board, PCB_Document):
        raise ValidationError("board must be a PCB_Document instance")
    cfg = config if config is not None else AutoPlaceConfig()
    if not isinstance(cfg, AutoPlaceConfig):
        raise ValidationError("config must be an AutoPlaceConfig instance")

    outline_ring = _require_valid_outline(board)
    outline_rect = _is_axis_aligned_rect(outline_ring)
    xs_out = [p.x for p in outline_ring]
    ys_out = [p.y for p in outline_ring]
    outline_bbox = (min(xs_out), min(ys_out), max(xs_out), max(ys_out))
    interior_anchor = _find_polygon_interior_anchor(outline_ring)

    components = [
        prim
        for prim in board.list_primitives(kind="component")
        if isinstance(prim, PCB_PrimitiveComponent)
    ]
    components.sort(key=lambda c: (c.designator, c.uuid))

    standalone_pins: dict[str, list[tuple[float, float]]] = {}
    for prim in board.list_primitives():
        if isinstance(prim, PCB_PrimitivePad) and prim.net_name and prim.pad_type != PadType.NPTH:
            standalone_pins.setdefault(prim.net_name, []).append((prim.x, prim.y))

    items: list[_PlaceItem] = []
    components_locked = 0
    for comp in components:
        rel_min_x, rel_min_y, rel_max_x, rel_max_y = _component_relative_bbox(comp)
        is_fixed = bool(comp.locked and cfg.respect_locked)
        if is_fixed:
            components_locked += 1
        pad_offsets: list[tuple[str, float, float]] = []
        for pad in comp.pads:
            if pad.net_name and pad.pad_type != PadType.NPTH:
                w_pos = comp.world_pad_position(pad.pad_number)
                pad_offsets.append((pad.net_name, w_pos.x - comp.x, w_pos.y - comp.y))
        items.append(
            _PlaceItem(
                comp=comp,
                x=comp.x,
                y=comp.y,
                orig_x=comp.x,
                orig_y=comp.y,
                rel_min_x=rel_min_x,
                rel_min_y=rel_min_y,
                rel_max_x=rel_max_x,
                rel_max_y=rel_max_y,
                fixed=is_fixed,
                pad_offsets=pad_offsets,
            )
        )

    hpwl_before = _compute_hpwl_from_state(items, standalone_pins)
    warnings: list[str] = []

    if not items:
        return AutoPlaceReport(
            components_moved=0,
            components_locked=0,
            hpwl_before_mm=hpwl_before,
            hpwl_after_mm=hpwl_before,
            overlapping_pairs=0,
            warnings=warnings,
        )

    rng = random.Random(cfg.seed)
    n = len(items)

    # Initial containment clamp for movable items
    for item in items:
        if not item.fixed:
            item.x, item.y = _clamp_item_position(
                item,
                item.x,
                item.y,
                outline_ring,
                outline_rect,
                outline_bbox,
                interior_anchor,
                cfg.edge_margin_mm,
            )

    # Check if any movable component exceeds usable outline span
    usable_w = (outline_bbox[2] - outline_bbox[0]) - 2.0 * cfg.edge_margin_mm
    usable_h = (outline_bbox[3] - outline_bbox[1]) - 2.0 * cfg.edge_margin_mm
    for item in items:
        if not item.fixed:
            cw = item.rel_max_x - item.rel_min_x
            ch = item.rel_max_y - item.rel_min_y
            if cw > usable_w + _EPS or ch > usable_h + _EPS:
                warnings.append(
                    f"Component {item.comp.designator} ({cw:.2f}x{ch:.2f} mm) exceeds usable "
                    f"board interior ({usable_w:.2f}x{usable_h:.2f} mm)"
                )

    # Precompute net membership: net_name -> list of (item_idx, dx, dy)
    net_members: dict[str, list[tuple[int, float, float]]] = {}
    for idx, item in enumerate(items):
        for net_name, dx, dy in item.pad_offsets:
            net_members.setdefault(net_name, []).append((idx, dx, dy))

    # Iterative net-affinity attraction + pairwise overlap repulsion + outline clamping
    for it in range(cfg.iterations):
        progress = it / max(1, cfg.iterations - 1)
        attract_step = 0.45 * (1.0 - 0.75 * progress)

        # 1. Net-affinity attraction targeting net bounding-box / centroid to reduce HPWL
        disp_x = [0.0] * n
        disp_y = [0.0] * n
        counts = [0] * n
        for net_name, members in net_members.items():
            ext_pins = standalone_pins.get(net_name, [])
            if len(members) + len(ext_pins) < 2:
                continue
            pin_coords = [(items[i].x + dx, items[i].y + dy) for i, dx, dy in members]
            all_coords = pin_coords + ext_pins
            for k, (idx, dx, dy) in enumerate(members):
                if items[idx].fixed:
                    continue
                other_xs: list[float] = []
                other_ys: list[float] = []
                for m_idx, (px, py) in enumerate(all_coords):
                    if m_idx == k:
                        continue
                    other_xs.append(px)
                    other_ys.append(py)
                if not other_xs:
                    continue
                # Pull toward average of net centroid and net bbox center (smooth HPWL gradient)
                mean_x = sum(other_xs) / len(other_xs)
                mean_y = sum(other_ys) / len(other_ys)
                mid_x = 0.5 * (min(other_xs) + max(other_xs))
                mid_y = 0.5 * (min(other_ys) + max(other_ys))
                target_pin_x = 0.5 * (mean_x + mid_x)
                target_pin_y = 0.5 * (mean_y + mid_y)
                disp_x[idx] += (target_pin_x - dx) - items[idx].x
                disp_y[idx] += (target_pin_y - dy) - items[idx].y
                counts[idx] += 1

        for idx, item in enumerate(items):
            if not item.fixed and counts[idx] > 0:
                item.x += attract_step * (disp_x[idx] / counts[idx])
                item.y += attract_step * (disp_y[idx] / counts[idx])

        # 2. Pairwise overlap repulsion (multiple inner sub-steps for stability)
        for _ in range(3):
            any_overlap = False
            for i in range(n):
                a = items[i]
                for j in range(i + 1, n):
                    b = items[j]
                    if a.fixed and b.fixed:
                        continue
                    ax0 = a.x + a.rel_min_x
                    ax1 = a.x + a.rel_max_x
                    ay0 = a.y + a.rel_min_y
                    ay1 = a.y + a.rel_max_y
                    bx0 = b.x + b.rel_min_x
                    bx1 = b.x + b.rel_max_x
                    by0 = b.y + b.rel_min_y
                    by1 = b.y + b.rel_max_y
                    ov_x = min(ax1, bx1) - max(ax0, bx0) + cfg.component_gap_mm
                    ov_y = min(ay1, by1) - max(ay0, by0) + cfg.component_gap_mm
                    if ov_x <= _EPS or ov_y <= _EPS:
                        continue
                    any_overlap = True
                    acx = 0.5 * (ax0 + ax1)
                    acy = 0.5 * (ay0 + ay1)
                    bcx = 0.5 * (bx0 + bx1)
                    bcy = 0.5 * (by0 + by1)
                    dx_c = acx - bcx
                    dy_c = acy - bcy
                    if abs(dx_c) < 1e-6 and abs(dy_c) < 1e-6:
                        angle = rng.uniform(0.0, 2.0 * math.pi)
                        dx_c = math.cos(angle)
                        dy_c = math.sin(angle)
                    if ov_x <= ov_y:
                        sign = 1.0 if dx_c >= 0.0 else -1.0
                        push_x = sign * (ov_x + 1e-3)
                        push_y = 0.0
                    else:
                        sign = 1.0 if dy_c >= 0.0 else -1.0
                        push_x = 0.0
                        push_y = sign * (ov_y + 1e-3)

                    if not a.fixed and not b.fixed:
                        a.x += 0.55 * push_x
                        a.y += 0.55 * push_y
                        b.x -= 0.55 * push_x
                        b.y -= 0.55 * push_y
                    elif not a.fixed:
                        a.x += 1.05 * push_x
                        a.y += 1.05 * push_y
                    else:
                        b.x -= 1.05 * push_x
                        b.y -= 1.05 * push_y

            # 3. Clamp inside outline
            for item in items:
                if not item.fixed:
                    item.x, item.y = _clamp_item_position(
                        item,
                        item.x,
                        item.y,
                        outline_ring,
                        outline_rect,
                        outline_bbox,
                        interior_anchor,
                        cfg.edge_margin_mm,
                    )
            if not any_overlap:
                break

    # Snap movable components to grid and run exact spiral grid legalization to guarantee 0 overlaps
    legalized: list[_PlaceItem] = [item for item in items if item.fixed]
    movable_items = [item for item in items if not item.fixed]
    # Place larger components first for better packing during legalization
    movable_items.sort(
        key=lambda it: (
            -((it.rel_max_x - it.rel_min_x) * (it.rel_max_y - it.rel_min_y)),
            it.comp.designator,
        )
    )

    ob_min_x, ob_min_y, ob_max_x, ob_max_y = outline_bbox
    max_search_steps = max(
        10,
        int(math.ceil(max(ob_max_x - ob_min_x, ob_max_y - ob_min_y) / cfg.grid_mm)) + 2,
    )

    for item in movable_items:
        sx, sy = _snap_to_grid_inside_bounds(
            item,
            item.x,
            item.y,
            cfg.grid_mm,
            outline_ring,
            outline_rect,
            outline_bbox,
            cfg.edge_margin_mm,
        )
        item.x, item.y = sx, sy
        if not any(_items_overlap(item, other, cfg.component_gap_mm) for other in legalized):
            legalized.append(item)
            continue

        # Spiral search on grid for nearest non-overlapping legal position inside outline
        lo_x = ob_min_x + cfg.edge_margin_mm - item.rel_min_x
        hi_x = ob_max_x - cfg.edge_margin_mm - item.rel_max_x
        lo_y = ob_min_y + cfg.edge_margin_mm - item.rel_min_y
        hi_y = ob_max_y - cfg.edge_margin_mm - item.rel_max_y
        gx_min = math.ceil((lo_x - 1e-9) / cfg.grid_mm)
        gx_max = math.floor((hi_x + 1e-9) / cfg.grid_mm)
        gy_min = math.ceil((lo_y - 1e-9) / cfg.grid_mm)
        gy_max = math.floor((hi_y + 1e-9) / cfg.grid_mm)

        base_gx = round(sx / cfg.grid_mm)
        base_gy = round(sy / cfg.grid_mm)
        found_pos: tuple[float, float] | None = None

        for radius in range(1, max_search_steps + 1):
            ring_candidates: list[tuple[float, int, int]] = []
            for dx in range(-radius, radius + 1):
                gx = base_gx + dx
                if gx < gx_min or gx > gx_max:
                    continue
                if abs(dx) == radius:
                    dy_iter: Sequence[int] = range(-radius, radius + 1)
                else:
                    dy_iter = (-radius, radius)
                for dy in dy_iter:
                    gy = base_gy + dy
                    if gy < gy_min or gy > gy_max:
                        continue
                    ring_candidates.append((dx * dx + dy * dy, gx, gy))
            ring_candidates.sort(key=lambda c: (c[0], c[1], c[2]))

            for _, gx, gy in ring_candidates:
                cx = round(gx * cfg.grid_mm, 9)
                cy = round(gy * cfg.grid_mm, 9)
                if outline_rect is None and not _rect_inside_outline_with_margin(
                    cx + item.rel_min_x,
                    cy + item.rel_min_y,
                    cx + item.rel_max_x,
                    cy + item.rel_max_y,
                    outline_ring,
                    cfg.edge_margin_mm,
                ):
                    continue
                item.x, item.y = cx, cy
                if not any(_items_overlap(item, other, cfg.component_gap_mm) for other in legalized):
                    found_pos = (cx, cy)
                    break
            if found_pos is not None:
                break

        if found_pos is None:
            item.x, item.y = sx, sy
            warnings.append(
                f"Could not find overlap-free placement for {item.comp.designator} inside outline"
            )
        legalized.append(item)

    # Apply new positions via board.move_component()
    components_moved = 0
    for item in items:
        if item.fixed:
            continue
        if abs(item.x - item.orig_x) > 1e-9 or abs(item.y - item.orig_y) > 1e-9:
            was_locked = item.comp.locked
            if was_locked:
                item.comp.locked = False
            try:
                board.move_component(item.comp.uuid, item.x, item.y)
            finally:
                if was_locked:
                    item.comp.locked = True
            components_moved += 1

    hpwl_after = _compute_hpwl_from_state(items, standalone_pins)
    overlapping_pairs = _count_overlapping_pairs(items, cfg.component_gap_mm)
    if overlapping_pairs > 0:
        warnings.append(f"{overlapping_pairs} overlapping component pair(s) remain after legalization")

    return AutoPlaceReport(
        components_moved=components_moved,
        components_locked=components_locked,
        hpwl_before_mm=hpwl_before,
        hpwl_after_mm=hpwl_after,
        overlapping_pairs=overlapping_pairs,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Vectorized NumPy Grid Rasterization Helpers
# ---------------------------------------------------------------------------


def _segment_dist_sq_grid(
    xs: np.ndarray,
    ys: np.ndarray,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> np.ndarray:
    dx = bx - ax
    dy = by - ay
    len_sq = dx * dx + dy * dy
    if len_sq <= 1e-18:
        return (xs - ax) ** 2 + (ys - ay) ** 2
    t = ((xs - ax) * dx + (ys - ay) * dy) / len_sq
    np.clip(t, 0.0, 1.0, out=t)
    px = ax + t * dx
    py = ay + t * dy
    return (xs - px) ** 2 + (ys - py) ** 2


def _polygon_inside_grid(
    xs: np.ndarray,
    ys: np.ndarray,
    verts: list[Point2D],
) -> np.ndarray:
    mx = xs.shape[0]
    my = ys.shape[1]
    inside = np.zeros((mx, my), dtype=bool)
    n = len(verts)
    for i in range(n):
        a = verts[i]
        b = verts[(i + 1) % n]
        cond_y = (a.y > ys) != (b.y > ys)
        if not np.any(cond_y):
            continue
        x_int = a.x + (ys - a.y) * (b.x - a.x) / (b.y - a.y)
        inside ^= cond_y & (xs < x_int)
    return inside


def _compute_outline_blocked_masks(
    outline_ring: list[Point2D],
    trace_margin: float,
    via_margin: float,
    origin_x: float,
    origin_y: float,
    grid_mm: float,
    nx: int,
    ny: int,
) -> tuple[np.ndarray, np.ndarray]:
    xs = (origin_x + np.arange(nx, dtype=np.float64) * grid_mm)[:, None]
    ys = (origin_y + np.arange(ny, dtype=np.float64) * grid_mm)[None, :]

    rect = _is_axis_aligned_rect(outline_ring)
    if rect is not None:
        rx0, ry0, rx1, ry1 = rect
        t_valid = (
            (xs >= rx0 + trace_margin)
            & (xs <= rx1 - trace_margin)
            & (ys >= ry0 + trace_margin)
            & (ys <= ry1 - trace_margin)
        )
        v_valid = (
            (xs >= rx0 + via_margin)
            & (xs <= rx1 - via_margin)
            & (ys >= ry0 + via_margin)
            & (ys <= ry1 - via_margin)
        )
        return (~t_valid, ~v_valid)

    inside = _polygon_inside_grid(xs, ys, outline_ring)
    min_dist_sq = np.full((nx, ny), np.inf, dtype=np.float64)
    n = len(outline_ring)
    for i in range(n):
        a = outline_ring[i]
        b = outline_ring[(i + 1) % n]
        d2 = _segment_dist_sq_grid(xs, ys, a.x, a.y, b.x, b.y)
        np.minimum(min_dist_sq, d2, out=min_dist_sq)

    t_valid = inside & (min_dist_sq >= trace_margin * trace_margin)
    v_valid = inside & (min_dist_sq >= via_margin * via_margin)
    return (~t_valid, ~v_valid)


def _rasterize_shape_mask(
    shape: tuple[Any, ...],
    inflate: float,
    origin_x: float,
    origin_y: float,
    grid_mm: float,
    nx: int,
    ny: int,
) -> tuple[int, int, np.ndarray] | None:
    """Rasterize shape inflated by inflate mm onto local grid slice (ix0, iy0, bool_mask)."""
    bmin_x, bmin_y, bmax_x, bmax_y = _shape_bbox(shape)
    ix0 = max(0, int(math.floor((bmin_x - inflate - origin_x) / grid_mm)))
    ix1 = min(nx, int(math.ceil((bmax_x + inflate - origin_x) / grid_mm)) + 1)
    iy0 = max(0, int(math.floor((bmin_y - inflate - origin_y) / grid_mm)))
    iy1 = min(ny, int(math.ceil((bmax_y + inflate - origin_y) / grid_mm)) + 1)
    if ix0 >= ix1 or iy0 >= iy1:
        return None

    xs = (origin_x + np.arange(ix0, ix1, dtype=np.float64) * grid_mm)[:, None]
    ys = (origin_y + np.arange(iy0, iy1, dtype=np.float64) * grid_mm)[None, :]
    kind = shape[0]

    if kind == "circle":
        _, c, r = shape
        rr = r + inflate
        mask = ((xs - c.x) ** 2 + (ys - c.y) ** 2) <= rr * rr
        return (ix0, iy0, mask)

    if kind == "capsule":
        _, a, b, r = shape
        rr = r + inflate
        d2 = _segment_dist_sq_grid(xs, ys, a.x, a.y, b.x, b.y)
        mask = d2 <= rr * rr
        return (ix0, iy0, mask)

    if kind == "polyline":
        _, pts, r = shape
        rr = r + inflate
        rr2 = rr * rr
        mask = np.zeros((ix1 - ix0, iy1 - iy0), dtype=bool)
        if len(pts) == 1:
            mask |= ((xs - pts[0].x) ** 2 + (ys - pts[0].y) ** 2) <= rr2
        else:
            for i in range(len(pts) - 1):
                d2 = _segment_dist_sq_grid(xs, ys, pts[i].x, pts[i].y, pts[i + 1].x, pts[i + 1].y)
                mask |= d2 <= rr2
        return (ix0, iy0, mask)

    if kind == "polygon":
        _, verts = shape
        rect = _is_axis_aligned_rect(verts)
        if rect is not None:
            rx0, ry0, rx1, ry1 = rect
            dx = np.maximum(0.0, np.maximum(rx0 - xs, xs - rx1))
            dy = np.maximum(0.0, np.maximum(ry0 - ys, ys - ry1))
            mask = (dx * dx + dy * dy) <= inflate * inflate
            return (ix0, iy0, mask)

        mask = _polygon_inside_grid(xs, ys, verts)
        inf2 = max(inflate, 1e-7) ** 2
        n = len(verts)
        for i in range(n):
            a = verts[i]
            b = verts[(i + 1) % n]
            d2 = _segment_dist_sq_grid(xs, ys, a.x, a.y, b.x, b.y)
            mask |= d2 <= inf2
        return (ix0, iy0, mask)

    raise ValidationError(f"Unsupported shape kind for rasterization: {kind!r}")


# ---------------------------------------------------------------------------
# Multi-Layer 3D Grid A* Auto-Router Internals
# ---------------------------------------------------------------------------


@dataclass
class _ObstacleEntry:
    net_name: str | None
    layer_indices: frozenset[int]
    shape: tuple[Any, ...]
    bbox: tuple[float, float, float, float]
    kind: str  # "copper", "keepout", "cutout", "hole", "pour"
    owner_routed_net: str | None = None


@dataclass
class _HoleEntry:
    x: float
    y: float
    diameter: float
    owner_routed_net: str | None = None


@dataclass
class _PadInfo:
    designator: str
    pad_number: str
    net_name: str
    pos: Point2D
    layer_indices: frozenset[int]
    shape: tuple[Any, ...]
    bbox: tuple[float, float, float, float]
    is_tht: bool


@dataclass
class _RoutedNetRecord:
    net_name: str
    primitive_uuids: list[str] = field(default_factory=list)
    track_specs: list[tuple[Point2D, Point2D, float, int]] = field(default_factory=list)
    via_specs: list[tuple[float, float, float, float, int, int]] = field(default_factory=list)
    obstacles: list[_ObstacleEntry] = field(default_factory=list)
    holes: list[_HoleEntry] = field(default_factory=list)
    trace_slices: list[tuple[int, int, int, np.ndarray]] = field(default_factory=list)
    near_slices: list[tuple[int, int, int, np.ndarray]] = field(default_factory=list)
    via_slices: list[tuple[int, int, int, np.ndarray]] = field(default_factory=list)
    hole_slices: list[tuple[int, int, np.ndarray]] = field(default_factory=list)
    grid_anchors: list[tuple[int, int, int]] = field(default_factory=list)


def _apply_slice_delta_3d(
    grid: np.ndarray,
    slices: list[tuple[int, int, int, np.ndarray]],
    delta: int,
) -> None:
    for l_idx, ix0, iy0, mask in slices:
        ix1 = ix0 + mask.shape[0]
        iy1 = iy0 + mask.shape[1]
        grid[l_idx, ix0:ix1, iy0:iy1] += mask.astype(np.int32) * delta


def _apply_slice_delta_2d(
    grid: np.ndarray,
    slices: list[tuple[int, int, np.ndarray]],
    delta: int,
) -> None:
    for ix0, iy0, mask in slices:
        ix1 = ix0 + mask.shape[0]
        iy1 = iy0 + mask.shape[1]
        grid[ix0:ix1, iy0:iy1] += mask.astype(np.int32) * delta


class _BoardRouter:
    """Stateful 3D grid A* router with exact geometric checking and rip-up-and-reroute."""

    def __init__(
        self,
        board: PCB_Document,
        config: AutoRouteConfig,
        outline_ring: list[Point2D],
    ) -> None:
        self.board = board
        self.config = config
        self.outline_ring = outline_ring
        self.copper_layers = board.layer_stack.active_copper_layer_ids()
        self.num_layers = len(self.copper_layers)
        self.layer_to_idx = {lid: i for i, lid in enumerate(self.copper_layers)}
        self.all_layer_indices = frozenset(range(self.num_layers))

        xs_out = [p.x for p in outline_ring]
        ys_out = [p.y for p in outline_ring]
        g = config.grid_mm
        self.origin_x = math.floor(min(xs_out) / g) * g
        self.origin_y = math.floor(min(ys_out) / g) * g
        self.nx = int(math.ceil((max(xs_out) - self.origin_x) / g)) + 1
        self.ny = int(math.ceil((max(ys_out) - self.origin_y) / g)) + 1

        self.trace_half_w = config.trace_width_mm * 0.5
        self.via_radius = config.via_diameter_mm * 0.5
        self.via_drill_radius = config.via_drill_mm * 0.5
        self.trace_inflate = config.clearance_mm + self.trace_half_w + 1e-4
        self.trace_near_inflate = self.trace_inflate + 0.55 * g
        self.via_inflate = config.clearance_mm + self.via_radius + 1e-4
        self.cutout_trace_inflate = (
            max(config.clearance_mm, config.edge_clearance_mm) + self.trace_half_w + 1e-4
        )
        self.cutout_via_inflate = (
            max(config.clearance_mm, config.edge_clearance_mm) + self.via_radius + 1e-4
        )

        # Board outline edge masks
        self.edge_trace_blocked, self.edge_via_blocked = _compute_outline_blocked_masks(
            outline_ring=outline_ring,
            trace_margin=config.edge_clearance_mm + self.trace_half_w + 1e-4,
            via_margin=config.edge_clearance_mm + self.via_radius + 1e-4,
            origin_x=self.origin_x,
            origin_y=self.origin_y,
            grid_mm=g,
            nx=self.nx,
            ny=self.ny,
        )

        # Static obstacle grids (always active regardless of net)
        self.static_trace_blocked = np.zeros((self.num_layers, self.nx, self.ny), dtype=bool)
        self.static_near_blocked = np.zeros((self.num_layers, self.nx, self.ny), dtype=bool)
        self.static_via_blocked = np.zeros((self.num_layers, self.nx, self.ny), dtype=bool)
        self.static_hole_blocked = np.zeros((self.nx, self.ny), dtype=bool)

        for l_idx in range(self.num_layers):
            self.static_trace_blocked[l_idx] |= self.edge_trace_blocked
            self.static_via_blocked[l_idx] |= self.edge_via_blocked

        # Static net-owned obstacle slices (pads and pre-existing board copper per net)
        self.static_net_trace_count = np.zeros((self.num_layers, self.nx, self.ny), dtype=np.int32)
        self.static_net_near_count = np.zeros((self.num_layers, self.nx, self.ny), dtype=np.int32)
        self.static_net_via_count = np.zeros((self.num_layers, self.nx, self.ny), dtype=np.int32)
        self.static_net_trace_slices: dict[str, list[tuple[int, int, int, np.ndarray]]] = {}
        self.static_net_near_slices: dict[str, list[tuple[int, int, int, np.ndarray]]] = {}
        self.static_net_via_slices: dict[str, list[tuple[int, int, int, np.ndarray]]] = {}

        # Dynamic routed net obstacle refcounts
        self.dyn_trace_count = np.zeros((self.num_layers, self.nx, self.ny), dtype=np.int32)
        self.dyn_near_count = np.zeros((self.num_layers, self.nx, self.ny), dtype=np.int32)
        self.dyn_via_count = np.zeros((self.num_layers, self.nx, self.ny), dtype=np.int32)
        self.dyn_hole_count = np.zeros((self.nx, self.ny), dtype=np.int32)

        # History congestion penalty (PathFinder-style) for rip-up-and-reroute
        self.congestion_cost = np.zeros((self.num_layers, self.nx, self.ny), dtype=np.float32)

        # Exact obstacle collections for precise segment/via verification
        self.obstacles_by_layer: list[list[_ObstacleEntry]] = [[] for _ in range(self.num_layers)]
        self.all_holes: list[_HoleEntry] = []
        self.pads_by_net: dict[str, list[_PadInfo]] = {}
        self.routed_nets: dict[str, _RoutedNetRecord] = {}
        self.warnings: list[str] = []

        self._ingest_existing_board()

    def grid_to_world(self, gx: int, gy: int) -> Point2D:
        return Point2D(
            x=round(self.origin_x + gx * self.config.grid_mm, 9),
            y=round(self.origin_y + gy * self.config.grid_mm, 9),
        )

    def _register_static_obstacle(
        self,
        entry: _ObstacleEntry,
        trace_inf: float,
        via_inf: float,
    ) -> None:
        near_inf = trace_inf + 0.55 * self.config.grid_mm
        t_slice = _rasterize_shape_mask(
            entry.shape, trace_inf, self.origin_x, self.origin_y, self.config.grid_mm, self.nx, self.ny
        )
        n_slice = _rasterize_shape_mask(
            entry.shape, near_inf, self.origin_x, self.origin_y, self.config.grid_mm, self.nx, self.ny
        )
        v_slice = _rasterize_shape_mask(
            entry.shape, via_inf, self.origin_x, self.origin_y, self.config.grid_mm, self.nx, self.ny
        )

        for l_idx in entry.layer_indices:
            self.obstacles_by_layer[l_idx].append(entry)

        if entry.net_name is None:
            if t_slice is not None:
                ix0, iy0, mask = t_slice
                ix1, iy1 = ix0 + mask.shape[0], iy0 + mask.shape[1]
                for l_idx in entry.layer_indices:
                    self.static_trace_blocked[l_idx, ix0:ix1, iy0:iy1] |= mask
            if n_slice is not None:
                ix0, iy0, mask = n_slice
                ix1, iy1 = ix0 + mask.shape[0], iy0 + mask.shape[1]
                for l_idx in entry.layer_indices:
                    self.static_near_blocked[l_idx, ix0:ix1, iy0:iy1] |= mask
            if v_slice is not None:
                ix0, iy0, mask = v_slice
                ix1, iy1 = ix0 + mask.shape[0], iy0 + mask.shape[1]
                for l_idx in entry.layer_indices:
                    self.static_via_blocked[l_idx, ix0:ix1, iy0:iy1] |= mask
        else:
            net = entry.net_name
            t_list = self.static_net_trace_slices.setdefault(net, [])
            n_list = self.static_net_near_slices.setdefault(net, [])
            v_list = self.static_net_via_slices.setdefault(net, [])
            if t_slice is not None:
                ix0, iy0, mask = t_slice
                ix1, iy1 = ix0 + mask.shape[0], iy0 + mask.shape[1]
                for l_idx in entry.layer_indices:
                    t_list.append((l_idx, ix0, iy0, mask))
                    self.static_net_trace_count[l_idx, ix0:ix1, iy0:iy1] += mask.astype(np.int32)
            if n_slice is not None:
                ix0, iy0, mask = n_slice
                ix1, iy1 = ix0 + mask.shape[0], iy0 + mask.shape[1]
                for l_idx in entry.layer_indices:
                    n_list.append((l_idx, ix0, iy0, mask))
                    self.static_net_near_count[l_idx, ix0:ix1, iy0:iy1] += mask.astype(np.int32)
            if v_slice is not None:
                ix0, iy0, mask = v_slice
                ix1, iy1 = ix0 + mask.shape[0], iy0 + mask.shape[1]
                for l_idx in entry.layer_indices:
                    v_list.append((l_idx, ix0, iy0, mask))
                    self.static_net_via_count[l_idx, ix0:ix1, iy0:iy1] += mask.astype(np.int32)

    def _register_static_hole(self, x: float, y: float, diameter: float) -> None:
        self.all_holes.append(_HoleEntry(x=x, y=y, diameter=diameter, owner_routed_net=None))
        h_rad = diameter * 0.5
        hole_clearance = self.via_drill_radius + _MIN_HOLE_TO_HOLE_MM + 1e-4
        h_slice = _rasterize_shape_mask(
            ("circle", Point2D(x=x, y=y), h_rad),
            hole_clearance,
            self.origin_x,
            self.origin_y,
            self.config.grid_mm,
            self.nx,
            self.ny,
        )
        if h_slice is not None:
            ix0, iy0, mask = h_slice
            ix1, iy1 = ix0 + mask.shape[0], iy0 + mask.shape[1]
            self.static_hole_blocked[ix0:ix1, iy0:iy1] |= mask

    def _ingest_existing_board(self) -> None:
        for prim in self.board.list_primitives():
            if isinstance(prim, PCB_PrimitiveComponent):
                for pad in prim.pads:
                    w_pos = prim.world_pad_position(pad.pad_number)
                    w_rot = prim.world_pad_rotation(pad)
                    self._ingest_pad(pad, w_pos, w_rot, prim.designator)

            elif isinstance(prim, PCB_PrimitivePad):
                pos = Point2D(x=prim.x, y=prim.y)
                self._ingest_pad(prim, pos, prim.rotation, "PAD")

            elif isinstance(prim, PCB_PrimitiveLine):
                if self.board.layer_stack.is_copper_layer(prim.layer):
                    l_idx = self.layer_to_idx[prim.layer]
                    shape = ("capsule", prim.start, prim.end, prim.width * 0.5)
                    self._register_static_obstacle(
                        _ObstacleEntry(
                            net_name=prim.net_name,
                            layer_indices=frozenset({l_idx}),
                            shape=shape,
                            bbox=_shape_bbox(shape),
                            kind="copper",
                        ),
                        self.trace_inflate,
                        self.via_inflate,
                    )

            elif isinstance(prim, PCB_PrimitiveArc):
                if self.board.layer_stack.is_copper_layer(prim.layer):
                    l_idx = self.layer_to_idx[prim.layer]
                    pts = arc_to_polyline(
                        prim.center, prim.radius, prim.start_angle, prim.end_angle, segments=16
                    )
                    shape = ("polyline", pts, prim.width * 0.5)
                    self._register_static_obstacle(
                        _ObstacleEntry(
                            net_name=prim.net_name,
                            layer_indices=frozenset({l_idx}),
                            shape=shape,
                            bbox=_shape_bbox(shape),
                            kind="copper",
                        ),
                        self.trace_inflate,
                        self.via_inflate,
                    )

            elif isinstance(prim, PCB_PrimitiveVia):
                pos = Point2D(x=prim.x, y=prim.y)
                spanned = self.board.layer_stack.copper_layers_between(
                    prim.start_layer, prim.end_layer
                )
                l_indices = frozenset(self.layer_to_idx[lid] for lid in spanned)
                shape = ("circle", pos, prim.diameter * 0.5)
                self._register_static_obstacle(
                    _ObstacleEntry(
                        net_name=prim.net_name,
                        layer_indices=l_indices,
                        shape=shape,
                        bbox=_shape_bbox(shape),
                        kind="copper",
                    ),
                    self.trace_inflate,
                    self.via_inflate,
                )
                self._register_static_hole(prim.x, prim.y, prim.drill_diameter)

            elif isinstance(prim, PCB_PrimitivePour):
                if self.board.layer_stack.is_copper_layer(prim.layer):
                    l_idx = self.layer_to_idx[prim.layer]
                    shape = ("polygon", prim.points)
                    pour_clear = max(self.config.clearance_mm, prim.clearance_mm)
                    self._register_static_obstacle(
                        _ObstacleEntry(
                            net_name=prim.net_name,
                            layer_indices=frozenset({l_idx}),
                            shape=shape,
                            bbox=_shape_bbox(shape),
                            kind="pour",
                        ),
                        pour_clear + self.trace_half_w + 1e-4,
                        pour_clear + self.via_radius + 1e-4,
                    )

            elif isinstance(prim, PCB_PrimitiveHole):
                pos = Point2D(x=prim.x, y=prim.y)
                shape = ("circle", pos, prim.diameter * 0.5)
                self._register_static_obstacle(
                    _ObstacleEntry(
                        net_name=None,
                        layer_indices=self.all_layer_indices,
                        shape=shape,
                        bbox=_shape_bbox(shape),
                        kind="hole",
                    ),
                    self.trace_inflate,
                    self.via_inflate,
                )
                self._register_static_hole(prim.x, prim.y, prim.diameter)

            elif isinstance(prim, PCB_PrimitiveRegion):
                if prim.region_type == "KEEPOUT":
                    if prim.layer in (
                        int(PCB_LayerId.KEEPOUT),
                        int(PCB_LayerId.MULTI_LAYER),
                    ):
                        l_indices = self.all_layer_indices
                    elif self.board.layer_stack.is_copper_layer(prim.layer):
                        l_indices = frozenset({self.layer_to_idx[prim.layer]})
                    else:
                        l_indices = frozenset()
                    if l_indices:
                        shape = ("polygon", prim.points)
                        self._register_static_obstacle(
                            _ObstacleEntry(
                                net_name=None,
                                layer_indices=l_indices,
                                shape=shape,
                                bbox=_shape_bbox(shape),
                                kind="keepout",
                            ),
                            self.trace_inflate,
                            self.via_inflate,
                        )
                elif prim.region_type == "CUTOUT":
                    shape = ("polygon", prim.points)
                    self._register_static_obstacle(
                        _ObstacleEntry(
                            net_name=None,
                            layer_indices=self.all_layer_indices,
                            shape=shape,
                            bbox=_shape_bbox(shape),
                            kind="cutout",
                        ),
                        self.cutout_trace_inflate,
                        self.cutout_via_inflate,
                    )

    def _ingest_pad(
        self,
        pad: PCB_PrimitivePad,
        pos: Point2D,
        rot_deg: float,
        designator: str,
    ) -> None:
        if pad.drill_diameter > 0.0:
            self._register_static_hole(pos.x, pos.y, pad.drill_diameter)

        if pad.pad_type == PadType.NPTH:
            hole_shape = ("circle", pos, pad.drill_diameter * 0.5)
            self._register_static_obstacle(
                _ObstacleEntry(
                    net_name=None,
                    layer_indices=self.all_layer_indices,
                    shape=hole_shape,
                    bbox=_shape_bbox(hole_shape),
                    kind="hole",
                ),
                self.trace_inflate,
                self.via_inflate,
            )
            return

        layers = _pad_copper_layers(self.board, pad)
        if not layers:
            return
        l_indices = frozenset(self.layer_to_idx[lid] for lid in layers)
        pad_shape = pad_to_shape(pad, center=pos, rotation_deg=rot_deg)
        bbox = _shape_bbox(pad_shape)

        self._register_static_obstacle(
            _ObstacleEntry(
                net_name=pad.net_name,
                layer_indices=l_indices,
                shape=pad_shape,
                bbox=bbox,
                kind="copper",
            ),
            self.trace_inflate,
            self.via_inflate,
        )

        if pad.net_name:
            self.pads_by_net.setdefault(pad.net_name, []).append(
                _PadInfo(
                    designator=designator,
                    pad_number=pad.pad_number,
                    net_name=pad.net_name,
                    pos=pos,
                    layer_indices=l_indices,
                    shape=pad_shape,
                    bbox=bbox,
                    is_tht=(pad.layer == int(PCB_LayerId.MULTI_LAYER)),
                )
            )

    def _match_pad(
        self,
        net_name: str,
        designator: str,
        pad_number: str,
        pos_tuple: tuple[float, float],
    ) -> _PadInfo | None:
        px, py = pos_tuple
        best: _PadInfo | None = None
        best_d = float("inf")
        for info in self.pads_by_net.get(net_name, []):
            if info.designator == designator and info.pad_number == pad_number:
                d = math.hypot(info.pos.x - px, info.pos.y - py)
                if d < best_d:
                    best_d = d
                    best = info
        return best

    def _build_net_masks(
        self,
        net_name: str,
    ) -> tuple[
        np.ndarray,
        np.ndarray,
        np.ndarray,
        np.ndarray,
        np.ndarray,
        np.ndarray,
        np.ndarray,
    ]:
        """Build active (trace_blocked, near_blocked, via_blocked, hard_trace, hard_via, dyn_trace_other, dyn_via_other)."""
        # Subtract current net's own static obstacles from static_net_* counts
        static_t = self.static_net_trace_count.copy()
        static_n = self.static_net_near_count.copy()
        static_v = self.static_net_via_count.copy()
        if net_name in self.static_net_trace_slices:
            _apply_slice_delta_3d(static_t, self.static_net_trace_slices[net_name], -1)
        if net_name in self.static_net_near_slices:
            _apply_slice_delta_3d(static_n, self.static_net_near_slices[net_name], -1)
        if net_name in self.static_net_via_slices:
            _apply_slice_delta_3d(static_v, self.static_net_via_slices[net_name], -1)

        # Subtract current net's own dynamic obstacles from dyn_* counts
        dyn_t = self.dyn_trace_count.copy()
        dyn_n = self.dyn_near_count.copy()
        dyn_v = self.dyn_via_count.copy()
        own_holes = np.zeros((self.nx, self.ny), dtype=np.int32)
        rec = self.routed_nets.get(net_name)
        if rec is not None:
            _apply_slice_delta_3d(dyn_t, rec.trace_slices, -1)
            _apply_slice_delta_3d(dyn_n, rec.near_slices, -1)
            _apply_slice_delta_3d(dyn_v, rec.via_slices, -1)
            _apply_slice_delta_2d(own_holes, rec.hole_slices, +1)

        hard_trace = self.static_trace_blocked | (static_t > 0)
        hard_hole = self.static_hole_blocked | (own_holes > 0)
        hard_via = self.static_via_blocked | (static_v > 0) | hard_hole[None, :, :]

        # Hole-to-hole clearance applies to ALL holes including same-net vias & THT pads (DRC008)
        hole_any = self.static_hole_blocked | (self.dyn_hole_count > 0)
        dyn_t_other = dyn_t > 0
        dyn_v_other = (dyn_v > 0) | (hole_any & (~hard_hole))[None, :, :]

        trace_blocked = hard_trace | dyn_t_other
        near_blocked = self.static_near_blocked | (static_n > 0) | (dyn_n > 0)
        via_blocked = hard_via | dyn_v_other
        return (
            trace_blocked,
            near_blocked,
            via_blocked,
            hard_trace,
            hard_via,
            dyn_t_other,
            dyn_v_other,
        )

    def _check_segment_exact(
        self,
        a: Point2D,
        b: Point2D,
        layer_idx: int,
        net_name: str,
        *,
        ignore_dynamic_foreign: bool = False,
        edge_clearance_override: float | None = None,
    ) -> bool:
        """Return True iff track segment a->b on layer_idx satisfies all clearance/edge/keepout rules."""
        seg_shape = ("capsule", a, b, self.trace_half_w)
        req_edge = (
            self.config.edge_clearance_mm
            if edge_clearance_override is None
            else edge_clearance_override
        )
        inside, edge_d = _shape_edge_clearance_to_outline(seg_shape, self.outline_ring)
        if (not inside) or (edge_d < req_edge - _EPS):
            return False

        smin_x = min(a.x, b.x) - self.trace_half_w
        smax_x = max(a.x, b.x) + self.trace_half_w
        smin_y = min(a.y, b.y) - self.trace_half_w
        smax_y = max(a.y, b.y) + self.trace_half_w
        req_clear = self.config.clearance_mm
        cutout_clear = max(self.config.clearance_mm, self.config.edge_clearance_mm)

        for obs in self.obstacles_by_layer[layer_idx]:
            if obs.net_name == net_name:
                continue
            if ignore_dynamic_foreign and obs.owner_routed_net is not None:
                continue
            margin = cutout_clear if obs.kind == "cutout" else req_clear
            ox0, oy0, ox1, oy1 = obs.bbox
            if (
                ox1 + margin < smin_x
                or smax_x + margin < ox0
                or oy1 + margin < smin_y
                or smax_y + margin < oy0
            ):
                continue
            dist = distance_between_shapes(seg_shape, obs.shape)
            if obs.kind == "keepout":
                if dist <= _EPS:
                    return False
                if dist < req_clear - _EPS:
                    return False
            else:
                if dist < margin - _EPS:
                    return False
        return True

    def _check_via_exact(
        self,
        pos: Point2D,
        l_lo: int,
        l_hi: int,
        net_name: str,
        extra_vias: list[Point2D] | None = None,
        *,
        ignore_dynamic_foreign: bool = False,
    ) -> bool:
        """Return True iff a via at pos spanning [l_lo..l_hi] satisfies DRC004/005/006/008."""
        via_shape = ("circle", pos, self.via_radius)
        inside, edge_d = _shape_edge_clearance_to_outline(via_shape, self.outline_ring)
        if (not inside) or (edge_d < self.config.edge_clearance_mm - _EPS):
            return False

        # Hole-to-hole clearance >= 0.25 mm against ALL holes (DRC008)
        for h in self.all_holes:
            if ignore_dynamic_foreign and h.owner_routed_net is not None and h.owner_routed_net != net_name:
                continue
            center_dist = math.hypot(pos.x - h.x, pos.y - h.y)
            edge_dist = center_dist - 0.5 * (self.config.via_drill_mm + h.diameter)
            if edge_dist < _MIN_HOLE_TO_HOLE_MM - _EPS:
                return False

        if extra_vias:
            min_cc = self.config.via_drill_mm + _MIN_HOLE_TO_HOLE_MM
            for other in extra_vias:
                if math.hypot(pos.x - other.x, pos.y - other.y) < min_cc - _EPS:
                    return False

        vmin_x = pos.x - self.via_radius
        vmax_x = pos.x + self.via_radius
        vmin_y = pos.y - self.via_radius
        vmax_y = pos.y + self.via_radius
        req_clear = self.config.clearance_mm
        cutout_clear = max(self.config.clearance_mm, self.config.edge_clearance_mm)

        for l_idx in range(l_lo, l_hi + 1):
            for obs in self.obstacles_by_layer[l_idx]:
                if obs.net_name == net_name:
                    continue
                if ignore_dynamic_foreign and obs.owner_routed_net is not None:
                    continue
                margin = cutout_clear if obs.kind == "cutout" else req_clear
                ox0, oy0, ox1, oy1 = obs.bbox
                if (
                    ox1 + margin < vmin_x
                    or vmax_x + margin < ox0
                    or oy1 + margin < vmin_y
                    or vmax_y + margin < oy0
                ):
                    continue
                dist = distance_between_shapes(via_shape, obs.shape)
                if dist < margin - _EPS:
                    return False
        return True

    def _find_pad_entry_nodes(
        self,
        pad: _PadInfo,
        trace_blocked: np.ndarray,
        *,
        ignore_dynamic_foreign: bool = False,
    ) -> list[tuple[int, int, int, float]]:
        """Find valid grid entry/exit nodes (gx, gy, layer_idx, entry_cost_grid) around pad."""
        g = self.config.grid_mm
        gx0 = round((pad.pos.x - self.origin_x) / g)
        gy0 = round((pad.pos.y - self.origin_y) / g)

        # Compute pad's own center edge clearance in case pad is placed between DRC min and config edge margin
        _, pad_edge_d = _shape_edge_clearance_to_outline(
            ("circle", pad.pos, self.trace_half_w), self.outline_ring
        )
        eff_edge = min(self.config.edge_clearance_mm, max(0.0, pad_edge_d))

        pad_span = max(pad.bbox[2] - pad.bbox[0], pad.bbox[3] - pad.bbox[1])
        max_r = max(2, min(8, int(math.ceil(pad_span / g)) + 2))

        candidates: list[tuple[int, int, int, float]] = []
        covered_layers: set[int] = set()
        pad_on_grid = (
            abs(pad.pos.x - (self.origin_x + gx0 * g)) <= 1e-6
            and abs(pad.pos.y - (self.origin_y + gy0 * g)) <= 1e-6
        )

        for r in range(0, max_r + 1):
            ring_found = False
            for dx in range(-r, r + 1):
                gx = gx0 + dx
                if gx < 0 or gx >= self.nx:
                    continue
                if r == 0:
                    dy_vals: Sequence[int] = (0,)
                elif abs(dx) == r:
                    dy_vals = range(-r, r + 1)
                else:
                    dy_vals = (-r, r)
                for dy in dy_vals:
                    if (not self.config.allow_diagonal) and pad_on_grid and dx != 0 and dy != 0:
                        continue
                    gy = gy0 + dy
                    if gy < 0 or gy >= self.ny:
                        continue
                    gpt = self.grid_to_world(gx, gy)
                    stub_len = distance_point_to_point(pad.pos, gpt)
                    stub_grid_cost = stub_len / g
                    for l_idx in sorted(pad.layer_indices):
                        if r > 0 and pad_on_grid and l_idx in covered_layers:
                            continue
                        if trace_blocked[l_idx, gx, gy]:
                            continue
                        if self._check_segment_exact(
                            pad.pos,
                            gpt,
                            l_idx,
                            pad.net_name,
                            ignore_dynamic_foreign=ignore_dynamic_foreign,
                            edge_clearance_override=eff_edge,
                        ):
                            candidates.append((gx, gy, l_idx, stub_grid_cost))
                            covered_layers.add(l_idx)
                            ring_found = True
            if pad_on_grid and covered_layers == pad.layer_indices:
                break
            if ring_found and r >= 1 and covered_layers == pad.layer_indices:
                break
        return candidates

    def _compute_net_island_pads(
        self,
        net_name: str,
        from_pad: _PadInfo,
        to_pad: _PadInfo,
    ) -> tuple[list[_PadInfo], list[_PadInfo], list[tuple[int, int, int]], list[tuple[int, int, int]]]:
        """Identify pads and existing routed grid anchors belonging to from_pad and to_pad islands."""
        net_pads = self.pads_by_net.get(net_name, [])
        items: list[dict[str, Any]] = []
        pad_item_indices: dict[int, int] = {}
        for idx, p in enumerate(net_pads):
            pad_item_indices[idx] = len(items)
            items.append({"layers": set(p.layer_indices), "shape": p.shape, "pad": p})

        # Add existing tracks, arcs, vias, pours on this net
        for prim in self.board.list_primitives(net_name=net_name):
            if isinstance(prim, PCB_PrimitiveLine) and self.board.layer_stack.is_copper_layer(prim.layer):
                items.append(
                    {
                        "layers": {self.layer_to_idx[prim.layer]},
                        "shape": ("capsule", prim.start, prim.end, prim.width * 0.5),
                        "pad": None,
                    }
                )
            elif isinstance(prim, PCB_PrimitiveArc) and self.board.layer_stack.is_copper_layer(prim.layer):
                pts = arc_to_polyline(
                    prim.center, prim.radius, prim.start_angle, prim.end_angle, segments=16
                )
                items.append(
                    {
                        "layers": {self.layer_to_idx[prim.layer]},
                        "shape": ("polyline", pts, prim.width * 0.5),
                        "pad": None,
                    }
                )
            elif isinstance(prim, PCB_PrimitiveVia):
                spanned = self.board.layer_stack.copper_layers_between(
                    prim.start_layer, prim.end_layer
                )
                items.append(
                    {
                        "layers": {self.layer_to_idx[lid] for lid in spanned},
                        "shape": ("circle", Point2D(x=prim.x, y=prim.y), prim.diameter * 0.5),
                        "pad": None,
                    }
                )
            elif isinstance(prim, PCB_PrimitivePour) and self.board.layer_stack.is_copper_layer(prim.layer):
                items.append(
                    {
                        "layers": {self.layer_to_idx[prim.layer]},
                        "shape": ("polygon", prim.points),
                        "pad": None,
                    }
                )

        graph = nx.Graph()
        graph.add_nodes_from(range(len(items)))
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                if not (items[i]["layers"] & items[j]["layers"]):
                    continue
                if distance_between_shapes(items[i]["shape"], items[j]["shape"]) <= _CONNECTIVITY_TOL_MM:
                    graph.add_edge(i, j)

        from_idx = next((i for i, p in enumerate(net_pads) if p is from_pad), -1)
        to_idx = next((i for i, p in enumerate(net_pads) if p is to_pad), -1)
        from_comp = nx.node_connected_component(graph, pad_item_indices[from_idx]) if from_idx >= 0 else set()
        to_comp = nx.node_connected_component(graph, pad_item_indices[to_idx]) if to_idx >= 0 else set()

        from_pads = [items[i]["pad"] for i in from_comp if items[i]["pad"] is not None] or [from_pad]
        to_pads = [items[i]["pad"] for i in to_comp if items[i]["pad"] is not None] or [to_pad]

        # Collect on-grid anchors from already-routed tracks on this net that belong to each island
        from_anchors: list[tuple[int, int, int]] = []
        to_anchors: list[tuple[int, int, int]] = []
        rec = self.routed_nets.get(net_name)
        if rec is not None and rec.grid_anchors:
            from_shapes = [(items[i]["layers"], items[i]["shape"]) for i in from_comp]
            to_shapes = [(items[i]["layers"], items[i]["shape"]) for i in to_comp]
            for gx, gy, l_idx in rec.grid_anchors:
                pt_shape = ("circle", self.grid_to_world(gx, gy), self.trace_half_w)
                if any(
                    l_idx in layers and distance_between_shapes(pt_shape, sh) <= _CONNECTIVITY_TOL_MM
                    for layers, sh in from_shapes
                ):
                    from_anchors.append((gx, gy, l_idx))
                elif any(
                    l_idx in layers and distance_between_shapes(pt_shape, sh) <= _CONNECTIVITY_TOL_MM
                    for layers, sh in to_shapes
                ):
                    to_anchors.append((gx, gy, l_idx))

        return (from_pads, to_pads, from_anchors, to_anchors)

    def _astar_search(
        self,
        net_name: str,
        start_entries: list[tuple[int, int, int, float, Point2D | None]],
        goal_entries: list[tuple[int, int, int, float, Point2D | None]],
        trace_blocked: np.ndarray,
        near_blocked: np.ndarray,
        via_blocked: np.ndarray,
        *,
        soft_trace: np.ndarray | None = None,
        soft_via: np.ndarray | None = None,
    ) -> tuple[list[tuple[int, int, int]], Point2D | None, Point2D | None, bool] | None:
        """Run 3D grid A* returning (grid_path, start_pad_pt, end_pad_pt, hit_limit)."""
        if not start_entries or not goal_entries:
            return None

        nx_dim = self.nx
        ny_dim = self.ny
        num_layers = self.num_layers
        cfg = self.config
        dirs = _DIRS_8 if cfg.allow_diagonal else _DIRS_4
        soft_mode = soft_trace is not None and soft_via is not None
        via_min_cc_grid_sq = (
            (cfg.via_drill_mm + _MIN_HOLE_TO_HOLE_MM + 1e-4) / cfg.grid_mm
        ) ** 2

        # Map goal packed node -> (exit_cost, end_pad_pt)
        goal_map: dict[int, tuple[float, Point2D | None]] = {}
        goal_xs: list[int] = []
        goal_ys: list[int] = []
        goal_layers: set[int] = set()
        for gx, gy, l_idx, exit_cost, pad_pt in goal_entries:
            nid = (l_idx * nx_dim + gx) * ny_dim + gy
            prev = goal_map.get(nid)
            if prev is None or exit_cost < prev[0]:
                goal_map[nid] = (exit_cost, pad_pt)
            goal_xs.append(gx)
            goal_ys.append(gy)
            goal_layers.add(l_idx)

        g_min_x, g_max_x = min(goal_xs), max(goal_xs)
        g_min_y, g_max_y = min(goal_ys), max(goal_ys)
        allow_diag = cfg.allow_diagonal
        via_cost = cfg.via_cost
        bend_cost = cfg.bend_cost
        max_exp = cfg.max_expansions_per_net
        cong = self.congestion_cost

        def heuristic(gx: int, gy: int, l_idx: int) -> float:
            dx = (g_min_x - gx) if gx < g_min_x else ((gx - g_max_x) if gx > g_max_x else 0)
            dy = (g_min_y - gy) if gy < g_min_y else ((gy - g_max_y) if gy > g_max_y else 0)
            if allow_diag:
                d = (dx if dx > dy else dy) + (_SQRT2 - 1.0) * (dy if dx > dy else dx)
            else:
                d = float(dx + dy)
            if l_idx not in goal_layers:
                d += via_cost
            return d

        # Heap entries: (f, h, g, node_id, dir_idx)
        open_heap: list[tuple[float, float, float, int, int]] = []
        g_score: dict[int, float] = {}
        parent: dict[int, int] = {}
        start_pad_map: dict[int, Point2D | None] = {}
        closed: set[int] = set()

        for gx, gy, l_idx, entry_cost, pad_pt in start_entries:
            nid = (l_idx * nx_dim + gx) * ny_dim + gy
            if nid not in g_score or entry_cost < g_score[nid]:
                g_score[nid] = entry_cost
                parent[nid] = -1
                start_pad_map[nid] = pad_pt
                h_val = heuristic(gx, gy, l_idx)
                heapq.heappush(open_heap, (entry_cost + h_val * 1.001, h_val, entry_cost, nid, -1))

        # Track best complete solution (accounting for goal exit_cost)
        best_total_cost = float("inf")
        best_goal_nid = -1
        expansions = 0

        # Cache exact segment checks within this search for speed
        seg_ok_cache: dict[tuple[int, int, int, int, int], bool] = {}

        def _segment_clear(l_idx: int, x1: int, y1: int, x2: int, y2: int) -> bool:
            if (x1, y1) <= (x2, y2):
                key = (l_idx, x1, y1, x2, y2)
            else:
                key = (l_idx, x2, y2, x1, y1)
            cached = seg_ok_cache.get(key)
            if cached is not None:
                return cached
            ok = self._check_segment_exact(
                self.grid_to_world(x1, y1),
                self.grid_to_world(x2, y2),
                l_idx,
                net_name,
                ignore_dynamic_foreign=soft_mode,
            )
            seg_ok_cache[key] = ok
            return ok

        while open_heap:
            f_val, _, cur_g, nid, prev_dir = heapq.heappop(open_heap)
            if f_val >= best_total_cost:
                break
            if nid in closed:
                continue
            closed.add(nid)

            if nid in goal_map:
                exit_cost, _ = goal_map[nid]
                total_c = cur_g + exit_cost
                if total_c < best_total_cost:
                    best_total_cost = total_c
                    best_goal_nid = nid
                # If exit_cost is tiny or f already beats all others, finish immediately
                if exit_cost <= 1e-6:
                    break
                continue

            expansions += 1
            if expansions > max_exp:
                if best_goal_nid != -1:
                    break
                return ([], None, None, True)

            tmp, gy = divmod(nid, ny_dim)
            l_idx, gx = divmod(tmp, nx_dim)
            cur_near = bool(near_blocked[l_idx, gx, gy])

            # 1. Planar moves on current layer
            for d_idx, (dx, dy, step_len) in enumerate(dirs):
                ngx = gx + dx
                ngy = gy + dy
                if ngx < 0 or ngx >= nx_dim or ngy < 0 or ngy >= ny_dim:
                    continue
                if trace_blocked[l_idx, ngx, ngy]:
                    continue
                # Prevent corner-cutting on diagonal moves
                if dx != 0 and dy != 0:
                    if trace_blocked[l_idx, gx + dx, gy] or trace_blocked[l_idx, gx, gy + dy]:
                        continue
                nnid = (l_idx * nx_dim + ngx) * ny_dim + ngy
                if nnid in closed:
                    continue

                if cur_near or near_blocked[l_idx, ngx, ngy]:
                    if not _segment_clear(l_idx, gx, gy, ngx, ngy):
                        continue

                step_cost = step_len + float(cong[l_idx, ngx, ngy])
                if prev_dir != -1 and prev_dir != d_idx:
                    step_cost += bend_cost
                if soft_mode and soft_trace is not None and soft_trace[l_idx, ngx, ngy]:
                    step_cost += 60.0

                ng = cur_g + step_cost
                if ng < g_score.get(nnid, float("inf")):
                    g_score[nnid] = ng
                    parent[nnid] = nid
                    h_val = heuristic(ngx, ngy, l_idx)
                    heapq.heappush(open_heap, (ng + h_val * 1.001, h_val, ng, nnid, d_idx))

            # 2. Layer transitions (vias)
            if num_layers > 1 and not via_blocked[l_idx, gx, gy]:
                # Avoid placing two vias on the same path closer than DRC008 (0.25mm + drill)
                recent_via_too_close = False
                anc = nid
                for _ in range(12):
                    p_anc = parent.get(anc, -1)
                    if p_anc == -1:
                        break
                    a_tmp, a_y = divmod(anc, ny_dim)
                    a_l, a_x = divmod(a_tmp, nx_dim)
                    p_tmp, p_y = divmod(p_anc, ny_dim)
                    p_l, p_x = divmod(p_tmp, nx_dim)
                    if a_l != p_l:
                        if (gx - a_x) ** 2 + (gy - a_y) ** 2 < via_min_cc_grid_sq:
                            recent_via_too_close = True
                            break
                    anc = p_anc

                if not recent_via_too_close:
                    for nl_idx in range(num_layers):
                        if nl_idx == l_idx:
                            continue
                        lo_l, hi_l = (l_idx, nl_idx) if l_idx < nl_idx else (nl_idx, l_idx)
                        span_ok = True
                        soft_via_hit = False
                        for sl in range(lo_l, hi_l + 1):
                            if via_blocked[sl, gx, gy]:
                                span_ok = False
                                break
                            if soft_mode and soft_via is not None and soft_via[sl, gx, gy]:
                                soft_via_hit = True
                        if not span_ok:
                            continue
                        nnid = (nl_idx * nx_dim + gx) * ny_dim + gy
                        if nnid in closed:
                            continue
                        v_cost = via_cost + (90.0 if soft_via_hit else 0.0)
                        ng = cur_g + v_cost
                        if ng < g_score.get(nnid, float("inf")):
                            g_score[nnid] = ng
                            parent[nnid] = nid
                            h_val = heuristic(gx, gy, nl_idx)
                            heapq.heappush(open_heap, (ng + h_val * 1.001, h_val, ng, nnid, -1))

        if best_goal_nid == -1:
            return None

        # Reconstruct path
        path: list[tuple[int, int, int]] = []
        cur = best_goal_nid
        start_nid = cur
        while cur != -1:
            tmp, gy = divmod(cur, ny_dim)
            l_idx, gx = divmod(tmp, nx_dim)
            path.append((gx, gy, l_idx))
            start_nid = cur
            cur = parent.get(cur, -1)
        path.reverse()
        end_pad_pt = goal_map[best_goal_nid][1]
        start_pad_pt = start_pad_map.get(start_nid)
        return (path, start_pad_pt, end_pad_pt, False)

    def _simplify_and_verify_path(
        self,
        net_name: str,
        grid_path: list[tuple[int, int, int]],
        start_pad_pt: Point2D | None,
        end_pad_pt: Point2D | None,
    ) -> tuple[
        list[tuple[Point2D, Point2D, int]],
        list[tuple[Point2D, int, int]],
        list[tuple[int, int, int]],
    ] | None:
        """Convert grid A* path to minimal collinear segments + vias and verify exact DRC compliance."""
        if not grid_path:
            return None

        # Split grid path into contiguous planar runs and vias
        runs: list[tuple[int, list[Point2D]]] = []
        vias: list[tuple[Point2D, int, int]] = []

        i = 0
        n = len(grid_path)
        while i < n:
            gx, gy, l_idx = grid_path[i]
            pt = self.grid_to_world(gx, gy)
            # Check if next step(s) are consecutive layer transitions at the same (gx, gy)
            if i + 1 < n and grid_path[i + 1][0] == gx and grid_path[i + 1][1] == gy:
                if runs and runs[-1][0] == l_idx:
                    runs[-1][1].append(pt)
                else:
                    runs.append((l_idx, [pt]))
                start_l = l_idx
                j = i + 1
                while j < n and grid_path[j][0] == gx and grid_path[j][1] == gy:
                    j += 1
                end_l = grid_path[j - 1][2]
                if start_l != end_l:
                    lo_l, hi_l = (start_l, end_l) if start_l < end_l else (end_l, start_l)
                    vias.append((pt, lo_l, hi_l))
                runs.append((end_l, [pt]))
                i = j
                continue

            if runs and runs[-1][0] == l_idx:
                runs[-1][1].append(pt)
            else:
                runs.append((l_idx, [pt]))
            i += 1

        if not runs:
            return None

        # Attach exact pad center entry/exit points
        if start_pad_pt is not None:
            first_pts = runs[0][1]
            if distance_point_to_point(start_pad_pt, first_pts[0]) > 1e-6:
                first_pts.insert(0, start_pad_pt)
        if end_pad_pt is not None:
            last_pts = runs[-1][1]
            if distance_point_to_point(last_pts[-1], end_pad_pt) > 1e-6:
                last_pts.append(end_pad_pt)

        # Simplify collinear points on each run into minimal segments
        segments: list[tuple[Point2D, Point2D, int]] = []
        for l_idx, pts in runs:
            if len(pts) < 2:
                continue
            simplified: list[Point2D] = [pts[0]]
            for pt in pts[1:]:
                if distance_point_to_point(simplified[-1], pt) <= 1e-7:
                    continue
                if len(simplified) >= 2:
                    a = simplified[-2]
                    b = simplified[-1]
                    v1x, v1y = b.x - a.x, b.y - a.y
                    v2x, v2y = pt.x - b.x, pt.y - b.y
                    l1 = math.hypot(v1x, v1y)
                    l2 = math.hypot(v2x, v2y)
                    if l1 > 1e-9 and l2 > 1e-9:
                        cross = abs(v1x * v2y - v1y * v2x) / (l1 * l2)
                        dot = (v1x * v2x + v1y * v2y) / (l1 * l2)
                        if cross <= 1e-6 and dot > 0.0:
                            simplified[-1] = pt
                            continue
                simplified.append(pt)
            for k in range(len(simplified) - 1):
                if distance_point_to_point(simplified[k], simplified[k + 1]) > 1e-6:
                    segments.append((simplified[k], simplified[k + 1], l_idx))

        # Exact DRC verification of every via
        verified_via_pts: list[Point2D] = []
        for v_pt, lo_l, hi_l in vias:
            if not self._check_via_exact(v_pt, lo_l, hi_l, net_name, extra_vias=verified_via_pts):
                return None
            verified_via_pts.append(v_pt)

        # Exact DRC verification of every segment (allowing relaxed edge clearance only at pad endpoints)
        for idx, (a, b, l_idx) in enumerate(segments):
            edge_ov: float | None = None
            if (idx == 0 and start_pad_pt is not None) or (
                idx == len(segments) - 1 and end_pad_pt is not None
            ):
                _, da = _shape_edge_clearance_to_outline(("circle", a, self.trace_half_w), self.outline_ring)
                _, db = _shape_edge_clearance_to_outline(("circle", b, self.trace_half_w), self.outline_ring)
                pad_d = da if (idx == 0 and start_pad_pt is not None) else db
                if pad_d < self.config.edge_clearance_mm:
                    edge_ov = max(0.0, pad_d)
            if not self._check_segment_exact(a, b, l_idx, net_name, edge_clearance_override=edge_ov):
                return None

        return (segments, vias, list(grid_path))

    def _commit_primitives(
        self,
        net_name: str,
        segments: list[tuple[Point2D, Point2D, int]],
        vias: list[tuple[Point2D, int, int]],
        anchors: list[tuple[int, int, int]],
    ) -> None:
        rec = self.routed_nets.setdefault(net_name, _RoutedNetRecord(net_name=net_name))
        g = self.config.grid_mm

        for a, b, l_idx in segments:
            layer_id = self.copper_layers[l_idx]
            track = self.board.create_track(
                start=a,
                end=b,
                width=self.config.trace_width_mm,
                layer=layer_id,
                net_name=net_name,
            )
            rec.primitive_uuids.append(track.uuid)
            rec.track_specs.append((a, b, self.config.trace_width_mm, layer_id))

            shape = ("capsule", a, b, self.trace_half_w)
            entry = _ObstacleEntry(
                net_name=net_name,
                layer_indices=frozenset({l_idx}),
                shape=shape,
                bbox=_shape_bbox(shape),
                kind="copper",
                owner_routed_net=net_name,
            )
            rec.obstacles.append(entry)
            self.obstacles_by_layer[l_idx].append(entry)

            t_sl = _rasterize_shape_mask(shape, self.trace_inflate, self.origin_x, self.origin_y, g, self.nx, self.ny)
            n_sl = _rasterize_shape_mask(shape, self.trace_near_inflate, self.origin_x, self.origin_y, g, self.nx, self.ny)
            v_sl = _rasterize_shape_mask(shape, self.via_inflate, self.origin_x, self.origin_y, g, self.nx, self.ny)
            if t_sl is not None:
                s = (l_idx, t_sl[0], t_sl[1], t_sl[2])
                rec.trace_slices.append(s)
                _apply_slice_delta_3d(self.dyn_trace_count, [s], +1)
            if n_sl is not None:
                s = (l_idx, n_sl[0], n_sl[1], n_sl[2])
                rec.near_slices.append(s)
                _apply_slice_delta_3d(self.dyn_near_count, [s], +1)
            if v_sl is not None:
                s = (l_idx, v_sl[0], v_sl[1], v_sl[2])
                rec.via_slices.append(s)
                _apply_slice_delta_3d(self.dyn_via_count, [s], +1)

        for v_pt, lo_l, hi_l in vias:
            start_layer = self.copper_layers[lo_l]
            end_layer = self.copper_layers[hi_l]
            via = self.board.create_via(
                x=v_pt.x,
                y=v_pt.y,
                diameter=self.config.via_diameter_mm,
                drill_diameter=self.config.via_drill_mm,
                net_name=net_name,
                start_layer=start_layer,
                end_layer=end_layer,
            )
            rec.primitive_uuids.append(via.uuid)
            rec.via_specs.append(
                (v_pt.x, v_pt.y, self.config.via_diameter_mm, self.config.via_drill_mm, start_layer, end_layer)
            )

            spanned_indices = frozenset(range(lo_l, hi_l + 1))
            shape = ("circle", v_pt, self.via_radius)
            entry = _ObstacleEntry(
                net_name=net_name,
                layer_indices=spanned_indices,
                shape=shape,
                bbox=_shape_bbox(shape),
                kind="copper",
                owner_routed_net=net_name,
            )
            rec.obstacles.append(entry)
            for l_idx in spanned_indices:
                self.obstacles_by_layer[l_idx].append(entry)

            t_sl = _rasterize_shape_mask(shape, self.trace_inflate, self.origin_x, self.origin_y, g, self.nx, self.ny)
            n_sl = _rasterize_shape_mask(shape, self.trace_near_inflate, self.origin_x, self.origin_y, g, self.nx, self.ny)
            v_sl = _rasterize_shape_mask(shape, self.via_inflate, self.origin_x, self.origin_y, g, self.nx, self.ny)
            for l_idx in spanned_indices:
                if t_sl is not None:
                    s = (l_idx, t_sl[0], t_sl[1], t_sl[2])
                    rec.trace_slices.append(s)
                    _apply_slice_delta_3d(self.dyn_trace_count, [s], +1)
                if n_sl is not None:
                    s = (l_idx, n_sl[0], n_sl[1], n_sl[2])
                    rec.near_slices.append(s)
                    _apply_slice_delta_3d(self.dyn_near_count, [s], +1)
                if v_sl is not None:
                    s = (l_idx, v_sl[0], v_sl[1], v_sl[2])
                    rec.via_slices.append(s)
                    _apply_slice_delta_3d(self.dyn_via_count, [s], +1)

            hole_entry = _HoleEntry(
                x=v_pt.x, y=v_pt.y, diameter=self.config.via_drill_mm, owner_routed_net=net_name
            )
            rec.holes.append(hole_entry)
            self.all_holes.append(hole_entry)
            h_sl = _rasterize_shape_mask(
                ("circle", v_pt, self.via_drill_radius),
                self.via_drill_radius + _MIN_HOLE_TO_HOLE_MM + 1e-4,
                self.origin_x,
                self.origin_y,
                g,
                self.nx,
                self.ny,
            )
            if h_sl is not None:
                rec.hole_slices.append(h_sl)
                _apply_slice_delta_2d(self.dyn_hole_count, [h_sl], +1)

        rec.grid_anchors.extend(anchors)

    def _rip_up_net(self, net_name: str) -> None:
        rec = self.routed_nets.pop(net_name, None)
        if rec is None:
            return
        for uid in rec.primitive_uuids:
            self.board.delete_primitive(uid)
        _apply_slice_delta_3d(self.dyn_trace_count, rec.trace_slices, -1)
        _apply_slice_delta_3d(self.dyn_near_count, rec.near_slices, -1)
        _apply_slice_delta_3d(self.dyn_via_count, rec.via_slices, -1)
        _apply_slice_delta_2d(self.dyn_hole_count, rec.hole_slices, -1)
        for l_idx in range(self.num_layers):
            self.obstacles_by_layer[l_idx] = [
                obs for obs in self.obstacles_by_layer[l_idx] if obs.owner_routed_net != net_name
            ]
        self.all_holes = [h for h in self.all_holes if h.owner_routed_net != net_name]

    def _identify_blocking_nets(
        self,
        net_name: str,
        probe_path: list[tuple[int, int, int]],
    ) -> list[str]:
        """Find previously routed foreign nets whose obstacles intersect probe_path."""
        blocking: set[str] = set()
        for other_net, rec in self.routed_nets.items():
            if other_net == net_name:
                continue
            hit = False
            for gx, gy, l_idx in probe_path:
                for sl_l, ix0, iy0, mask in rec.trace_slices:
                    if sl_l != l_idx:
                        continue
                    rx = gx - ix0
                    ry = gy - iy0
                    if 0 <= rx < mask.shape[0] and 0 <= ry < mask.shape[1] and mask[rx, ry]:
                        blocking.add(other_net)
                        hit = True
                        break
                if hit:
                    break
            if not hit:
                # Check via transition cells
                for idx in range(len(probe_path) - 1):
                    gx1, gy1, l1 = probe_path[idx]
                    gx2, gy2, l2 = probe_path[idx + 1]
                    if gx1 == gx2 and gy1 == gy2 and l1 != l2:
                        lo_l, hi_l = (l1, l2) if l1 < l2 else (l2, l1)
                        for sl_l, ix0, iy0, mask in rec.via_slices:
                            if not (lo_l <= sl_l <= hi_l):
                                continue
                            rx = gx1 - ix0
                            ry = gy1 - iy0
                            if 0 <= rx < mask.shape[0] and 0 <= ry < mask.shape[1] and mask[rx, ry]:
                                blocking.add(other_net)
                                break
        return sorted(blocking)

    def _route_single_airwire(
        self,
        net_name: str,
        from_pad: _PadInfo,
        to_pad: _PadInfo,
    ) -> tuple[bool, list[str], bool]:
        """Attempt to route one airwire. Returns (success, blocking_nets, hit_expansion_limit)."""
        (
            trace_blocked,
            near_blocked,
            via_blocked,
            hard_trace,
            hard_via,
            dyn_t_other,
            dyn_v_other,
        ) = self._build_net_masks(net_name)
        from_pads, to_pads, from_anchors, to_anchors = self._compute_net_island_pads(
            net_name, from_pad, to_pad
        )

        # Direct short straight-line connection if pads are very close and share a copper layer
        shared_layers = sorted(from_pad.layer_indices & to_pad.layer_indices)
        if shared_layers and distance_point_to_point(from_pad.pos, to_pad.pos) <= 2.0 * self.config.grid_mm:
            for l_idx in shared_layers:
                if self._check_segment_exact(from_pad.pos, to_pad.pos, l_idx, net_name):
                    self._commit_primitives(net_name, [(from_pad.pos, to_pad.pos, l_idx)], [], [])
                    return (True, [], False)

        start_entries: list[tuple[int, int, int, float, Point2D | None]] = []
        for p in from_pads:
            for gx, gy, l_idx, c in self._find_pad_entry_nodes(p, trace_blocked):
                start_entries.append((gx, gy, l_idx, c, p.pos))
        for gx, gy, l_idx in from_anchors:
            if not trace_blocked[l_idx, gx, gy]:
                start_entries.append((gx, gy, l_idx, 0.0, None))

        goal_entries: list[tuple[int, int, int, float, Point2D | None]] = []
        for p in to_pads:
            for gx, gy, l_idx, c in self._find_pad_entry_nodes(p, trace_blocked):
                goal_entries.append((gx, gy, l_idx, c, p.pos))
        for gx, gy, l_idx in to_anchors:
            if not trace_blocked[l_idx, gx, gy]:
                goal_entries.append((gx, gy, l_idx, 0.0, None))

        hit_limit = False
        if start_entries and goal_entries:
            res = self._astar_search(
                net_name,
                start_entries,
                goal_entries,
                trace_blocked,
                near_blocked,
                via_blocked,
            )
            if res is not None:
                grid_path, sp_pt, ep_pt, hit_limit = res
                if grid_path:
                    verified = self._simplify_and_verify_path(net_name, grid_path, sp_pt, ep_pt)
                    if verified is not None:
                        segments, vias, anchors = verified
                        self._commit_primitives(net_name, segments, vias, anchors)
                        return (True, [], False)

        # Strict route failed -> run soft-obstacle probe A* to detect blocking dynamic nets
        if not self.routed_nets:
            return (False, [], hit_limit)

        soft_starts: list[tuple[int, int, int, float, Point2D | None]] = []
        for p in from_pads:
            for gx, gy, l_idx, c in self._find_pad_entry_nodes(
                p, hard_trace, ignore_dynamic_foreign=True
            ):
                soft_starts.append((gx, gy, l_idx, c, p.pos))
        soft_goals: list[tuple[int, int, int, float, Point2D | None]] = []
        for p in to_pads:
            for gx, gy, l_idx, c in self._find_pad_entry_nodes(
                p, hard_trace, ignore_dynamic_foreign=True
            ):
                soft_goals.append((gx, gy, l_idx, c, p.pos))

        if not soft_starts or not soft_goals:
            return (False, [], hit_limit)

        probe_res = self._astar_search(
            net_name,
            soft_starts,
            soft_goals,
            hard_trace,
            near_blocked,
            hard_via,
            soft_trace=dyn_t_other,
            soft_via=dyn_v_other,
        )
        if probe_res is None or not probe_res[0]:
            return (False, [], hit_limit)

        probe_path = probe_res[0]
        for gx, gy, l_idx in probe_path:
            self.congestion_cost[l_idx, gx, gy] += 2.0
        blockers = self._identify_blocking_nets(net_name, probe_path)
        return (False, blockers, hit_limit)

    def _route_net(self, net_name: str) -> tuple[bool, list[str], bool]:
        """Route all remaining MST airwires for net_name."""
        initial = self.board.compute_ratsnest(net_name=net_name)
        if not initial:
            return (True, [], False)

        max_steps = len(initial) + 4
        attempted_pairs: set[tuple[str, str, str, str]] = set()
        all_blockers: set[str] = set()
        any_limit = False

        for _ in range(max_steps):
            airwires = self.board.compute_ratsnest(net_name=net_name)
            if not airwires:
                return (True, [], any_limit)
            airwires.sort(key=lambda w: (w["length_mm"], w["from_designator"], w["from_pad"]))

            picked: dict[str, Any] | None = None
            for aw in airwires:
                key = (
                    aw["from_designator"],
                    aw["from_pad"],
                    aw["to_designator"],
                    aw["to_pad"],
                )
                if key not in attempted_pairs:
                    picked = aw
                    attempted_pairs.add(key)
                    break
            if picked is None:
                break

            from_pad = self._match_pad(
                net_name,
                picked["from_designator"],
                picked["from_pad"],
                picked["from_pos"],
            )
            to_pad = self._match_pad(
                net_name,
                picked["to_designator"],
                picked["to_pad"],
                picked["to_pos"],
            )
            if from_pad is None or to_pad is None:
                return (False, sorted(all_blockers), any_limit)

            ok, blockers, hit_lim = self._route_single_airwire(net_name, from_pad, to_pad)
            any_limit = any_limit or hit_lim
            if not ok:
                all_blockers.update(blockers)
                return (False, sorted(all_blockers), any_limit)

        remaining = self.board.compute_ratsnest(net_name=net_name)
        return (len(remaining) == 0, sorted(all_blockers), any_limit)

    def _snapshot_state(self) -> dict[str, tuple[list[tuple[Point2D, Point2D, int]], list[tuple[Point2D, int, int]], list[tuple[int, int, int]]]]:
        snap: dict[
            str,
            tuple[
                list[tuple[Point2D, Point2D, int]],
                list[tuple[Point2D, int, int]],
                list[tuple[int, int, int]],
            ],
        ] = {}
        for net_name, rec in self.routed_nets.items():
            segs = [
                (a, b, self.layer_to_idx[lid])
                for a, b, _, lid in rec.track_specs
            ]
            vias = [
                (Point2D(x=vx, y=vy), self.layer_to_idx[sl], self.layer_to_idx[el])
                for vx, vy, _, _, sl, el in rec.via_specs
            ]
            snap[net_name] = (segs, vias, list(rec.grid_anchors))
        return snap

    def _restore_snapshot(
        self,
        snap: dict[str, tuple[list[tuple[Point2D, Point2D, int]], list[tuple[Point2D, int, int]], list[tuple[int, int, int]]]],
    ) -> None:
        for net_name in list(self.routed_nets.keys()):
            self._rip_up_net(net_name)
        for net_name, (segs, vias, anchors) in snap.items():
            self._commit_primitives(net_name, segs, vias, anchors)

    def route_nets(self, ordered_nets: list[str]) -> AutoRouteReport:
        """Route ordered_nets with rip-up-and-reroute and return AutoRouteReport."""
        nets_attempted = len(ordered_nets)
        if nets_attempted == 0:
            rem = len(self.board.compute_ratsnest())
            return AutoRouteReport(
                nets_attempted=0,
                nets_routed=0,
                failed_nets=[],
                tracks_created=0,
                vias_created=0,
                remaining_airwires=rem,
                total_length_mm=0.0,
                warnings=list(self.warnings),
            )

        # Initial routing pass (shortest-first)
        failed_with_blockers: list[tuple[str, list[str]]] = []
        limit_warned: set[str] = set()
        for net_name in ordered_nets:
            ok, blockers, hit_lim = self._route_net(net_name)
            if hit_lim and net_name not in limit_warned:
                limit_warned.add(net_name)
                self.warnings.append(
                    f"Net {net_name!r} reached max_expansions_per_net ({self.config.max_expansions_per_net})"
                )
            if not ok:
                self._rip_up_net(net_name)
                failed_with_blockers.append((net_name, blockers))

        def _evaluate_score() -> tuple[int, int]:
            routed_cnt = sum(
                1 for net in ordered_nets if len(self.board.compute_ratsnest(net_name=net)) == 0
            )
            rem_aw = sum(len(self.board.compute_ratsnest(net_name=net)) for net in ordered_nets)
            return (routed_cnt, -rem_aw)

        best_score = _evaluate_score()
        best_snap = self._snapshot_state()

        # Rip-up-and-reroute passes
        for _ in range(self.config.max_ripup_passes):
            if not failed_with_blockers:
                break
            next_failed: list[tuple[str, list[str]]] = []
            progressed = False

            for fail_net, blockers in failed_with_blockers:
                if len(self.board.compute_ratsnest(net_name=fail_net)) == 0:
                    continue
                if not blockers:
                    next_failed.append((fail_net, []))
                    continue

                # Rip up blocking nets, route fail_net first, then re-route ripped nets
                to_rip = [b for b in blockers if b in self.routed_nets and b != fail_net]
                if not to_rip:
                    next_failed.append((fail_net, []))
                    continue

                before_snap = self._snapshot_state()
                before_score = _evaluate_score()

                for b_net in to_rip:
                    self._rip_up_net(b_net)

                ok_fail, new_blockers, hit_lim = self._route_net(fail_net)
                if hit_lim and fail_net not in limit_warned:
                    limit_warned.add(fail_net)
                    self.warnings.append(
                        f"Net {fail_net!r} reached max_expansions_per_net ({self.config.max_expansions_per_net})"
                    )
                if not ok_fail:
                    self._rip_up_net(fail_net)
                    self._restore_snapshot(before_snap)
                    next_failed.append((fail_net, new_blockers))
                    continue

                reroute_failed: list[tuple[str, list[str]]] = []
                # Re-route ripped nets shortest-first
                ripped_sorted = sorted(
                    to_rip,
                    key=lambda nm: (
                        sum(w["length_mm"] for w in self.board.compute_ratsnest(net_name=nm)),
                        nm,
                    ),
                )
                for b_net in ripped_sorted:
                    ok_b, b_blockers, hit_b = self._route_net(b_net)
                    if hit_b and b_net not in limit_warned:
                        limit_warned.add(b_net)
                        self.warnings.append(
                            f"Net {b_net!r} reached max_expansions_per_net ({self.config.max_expansions_per_net})"
                        )
                    if not ok_b:
                        self._rip_up_net(b_net)
                        reroute_failed.append((b_net, b_blockers))

                after_score = _evaluate_score()
                if after_score > best_score:
                    best_score = after_score
                    best_snap = self._snapshot_state()
                    progressed = True
                    next_failed.extend(reroute_failed)
                elif after_score >= before_score and reroute_failed:
                    # Allow lateral shift so subsequent rip-up pass can resolve remaining blocker
                    progressed = True
                    next_failed.extend(reroute_failed)
                else:
                    self._restore_snapshot(before_snap)
                    next_failed.append((fail_net, blockers))

            failed_with_blockers = next_failed
            if not progressed:
                break

        # Restore highest-scoring routing snapshot if current state is worse
        if _evaluate_score() < best_score:
            self._restore_snapshot(best_snap)

        # Build final report
        failed_nets: list[str] = []
        nets_routed = 0
        for net_name in ordered_nets:
            rem_net = self.board.compute_ratsnest(net_name=net_name)
            if len(rem_net) == 0:
                nets_routed += 1
            else:
                failed_nets.append(net_name)
                self.warnings.append(
                    f"Failed to completely route net {net_name!r} ({len(rem_net)} remaining airwire(s))"
                )

        tracks_created = 0
        vias_created = 0
        total_length_mm = 0.0
        for rec in self.routed_nets.values():
            tracks_created += len(rec.track_specs)
            vias_created += len(rec.via_specs)
            for a, b, _, _ in rec.track_specs:
                total_length_mm += distance_point_to_point(a, b)

        remaining_airwires = len(self.board.compute_ratsnest())
        return AutoRouteReport(
            nets_attempted=nets_attempted,
            nets_routed=nets_routed,
            failed_nets=failed_nets,
            tracks_created=tracks_created,
            vias_created=vias_created,
            remaining_airwires=remaining_airwires,
            total_length_mm=total_length_mm,
            warnings=list(self.warnings),
        )


def auto_route_board(
    board: PCB_Document,
    config: AutoRouteConfig | None = None,
    *,
    nets: Sequence[str] | None = None,
) -> AutoRouteReport:
    """Auto-route unrouted PCB nets using multi-layer 3D grid A* with rip-up-and-reroute."""
    if not isinstance(board, PCB_Document):
        raise ValidationError("board must be a PCB_Document instance")
    cfg = config if config is not None else AutoRouteConfig()
    if not isinstance(cfg, AutoRouteConfig):
        raise ValidationError("config must be an AutoRouteConfig instance")

    outline_ring = _require_valid_outline(board)

    requested_nets: list[str] | None = None
    if nets is not None:
        seen_req: set[str] = set()
        requested_nets = []
        for item in nets:
            name = require_non_empty_str(item, "nets")
            if name not in seen_req:
                seen_req.add(name)
                requested_nets.append(name)

    all_airwires = board.compute_ratsnest()
    airwires_by_net: dict[str, list[dict[str, Any]]] = {}
    for aw in all_airwires:
        net_name = str(aw["net_name"])
        if requested_nets is not None and net_name not in requested_nets:
            continue
        airwires_by_net.setdefault(net_name, []).append(aw)

    # Order nets shortest-first deterministically
    ordered_nets = sorted(
        airwires_by_net.keys(),
        key=lambda nm: (
            sum(float(w["length_mm"]) for w in airwires_by_net[nm]),
            min(float(w["length_mm"]) for w in airwires_by_net[nm]),
            nm,
        ),
    )

    router = _BoardRouter(board=board, config=cfg, outline_ring=outline_ring)
    if requested_nets is not None:
        known_board_nets = {n.name for n in board.list_nets()} | set(router.pads_by_net.keys())
        for req_net in requested_nets:
            if req_net not in known_board_nets:
                router.warnings.append(f"Requested net {req_net!r} does not exist on board")

    return router.route_nets(ordered_nets)


__all__ = [
    "AutoPlaceConfig",
    "AutoPlaceReport",
    "AutoRouteConfig",
    "AutoRouteReport",
    "auto_place_components",
    "auto_route_board",
]
