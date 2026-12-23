"""PCB net length measurement, differential pair verification, matched-length checks, and meander tuning."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any, Literal

import networkx as nx
from pydantic import Field, ValidationInfo, field_validator, model_validator

from jlceda.core.errors import ValidationError
from jlceda.core.geometry import (
    Point2D,
    arc_to_polyline,
    distance_point_to_point,
    distance_point_to_segment,
    distance_segment_to_segment,
    is_closed_polygon,
    polygon_area,
    polygon_is_simple,
    segments_intersect,
)
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import (
    require_finite,
    require_non_empty_str,
    require_non_negative,
    require_positive,
)
from jlceda.lib.models import PadType
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.drc import PCB_DRC, _shape_edge_clearance_to_outline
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
    distance_point_to_shape,
    pad_to_shape,
)

_EPS = 1e-9
_CONN_TOL_MM = 1e-3
_PARALLEL_COS_THRESHOLD = 0.95
_CHAMFER_RATIO = 0.20
_ETA0_OVER_2PI = 59.9584916  # free-space impedance / (2 * pi) in Ohms


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationError(
            f"{name} must be a non-negative integer, got {value!r}",
            details={"field": name},
        )
    return int(value)


class NetLengthResult(JlcBaseModel):
    """Exact copper length and topology breakdown for a single PCB net."""

    net_name: str
    total_copper_mm: float
    longest_path_mm: float
    track_count: int
    arc_count: int
    via_count: int
    via_z_mm: float
    layer_lengths_mm: dict[int, float] = Field(default_factory=dict)

    @field_validator("net_name")
    @classmethod
    def _validate_net_name(cls, value: str) -> str:
        return require_non_empty_str(value, "net_name")

    @field_validator("total_copper_mm", "longest_path_mm", "via_z_mm", mode="before")
    @classmethod
    def _validate_non_neg_lengths(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")

    @field_validator("track_count", "arc_count", "via_count", mode="before")
    @classmethod
    def _validate_counts(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_non_negative_int(value, info.field_name or "count")

    @field_validator("layer_lengths_mm")
    @classmethod
    def _validate_layer_lengths(cls, value: dict[int, float]) -> dict[int, float]:
        cleaned: dict[int, float] = {}
        for k, v in value.items():
            if isinstance(k, bool) or not isinstance(k, int):
                raise ValidationError(
                    f"layer_lengths_mm keys must be integer layer IDs, got {k!r}"
                )
            cleaned[int(k)] = require_non_negative(v, f"layer_lengths_mm[{k}]")
        return cleaned


class DiffPairSpec(JlcBaseModel):
    """Design rule specification for a differential signal pair."""

    name: str
    positive_net: str
    negative_net: str
    target_gap_mm: float = 0.20
    gap_tolerance_mm: float = 0.08
    max_skew_mm: float = 0.50
    target_impedance_ohm: float = 90.0
    dielectric_er: float = 4.2
    dielectric_h_mm: float = 0.20

    @field_validator("name", "positive_net", "negative_net")
    @classmethod
    def _validate_names(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "name")

    @field_validator(
        "target_gap_mm",
        "target_impedance_ohm",
        "dielectric_er",
        "dielectric_h_mm",
        mode="before",
    )
    @classmethod
    def _validate_positive_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator("gap_tolerance_mm", "max_skew_mm", mode="before")
    @classmethod
    def _validate_non_neg_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")

    @model_validator(mode="after")
    def _validate_pair_rules(self) -> DiffPairSpec:
        if self.positive_net == self.negative_net:
            raise ValidationError(
                f"DiffPairSpec {self.name!r} positive_net and negative_net must differ",
                details={"positive_net": self.positive_net, "negative_net": self.negative_net},
            )
        if self.dielectric_er < 1.0:
            raise ValidationError(
                f"dielectric_er must be >= 1.0, got {self.dielectric_er}",
                details={"dielectric_er": self.dielectric_er},
            )
        return self


class DiffPairResult(JlcBaseModel):
    """Measured coupling, skew, and impedance result for a differential pair."""

    name: str
    positive_net: str
    negative_net: str
    positive_length_mm: float
    negative_length_mm: float
    skew_mm: float
    min_gap_mm: float | None
    max_gap_mm: float | None
    coupled_ratio: float
    estimated_zdiff_ohm: float | None
    passed: bool

    @field_validator("name", "positive_net", "negative_net")
    @classmethod
    def _validate_names(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "name")

    @field_validator("positive_length_mm", "negative_length_mm", "skew_mm", mode="before")
    @classmethod
    def _validate_non_neg(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")

    @field_validator("min_gap_mm", "max_gap_mm", "estimated_zdiff_ohm", mode="before")
    @classmethod
    def _validate_optional_non_neg(cls, value: Any, info: ValidationInfo) -> float | None:
        if value is None:
            return None
        return require_non_negative(value, info.field_name or "value")

    @field_validator("coupled_ratio", mode="before")
    @classmethod
    def _validate_coupled_ratio(cls, value: Any) -> float:
        val = require_non_negative(value, "coupled_ratio")
        if val > 1.0 + 1e-9:
            raise ValidationError(
                f"coupled_ratio must be in [0.0, 1.0], got {val}",
                details={"coupled_ratio": val},
            )
        return min(1.0, val)


class LengthMatchGroup(JlcBaseModel):
    """Matched-length group specification for parallel buses or clock nets."""

    name: str
    nets: list[str]
    tolerance_mm: float = 1.0
    target_length_mm: float | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return require_non_empty_str(value, "name")

    @field_validator("nets")
    @classmethod
    def _validate_nets(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValidationError("LengthMatchGroup nets must not be empty")
        return [require_non_empty_str(n, "nets[]") for n in value]

    @field_validator("tolerance_mm", mode="before")
    @classmethod
    def _validate_tolerance(cls, value: Any) -> float:
        return require_non_negative(value, "tolerance_mm")

    @field_validator("target_length_mm", mode="before")
    @classmethod
    def _validate_target(cls, value: Any) -> float | None:
        if value is None:
            return None
        return require_positive(value, "target_length_mm")


class LengthTuningViolation(JlcBaseModel):
    """Violation produced by differential pair or matched-length verification."""

    code: str
    severity: Literal["ERROR", "WARNING"]
    group_name: str
    nets: list[str]
    message: str
    measured_mm: float
    limit_mm: float

    @field_validator("code", "group_name", "message")
    @classmethod
    def _validate_text_fields(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value")

    @field_validator("nets")
    @classmethod
    def _validate_nets(cls, value: list[str]) -> list[str]:
        return [require_non_empty_str(n, "nets[]") for n in value]

    @field_validator("measured_mm", "limit_mm", mode="before")
    @classmethod
    def _validate_finite_nums(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")


class LengthCheckReport(JlcBaseModel):
    """Aggregated report for differential pair and/or matched-length verification."""

    passed: bool
    net_lengths: dict[str, NetLengthResult] = Field(default_factory=dict)
    diff_pairs: list[DiffPairResult] = Field(default_factory=list)
    violations: list[LengthTuningViolation] = Field(default_factory=list)


class MeanderConfig(JlcBaseModel):
    """Configuration for serpentine/trombone length-tuning meanders."""

    amplitude_mm: float = 1.0
    max_amplitude_mm: float = 3.0
    pitch_mm: float = 0.8
    clearance_mm: float = 0.20
    tolerance_mm: float = 0.10
    edge_clearance_mm: float = 0.40
    corner_style: Literal["chamfer", "square"] = "chamfer"

    @field_validator("amplitude_mm", "max_amplitude_mm", "pitch_mm", mode="before")
    @classmethod
    def _validate_positive(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator("clearance_mm", "tolerance_mm", "edge_clearance_mm", mode="before")
    @classmethod
    def _validate_non_neg(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")

    @model_validator(mode="after")
    def _validate_amplitude_bounds(self) -> MeanderConfig:
        if self.max_amplitude_mm < self.amplitude_mm - _EPS:
            raise ValidationError(
                f"max_amplitude_mm ({self.max_amplitude_mm}) must be >= amplitude_mm ({self.amplitude_mm})",
                details={
                    "amplitude_mm": self.amplitude_mm,
                    "max_amplitude_mm": self.max_amplitude_mm,
                },
            )
        return self


class TuneResult(JlcBaseModel):
    """Outcome of meandering a PCB net toward a target electrical length."""

    net_name: str
    before_mm: float
    after_mm: float
    target_mm: float
    delta_added_mm: float
    achieved: bool
    meander_waves: int
    tracks_replaced: int
    tracks_created: int
    warnings: list[str] = Field(default_factory=list)

    @field_validator("net_name")
    @classmethod
    def _validate_net_name(cls, value: str) -> str:
        return require_non_empty_str(value, "net_name")

    @field_validator("before_mm", "after_mm", "target_mm", mode="before")
    @classmethod
    def _validate_non_neg_len(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")

    @field_validator("delta_added_mm", mode="before")
    @classmethod
    def _validate_delta(cls, value: Any) -> float:
        return require_finite(value, "delta_added_mm")

    @field_validator("meander_waves", "tracks_replaced", "tracks_created", mode="before")
    @classmethod
    def _validate_counts(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_non_negative_int(value, info.field_name or "count")


# ---------------------------------------------------------------------------
# Internal geometry & graph helpers
# ---------------------------------------------------------------------------


def _validate_board(board: PCB_Document) -> None:
    if not isinstance(board, PCB_Document):
        raise ValidationError("board must be a PCB_Document instance")


def _project_param(pt: Point2D, a: Point2D, b: Point2D) -> float:
    dx = b.x - a.x
    dy = b.y - a.y
    len_sq = dx * dx + dy * dy
    if len_sq <= 1e-18:
        return 0.0
    t = ((pt.x - a.x) * dx + (pt.y - a.y) * dy) / len_sq
    return max(0.0, min(1.0, t))


def _segment_intersection_point(
    a1: Point2D,
    a2: Point2D,
    b1: Point2D,
    b2: Point2D,
) -> Point2D | None:
    """Return exact intersection point of non-parallel intersecting segments, or None."""
    if not segments_intersect(a1, a2, b1, b2, tol=1e-9):
        return None
    dax = a2.x - a1.x
    day = a2.y - a1.y
    dbx = b2.x - b1.x
    dby = b2.y - b1.y
    denom = dax * dby - day * dbx
    if abs(denom) <= 1e-12:
        return None
    t = ((b1.x - a1.x) * dby - (b1.y - a1.y) * dbx) / denom
    t = max(0.0, min(1.0, t))
    return Point2D(x=a1.x + t * dax, y=a1.y + t * day)


def _arc_point(center: Point2D, radius: float, angle_deg: float) -> Point2D:
    rad = math.radians(angle_deg)
    return Point2D(x=center.x + radius * math.cos(rad), y=center.y + radius * math.sin(rad))


def _arc_angle_fraction(
    pt: Point2D,
    center: Point2D,
    start_angle: float,
    end_angle: float,
) -> float | None:
    """Map point on circle into arc sweep fraction in [0.0, 1.0], or None if outside."""
    sweep = end_angle - start_angle
    if abs(sweep) <= 1e-9:
        return 0.0
    ang = math.degrees(math.atan2(pt.y - center.y, pt.x - center.x))
    # Shift ang into the neighborhood of start_angle along sweep direction
    rel = (ang - start_angle) % 360.0
    if sweep > 0.0:
        if rel <= sweep + 1e-6:
            return max(0.0, min(1.0, rel / sweep))
        if abs(rel - 360.0) <= 1e-6:
            return 0.0
    else:
        neg_rel = rel - 360.0 if rel > 1e-6 else rel
        if neg_rel >= sweep - 1e-6:
            return max(0.0, min(1.0, neg_rel / sweep))
    return None


def _via_span_z_mm(
    board: PCB_Document,
    layer_a: int,
    layer_b: int,
    board_thickness_mm: float,
) -> float:
    order = board.layer_stack.active_copper_layer_ids()
    if len(order) < 2 or layer_a not in order or layer_b not in order:
        return 0.0
    i1 = order.index(layer_a)
    i2 = order.index(layer_b)
    return board_thickness_mm * (abs(i2 - i1) / (len(order) - 1))


def _dedup_sorted_params(params: list[float], tol: float = 1e-7) -> list[float]:
    ordered = sorted(params)
    result: list[float] = []
    for val in ordered:
        if not result or val - result[-1] > tol:
            result.append(val)
    if result and abs(result[-1] - 1.0) <= tol:
        result[-1] = 1.0
    return result


def _measure_net_length_internal(
    board: PCB_Document,
    net_name: str,
    *,
    include_via_z: bool = True,
    board_thickness_mm: float = 1.6,
) -> tuple[NetLengthResult, set[str]]:
    """Compute NetLengthResult and the set of track UUIDs lying on the longest path."""
    _validate_board(board)
    require_non_empty_str(net_name, "net_name")
    if not isinstance(include_via_z, bool):
        raise ValidationError("include_via_z must be a bool")
    thickness = require_positive(board_thickness_mm, "board_thickness_mm")

    tracks: list[PCB_PrimitiveLine] = []
    arcs: list[PCB_PrimitiveArc] = []
    vias: list[PCB_PrimitiveVia] = []
    pours: list[PCB_PrimitivePour] = []
    pads: list[dict[str, Any]] = []

    for prim in board.list_primitives():
        if isinstance(prim, PCB_PrimitiveComponent):
            for pad in prim.pads:
                if pad.net_name != net_name or pad.pad_type == PadType.NPTH:
                    continue
                layers = board._pad_copper_layers(pad)
                if not layers:
                    continue
                w_pos = prim.world_pad_position(pad.pad_number)
                w_rot = prim.world_pad_rotation(pad)
                pads.append(
                    {
                        "uuid": pad.uuid,
                        "pos": w_pos,
                        "layers": layers,
                        "shape": pad_to_shape(pad, center=w_pos, rotation_deg=w_rot),
                    }
                )
        elif isinstance(prim, PCB_PrimitivePad):
            if prim.net_name != net_name or prim.pad_type == PadType.NPTH:
                continue
            layers = board._pad_copper_layers(prim)
            if not layers:
                continue
            pos = Point2D(x=prim.x, y=prim.y)
            pads.append(
                {
                    "uuid": prim.uuid,
                    "pos": pos,
                    "layers": layers,
                    "shape": pad_to_shape(prim, center=pos, rotation_deg=prim.rotation),
                }
            )
        elif isinstance(prim, PCB_PrimitiveLine):
            if prim.net_name == net_name and board.layer_stack.is_copper_layer(prim.layer):
                tracks.append(prim)
        elif isinstance(prim, PCB_PrimitiveArc):
            if prim.net_name == net_name and board.layer_stack.is_copper_layer(prim.layer):
                arcs.append(prim)
        elif isinstance(prim, PCB_PrimitiveVia):
            if prim.net_name == net_name:
                vias.append(prim)
        elif isinstance(prim, PCB_PrimitivePour):
            if prim.net_name == net_name and board.layer_stack.is_copper_layer(prim.layer):
                pours.append(prim)

    layer_lengths: dict[int, float] = {}
    for tr in tracks:
        seg_len = distance_point_to_point(tr.start, tr.end)
        layer_lengths[tr.layer] = layer_lengths.get(tr.layer, 0.0) + seg_len

    for arc in arcs:
        arc_len = arc.radius * abs(arc.end_angle - arc.start_angle) * math.pi / 180.0
        layer_lengths[arc.layer] = layer_lengths.get(arc.layer, 0.0) + arc_len

    via_z_total = 0.0
    if include_via_z:
        for via in vias:
            via_z_total += _via_span_z_mm(board, via.start_layer, via.end_layer, thickness)

    total_copper = sum(layer_lengths.values()) + via_z_total

    if not tracks and not arcs and not vias and not pours:
        return (
            NetLengthResult(
                net_name=net_name,
                total_copper_mm=0.0,
                longest_path_mm=0.0,
                track_count=0,
                arc_count=0,
                via_count=0,
                via_z_mm=0.0,
                layer_lengths_mm={},
            ),
            set(),
        )

    # Build weighted copper graph via networkx
    graph = nx.Graph()
    # Track spatial nodes per layer: (node_id, Point2D, copper_radius, prim_key)
    layer_point_nodes: dict[int, list[tuple[Any, Point2D, float, tuple[str, int]]]] = {}

    def _register_layer_node(
        node_id: Any,
        layer: int,
        pos: Point2D,
        radius: float,
        prim_key: tuple[str, int],
    ) -> None:
        graph.add_node(node_id, pos=pos, layer=layer)
        layer_point_nodes.setdefault(layer, []).append((node_id, pos, radius, prim_key))

    # Precompute via spanned layers and arc polylines/endpoints
    via_layers_list: list[list[int]] = []
    active_order = board.layer_stack.active_copper_layer_ids()
    for via in vias:
        spanned = board.layer_stack.copper_layers_between(via.start_layer, via.end_layer)
        ordered_spanned = [lid for lid in active_order if lid in spanned]
        via_layers_list.append(ordered_spanned)

    arc_meta: list[tuple[Point2D, Point2D, list[Point2D]]] = []
    for arc in arcs:
        p_s = _arc_point(arc.center, arc.radius, arc.start_angle)
        p_e = _arc_point(arc.center, arc.radius, arc.end_angle)
        poly = arc_to_polyline(arc.center, arc.radius, arc.start_angle, arc.end_angle, segments=24)
        arc_meta.append((p_s, p_e, poly))

    # 1. Tracks with T-junction / crossing / via / pad splits
    for ti, tr in enumerate(tracks):
        seg_len = distance_point_to_point(tr.start, tr.end)
        params = [0.0, 1.0]
        half_w = tr.width * 0.5
        if seg_len > _EPS:
            for tj, other in enumerate(tracks):
                if tj == ti or other.layer != tr.layer:
                    continue
                if distance_point_to_segment(other.start, tr.start, tr.end) <= _CONN_TOL_MM:
                    params.append(_project_param(other.start, tr.start, tr.end))
                if distance_point_to_segment(other.end, tr.start, tr.end) <= _CONN_TOL_MM:
                    params.append(_project_param(other.end, tr.start, tr.end))
                inter = _segment_intersection_point(tr.start, tr.end, other.start, other.end)
                if inter is not None:
                    params.append(_project_param(inter, tr.start, tr.end))
            for aj, arc in enumerate(arcs):
                if arc.layer != tr.layer:
                    continue
                p_s, p_e, _ = arc_meta[aj]
                if distance_point_to_segment(p_s, tr.start, tr.end) <= _CONN_TOL_MM:
                    params.append(_project_param(p_s, tr.start, tr.end))
                if distance_point_to_segment(p_e, tr.start, tr.end) <= _CONN_TOL_MM:
                    params.append(_project_param(p_e, tr.start, tr.end))
            for vj, via in enumerate(vias):
                if tr.layer not in via_layers_list[vj]:
                    continue
                v_pos = Point2D(x=via.x, y=via.y)
                if distance_point_to_segment(v_pos, tr.start, tr.end) <= via.diameter * 0.5 + half_w + _CONN_TOL_MM:
                    params.append(_project_param(v_pos, tr.start, tr.end))
            for pad in pads:
                if tr.layer not in pad["layers"]:
                    continue
                if (
                    distance_between_shapes(("capsule", tr.start, tr.end, half_w), pad["shape"])
                    <= _CONN_TOL_MM
                ):
                    params.append(_project_param(pad["pos"], tr.start, tr.end))

        unique_t = _dedup_sorted_params(params, tol=1e-7 / max(seg_len, 1.0))
        prev_node: Any = None
        prev_t = 0.0
        for k, t_val in enumerate(unique_t):
            pt = Point2D(
                x=tr.start.x + t_val * (tr.end.x - tr.start.x),
                y=tr.start.y + t_val * (tr.end.y - tr.start.y),
            )
            node_id = ("track", ti, k)
            _register_layer_node(node_id, tr.layer, pt, half_w, ("track", ti))
            if prev_node is not None:
                sub_len = seg_len * (t_val - prev_t)
                graph.add_edge(prev_node, node_id, weight=sub_len, track_uuid=tr.uuid)
            prev_node = node_id
            prev_t = t_val

    # 2. Arcs with endpoint / intermediate junction splits
    for ai, arc in enumerate(arcs):
        sweep = arc.end_angle - arc.start_angle
        total_arc_len = arc.radius * abs(sweep) * math.pi / 180.0
        half_w = arc.width * 0.5
        fracs = [0.0, 1.0]
        if total_arc_len > _EPS:
            _, _, poly = arc_meta[ai]
            arc_shape = ("polyline", poly, half_w)
            for tr in tracks:
                if tr.layer != arc.layer:
                    continue
                for pt in (tr.start, tr.end):
                    if abs(distance_point_to_point(pt, arc.center) - arc.radius) <= _CONN_TOL_MM:
                        f_val = _arc_angle_fraction(pt, arc.center, arc.start_angle, arc.end_angle)
                        if f_val is not None:
                            fracs.append(f_val)
            for vj, via in enumerate(vias):
                if arc.layer not in via_layers_list[vj]:
                    continue
                v_pos = Point2D(x=via.x, y=via.y)
                if distance_point_to_shape(v_pos, arc_shape) <= via.diameter * 0.5 + _CONN_TOL_MM:
                    f_val = _arc_angle_fraction(v_pos, arc.center, arc.start_angle, arc.end_angle)
                    if f_val is not None:
                        fracs.append(f_val)
            for pad in pads:
                if arc.layer not in pad["layers"]:
                    continue
                if distance_between_shapes(arc_shape, pad["shape"]) <= _CONN_TOL_MM:
                    f_val = _arc_angle_fraction(
                        pad["pos"], arc.center, arc.start_angle, arc.end_angle
                    )
                    if f_val is not None:
                        fracs.append(f_val)

        unique_f = _dedup_sorted_params(fracs, tol=1e-7)
        prev_node = None
        prev_f = 0.0
        for k, f_val in enumerate(unique_f):
            ang = arc.start_angle + f_val * sweep
            pt = _arc_point(arc.center, arc.radius, ang)
            node_id = ("arc", ai, k)
            _register_layer_node(node_id, arc.layer, pt, half_w, ("arc", ai))
            if prev_node is not None:
                sub_len = total_arc_len * (f_val - prev_f)
                graph.add_edge(prev_node, node_id, weight=sub_len)
            prev_node = node_id
            prev_f = f_val

    # 3. Vias (vertical Z edges between spanned layers)
    for vi, via in enumerate(vias):
        v_pos = Point2D(x=via.x, y=via.y)
        ordered_layers = via_layers_list[vi]
        prev_via_node: Any = None
        prev_layer: int | None = None
        for lid in ordered_layers:
            node_id = ("via", vi, lid)
            _register_layer_node(node_id, lid, v_pos, via.diameter * 0.5, ("via", vi))
            if prev_via_node is not None and prev_layer is not None:
                dz = (
                    _via_span_z_mm(board, prev_layer, lid, thickness)
                    if include_via_z
                    else 0.0
                )
                graph.add_edge(prev_via_node, node_id, weight=dz)
            prev_via_node = node_id
            prev_layer = lid

    # 4. Same-layer centerline junctions (exact touches <= _CONN_TOL_MM) and via touches
    for lid, nodes in layer_point_nodes.items():
        n_nodes = len(nodes)
        for i in range(n_nodes):
            nid_a, pos_a, rad_a, key_a = nodes[i]
            for j in range(i + 1, n_nodes):
                nid_b, pos_b, rad_b, key_b = nodes[j]
                if key_a == key_b:
                    continue
                dist = distance_point_to_point(pos_a, pos_b)
                if dist <= _CONN_TOL_MM:
                    graph.add_edge(nid_a, nid_b, weight=0.0)
                elif key_a[0] == "via" and dist <= rad_a + _CONN_TOL_MM:
                    graph.add_edge(nid_a, nid_b, weight=0.0)
                elif key_b[0] == "via" and dist <= rad_b + _CONN_TOL_MM:
                    graph.add_edge(nid_a, nid_b, weight=0.0)

    # 5. Pads connected to touching copper on their active copper layers
    pad_nodes: list[Any] = []
    for pi, pad in enumerate(pads):
        p_node = ("pad", pi)
        graph.add_node(p_node, pos=pad["pos"])
        pad_nodes.append(p_node)
        for lid in pad["layers"]:
            candidates = layer_point_nodes.get(lid, [])
            # First connect centerline nodes strictly inside/on pad shape
            by_prim: dict[tuple[str, int], tuple[Any, float]] = {}
            for nid, pos, rad, prim_key in candidates:
                d_center = distance_point_to_shape(pos, pad["shape"])
                if d_center <= _CONN_TOL_MM:
                    graph.add_edge(p_node, nid, weight=0.0)
                elif d_center <= rad + _CONN_TOL_MM:
                    best = by_prim.get(prim_key)
                    if best is None or d_center < best[1]:
                        by_prim[prim_key] = (nid, d_center)
            for nid, _ in by_prim.values():
                if not graph.has_edge(p_node, nid):
                    graph.add_edge(p_node, nid, weight=0.0)

    # 6. Copper pours bridging primitives on the same layer
    for pour in pours:
        pour_shape = ("polygon", pour.points)
        touching: list[tuple[Any, Point2D]] = []
        for nid, pos, rad, _ in layer_point_nodes.get(pour.layer, []):
            if distance_point_to_shape(pos, pour_shape) <= rad + _CONN_TOL_MM:
                touching.append((nid, pos))
        for pi, pad in enumerate(pads):
            if pour.layer in pad["layers"]:
                if distance_between_shapes(pad["shape"], pour_shape) <= _CONN_TOL_MM:
                    touching.append((("pad", pi), pad["pos"]))
        for i in range(len(touching)):
            for j in range(i + 1, len(touching)):
                u_id, u_pos = touching[i]
                v_id, v_pos = touching[j]
                if not graph.has_edge(u_id, v_id):
                    graph.add_edge(u_id, v_id, weight=distance_point_to_point(u_pos, v_pos))

    # 7. Fallback bridge only between distinct connected components whose copper overlaps
    for lid, nodes in layer_point_nodes.items():
        n_nodes = len(nodes)
        for i in range(n_nodes):
            nid_a, pos_a, rad_a, key_a = nodes[i]
            for j in range(i + 1, n_nodes):
                nid_b, pos_b, rad_b, key_b = nodes[j]
                if key_a == key_b:
                    continue
                dist = distance_point_to_point(pos_a, pos_b)
                if dist <= rad_a + rad_b + _CONN_TOL_MM and not nx.has_path(graph, nid_a, nid_b):
                    graph.add_edge(nid_a, nid_b, weight=dist)

    # Compute longest shortest-path length over pad pairs (or terminal/all nodes if < 2 pads)
    longest_mm = 0.0
    best_pair: tuple[Any, Any] | None = None

    if len(pad_nodes) >= 2:
        for i, src in enumerate(pad_nodes):
            lengths = nx.single_source_dijkstra_path_length(graph, src, weight="weight")
            for dst in pad_nodes[i + 1 :]:
                dist_val = lengths.get(dst)
                if dist_val is not None and dist_val > longest_mm:
                    longest_mm = float(dist_val)
                    best_pair = (src, dst)

    if best_pair is None and len(pad_nodes) < 2 and graph.number_of_nodes() >= 2:
        for comp in nx.connected_components(graph):
            if len(comp) < 2:
                continue
            sub = graph.subgraph(comp)
            leaves = [n for n in comp if sub.degree(n) == 1]
            endpoints = leaves if len(leaves) >= 2 else list(comp)
            for i, src in enumerate(endpoints):
                lengths = nx.single_source_dijkstra_path_length(sub, src, weight="weight")
                for dst in endpoints[i + 1 :]:
                    dist_val = lengths.get(dst)
                    if dist_val is not None and dist_val > longest_mm:
                        longest_mm = float(dist_val)
                        best_pair = (src, dst)

    longest_path_track_uuids: set[str] = set()
    if best_pair is not None:
        path_nodes = nx.shortest_path(graph, best_pair[0], best_pair[1], weight="weight")
        for idx in range(len(path_nodes) - 1):
            edge_data = graph.get_edge_data(path_nodes[idx], path_nodes[idx + 1]) or {}
            tuuid = edge_data.get("track_uuid")
            if isinstance(tuuid, str):
                longest_path_track_uuids.add(tuuid)

    result = NetLengthResult(
        net_name=net_name,
        total_copper_mm=total_copper,
        longest_path_mm=longest_mm,
        track_count=len(tracks),
        arc_count=len(arcs),
        via_count=len(vias),
        via_z_mm=via_z_total,
        layer_lengths_mm=layer_lengths,
    )
    return result, longest_path_track_uuids


def _effective_net_length(res: NetLengthResult) -> float:
    return res.longest_path_mm if res.longest_path_mm > _EPS else res.total_copper_mm


# ---------------------------------------------------------------------------
# Public API 1: measure_net_length
# ---------------------------------------------------------------------------


def measure_net_length(
    board: PCB_Document,
    net_name: str,
    *,
    include_via_z: bool = True,
    board_thickness_mm: float = 1.6,
) -> NetLengthResult:
    """Measure exact Euclidean track, circular arc, spanning via Z, and longest pad-to-pad path length."""
    result, _ = _measure_net_length_internal(
        board,
        net_name,
        include_via_z=include_via_z,
        board_thickness_mm=board_thickness_mm,
    )
    return result


# ---------------------------------------------------------------------------
# Public API 2: estimate_diff_impedance
# ---------------------------------------------------------------------------


def estimate_diff_impedance(
    trace_width_mm: float,
    gap_mm: float,
    dielectric_h_mm: float = 0.20,
    dielectric_er: float = 4.2,
    copper_thickness_mm: float = 0.035,
) -> float:
    """Estimate edge-coupled microstrip differential impedance Z_diff (Ohms).

    Uses Hammerstad-Jensen microstrip Z0 with finite copper thickness correction
    and coupled-line relation Z_diff = 2 * Z0 * (1 - 0.48 * exp(-0.96 * gap / h)).
    """
    w = require_positive(trace_width_mm, "trace_width_mm")
    s = require_positive(gap_mm, "gap_mm")
    h = require_positive(dielectric_h_mm, "dielectric_h_mm")
    er = require_positive(dielectric_er, "dielectric_er")
    if er < 1.0:
        raise ValidationError(f"dielectric_er must be >= 1.0, got {er}")
    t = require_non_negative(copper_thickness_mm, "copper_thickness_mm")

    u = w / h
    if t > 0.0:
        th = t / h
        coth_arg = math.sqrt(6.517 * u)
        coth_val = 1.0 / math.tanh(coth_arg) if coth_arg < 50.0 else 1.0
        delta_u1 = (th / math.pi) * math.log(1.0 + (4.0 * math.e) / (th * coth_val * coth_val))
        delta_ur = 0.5 * (1.0 + 1.0 / math.cosh(math.sqrt(er - 1.0))) * delta_u1
        u_eff = u + delta_ur
    else:
        u_eff = u

    a_u = (
        1.0
        + (1.0 / 49.0) * math.log((u_eff**4 + (u_eff / 52.0) ** 2) / (u_eff**4 + 0.432))
        + (1.0 / 18.7) * math.log(1.0 + (u_eff / 18.1) ** 3)
    )
    b_er = 0.564 * ((er - 0.9) / (er + 3.0)) ** 0.053
    eps_eff = 0.5 * (er + 1.0) + 0.5 * (er - 1.0) * (1.0 + 10.0 / u_eff) ** (-a_u * b_er)

    f_u = 6.0 + (2.0 * math.pi - 6.0) * math.exp(-((30.666 / u_eff) ** 0.7528))
    z0_air = _ETA0_OVER_2PI * math.log(f_u / u_eff + math.sqrt(1.0 + (2.0 / u_eff) ** 2))
    z0 = z0_air / math.sqrt(eps_eff)

    coupling = 1.0 - 0.48 * math.exp(-0.96 * (s / h))
    return float(2.0 * z0 * coupling)


# ---------------------------------------------------------------------------
# Public API 3: check_diff_pairs
# ---------------------------------------------------------------------------


def _collect_net_segments(
    board: PCB_Document,
    net_name: str,
) -> list[tuple[Point2D, Point2D, int, float, float, float, float]]:
    """Return list of (a, b, layer, width, length, ux, uy) copper sub-segments for net_name."""
    segs: list[tuple[Point2D, Point2D, int, float, float, float, float]] = []
    for prim in board.list_primitives():
        if isinstance(prim, PCB_PrimitiveLine):
            if prim.net_name == net_name and board.layer_stack.is_copper_layer(prim.layer):
                seg_len = distance_point_to_point(prim.start, prim.end)
                if seg_len > _EPS:
                    ux = (prim.end.x - prim.start.x) / seg_len
                    uy = (prim.end.y - prim.start.y) / seg_len
                    segs.append((prim.start, prim.end, prim.layer, prim.width, seg_len, ux, uy))
        elif isinstance(prim, PCB_PrimitiveArc):
            if prim.net_name == net_name and board.layer_stack.is_copper_layer(prim.layer):
                pts = arc_to_polyline(
                    prim.center, prim.radius, prim.start_angle, prim.end_angle, segments=24
                )
                for idx in range(len(pts) - 1):
                    seg_len = distance_point_to_point(pts[idx], pts[idx + 1])
                    if seg_len > _EPS:
                        ux = (pts[idx + 1].x - pts[idx].x) / seg_len
                        uy = (pts[idx + 1].y - pts[idx].y) / seg_len
                        segs.append((pts[idx], pts[idx + 1], prim.layer, prim.width, seg_len, ux, uy))
    return segs


def _measure_parallel_coupling(
    segs_a: list[tuple[Point2D, Point2D, int, float, float, float, float]],
    segs_b: list[tuple[Point2D, Point2D, int, float, float, float, float]],
    target_gap_mm: float,
    gap_tolerance_mm: float,
) -> tuple[float | None, float | None, float, float | None, float | None, int | None]:
    """Sample parallel coupling between two segment sets.

    Returns (min_gap, max_gap, coupled_ratio, weighted_mean_gap, weighted_mean_width, dominant_layer).
    """
    low_gap = max(0.0, target_gap_mm - gap_tolerance_mm)
    high_gap = target_gap_mm + gap_tolerance_mm

    min_gap: float | None = None
    max_gap: float | None = None
    total_len = 0.0
    in_spec_len = 0.0
    matched_len = 0.0
    gap_weighted_sum = 0.0
    width_weighted_sum = 0.0
    layer_weights: dict[int, float] = {}

    for src_segs, dst_segs in ((segs_a, segs_b), (segs_b, segs_a)):
        for a1, a2, layer_a, w_a, len_a, uax, uay in src_segs:
            total_len += len_a
            n_samples = max(3, int(math.ceil(len_a / 0.25)))
            ds = len_a / n_samples
            same_layer_dst = [s for s in dst_segs if s[2] == layer_a]
            if not same_layer_dst:
                continue
            for k in range(n_samples):
                frac = (k + 0.5) / n_samples
                px = a1.x + frac * (a2.x - a1.x)
                py = a1.y + frac * (a2.y - a1.y)
                best_gap: float | None = None
                best_w_pair = w_a
                for b1, b2, _, w_b, len_b, ubx, uby in same_layer_dst:
                    if abs(uax * ubx + uay * uby) < _PARALLEL_COS_THRESHOLD:
                        continue
                    proj = ((px - b1.x) * ubx + (py - b1.y) * uby) / len_b
                    if proj < -1e-6 or proj > 1.0 + 1e-6:
                        continue
                    proj_clamped = max(0.0, min(1.0, proj))
                    qx = b1.x + proj_clamped * (b2.x - b1.x)
                    qy = b1.y + proj_clamped * (b2.y - b1.y)
                    center_dist = math.hypot(px - qx, py - qy)
                    edge_gap = max(0.0, center_dist - 0.5 * (w_a + w_b))
                    if best_gap is None or edge_gap < best_gap:
                        best_gap = edge_gap
                        best_w_pair = 0.5 * (w_a + w_b)

                if best_gap is not None:
                    if min_gap is None or best_gap < min_gap:
                        min_gap = best_gap
                    if max_gap is None or best_gap > max_gap:
                        max_gap = best_gap
                    matched_len += ds
                    gap_weighted_sum += best_gap * ds
                    width_weighted_sum += best_w_pair * ds
                    layer_weights[layer_a] = layer_weights.get(layer_a, 0.0) + ds
                    if low_gap - _EPS <= best_gap <= high_gap + _EPS:
                        in_spec_len += ds

    coupled_ratio = min(1.0, in_spec_len / total_len) if total_len > _EPS else 0.0
    mean_gap = (gap_weighted_sum / matched_len) if matched_len > _EPS else None
    mean_width = (width_weighted_sum / matched_len) if matched_len > _EPS else None
    dominant_layer = (
        max(layer_weights.items(), key=lambda item: item[1])[0] if layer_weights else None
    )
    return min_gap, max_gap, coupled_ratio, mean_gap, mean_width, dominant_layer


def check_diff_pairs(
    board: PCB_Document,
    pairs: Sequence[DiffPairSpec],
    *,
    board_thickness_mm: float = 1.6,
) -> LengthCheckReport:
    """Verify differential pair skew (DIFF001), coupling gap (DIFF002), routing (DIFF003), and Z_diff (DIFF004)."""
    _validate_board(board)
    thickness = require_positive(board_thickness_mm, "board_thickness_mm")

    net_lengths: dict[str, NetLengthResult] = {}
    diff_results: list[DiffPairResult] = []
    violations: list[LengthTuningViolation] = []

    for spec in pairs:
        if not isinstance(spec, DiffPairSpec):
            raise ValidationError("Each pair specification must be a DiffPairSpec instance")

        for net in (spec.positive_net, spec.negative_net):
            if net not in net_lengths:
                net_lengths[net] = measure_net_length(
                    board,
                    net,
                    include_via_z=True,
                    board_thickness_mm=thickness,
                )

        pos_res = net_lengths[spec.positive_net]
        neg_res = net_lengths[spec.negative_net]
        pos_len = _effective_net_length(pos_res)
        neg_len = _effective_net_length(neg_res)
        skew = abs(pos_len - neg_len)

        pair_errors = 0

        # DIFF003: Unrouted net in differential pair
        missing_nets: list[str] = []
        if pos_res.total_copper_mm <= _EPS:
            missing_nets.append(spec.positive_net)
        if neg_res.total_copper_mm <= _EPS:
            missing_nets.append(spec.negative_net)

        if missing_nets:
            pair_errors += 1
            violations.append(
                LengthTuningViolation(
                    code="DIFF003",
                    severity="ERROR",
                    group_name=spec.name,
                    nets=missing_nets,
                    message=(
                        f"Differential pair {spec.name!r} has unrouted net(s): "
                        f"{', '.join(missing_nets)}"
                    ),
                    measured_mm=0.0,
                    limit_mm=spec.target_gap_mm,
                )
            )
            diff_results.append(
                DiffPairResult(
                    name=spec.name,
                    positive_net=spec.positive_net,
                    negative_net=spec.negative_net,
                    positive_length_mm=pos_len,
                    negative_length_mm=neg_len,
                    skew_mm=skew,
                    min_gap_mm=None,
                    max_gap_mm=None,
                    coupled_ratio=0.0,
                    estimated_zdiff_ohm=None,
                    passed=False,
                )
            )
            continue

        # DIFF001: Length skew exceeded
        if skew > spec.max_skew_mm + _EPS:
            pair_errors += 1
            violations.append(
                LengthTuningViolation(
                    code="DIFF001",
                    severity="ERROR",
                    group_name=spec.name,
                    nets=[spec.positive_net, spec.negative_net],
                    message=(
                        f"Differential pair {spec.name!r} skew {skew:.3f} mm exceeds "
                        f"limit {spec.max_skew_mm:.3f} mm "
                        f"({spec.positive_net}={pos_len:.3f} mm, {spec.negative_net}={neg_len:.3f} mm)"
                    ),
                    measured_mm=skew,
                    limit_mm=spec.max_skew_mm,
                )
            )

        # DIFF002: Parallel coupling gap check
        pos_segs = _collect_net_segments(board, spec.positive_net)
        neg_segs = _collect_net_segments(board, spec.negative_net)
        min_gap, max_gap, coupled_ratio, mean_gap, mean_width, dom_layer = _measure_parallel_coupling(
            pos_segs,
            neg_segs,
            spec.target_gap_mm,
            spec.gap_tolerance_mm,
        )

        low_limit = max(0.0, spec.target_gap_mm - spec.gap_tolerance_mm)
        high_limit = spec.target_gap_mm + spec.gap_tolerance_mm
        if min_gap is None or max_gap is None:
            pair_errors += 1
            violations.append(
                LengthTuningViolation(
                    code="DIFF002",
                    severity="ERROR",
                    group_name=spec.name,
                    nets=[spec.positive_net, spec.negative_net],
                    message=(
                        f"Differential pair {spec.name!r} has no parallel-coupled copper segments "
                        f"(target gap {spec.target_gap_mm:.3f} +/- {spec.gap_tolerance_mm:.3f} mm)"
                    ),
                    measured_mm=0.0,
                    limit_mm=spec.target_gap_mm,
                )
            )
        else:
            if min_gap < low_limit - _EPS:
                pair_errors += 1
                violations.append(
                    LengthTuningViolation(
                        code="DIFF002",
                        severity="ERROR",
                        group_name=spec.name,
                        nets=[spec.positive_net, spec.negative_net],
                        message=(
                            f"Differential pair {spec.name!r} minimum gap {min_gap:.3f} mm is "
                            f"below minimum {low_limit:.3f} mm"
                        ),
                        measured_mm=min_gap,
                        limit_mm=low_limit,
                    )
                )
            if max_gap > high_limit + _EPS:
                pair_errors += 1
                violations.append(
                    LengthTuningViolation(
                        code="DIFF002",
                        severity="ERROR",
                        group_name=spec.name,
                        nets=[spec.positive_net, spec.negative_net],
                        message=(
                            f"Differential pair {spec.name!r} maximum gap {max_gap:.3f} mm "
                            f"exceeds maximum {high_limit:.3f} mm"
                        ),
                        measured_mm=max_gap,
                        limit_mm=high_limit,
                    )
                )

        # DIFF004: Differential impedance estimation and >20% warning
        estimated_zdiff: float | None = None
        if mean_gap is not None and mean_gap > _EPS and mean_width is not None and mean_width > _EPS:
            copper_t = 0.035
            if dom_layer is not None and board.layer_stack.is_copper_layer(dom_layer):
                copper_t = board.layer_stack.get_layer(dom_layer).thickness_mm
            estimated_zdiff = estimate_diff_impedance(
                trace_width_mm=mean_width,
                gap_mm=mean_gap,
                dielectric_h_mm=spec.dielectric_h_mm,
                dielectric_er=spec.dielectric_er,
                copper_thickness_mm=copper_t,
            )
            rel_err = abs(estimated_zdiff - spec.target_impedance_ohm) / spec.target_impedance_ohm
            if rel_err > 0.20 + _EPS:
                violations.append(
                    LengthTuningViolation(
                        code="DIFF004",
                        severity="WARNING",
                        group_name=spec.name,
                        nets=[spec.positive_net, spec.negative_net],
                        message=(
                            f"Differential pair {spec.name!r} estimated Z_diff {estimated_zdiff:.1f} Ohm "
                            f"deviates by {rel_err * 100.0:.1f}% from target {spec.target_impedance_ohm:.1f} Ohm"
                        ),
                        measured_mm=estimated_zdiff,
                        limit_mm=spec.target_impedance_ohm,
                    )
                )

        diff_results.append(
            DiffPairResult(
                name=spec.name,
                positive_net=spec.positive_net,
                negative_net=spec.negative_net,
                positive_length_mm=pos_len,
                negative_length_mm=neg_len,
                skew_mm=skew,
                min_gap_mm=min_gap,
                max_gap_mm=max_gap,
                coupled_ratio=coupled_ratio,
                estimated_zdiff_ohm=estimated_zdiff,
                passed=(pair_errors == 0),
            )
        )

    has_errors = any(v.severity == "ERROR" for v in violations)
    return LengthCheckReport(
        passed=not has_errors,
        net_lengths=net_lengths,
        diff_pairs=diff_results,
        violations=violations,
    )


# ---------------------------------------------------------------------------
# Public API 4: check_matched_lengths
# ---------------------------------------------------------------------------


def check_matched_lengths(
    board: PCB_Document,
    groups: Sequence[LengthMatchGroup],
    *,
    board_thickness_mm: float = 1.6,
) -> LengthCheckReport:
    """Verify matched-length bus groups (LEN001 length mismatch, LEN002 unrouted net)."""
    _validate_board(board)
    thickness = require_positive(board_thickness_mm, "board_thickness_mm")

    net_lengths: dict[str, NetLengthResult] = {}
    violations: list[LengthTuningViolation] = []

    for group in groups:
        if not isinstance(group, LengthMatchGroup):
            raise ValidationError("Each group specification must be a LengthMatchGroup instance")

        routed_lengths: dict[str, float] = {}
        for net in group.nets:
            if net not in net_lengths:
                net_lengths[net] = measure_net_length(
                    board,
                    net,
                    include_via_z=True,
                    board_thickness_mm=thickness,
                )
            res = net_lengths[net]
            if res.total_copper_mm <= _EPS:
                violations.append(
                    LengthTuningViolation(
                        code="LEN002",
                        severity="ERROR",
                        group_name=group.name,
                        nets=[net],
                        message=f"Matched-length group {group.name!r} contains unrouted net {net!r}",
                        measured_mm=0.0,
                        limit_mm=group.target_length_mm if group.target_length_mm is not None else 0.0,
                    )
                )
            else:
                routed_lengths[net] = _effective_net_length(res)

        if not routed_lengths:
            continue

        if group.target_length_mm is not None:
            target = group.target_length_mm
            for net, length in routed_lengths.items():
                err = abs(length - target)
                if err > group.tolerance_mm + _EPS:
                    violations.append(
                        LengthTuningViolation(
                            code="LEN001",
                            severity="ERROR",
                            group_name=group.name,
                            nets=[net],
                            message=(
                                f"Net {net!r} length {length:.3f} mm in group {group.name!r} "
                                f"differs from target {target:.3f} mm by {err:.3f} mm "
                                f"(limit {group.tolerance_mm:.3f} mm)"
                            ),
                            measured_mm=err,
                            limit_mm=group.tolerance_mm,
                        )
                    )
        elif len(routed_lengths) >= 2:
            min_net, min_len = min(routed_lengths.items(), key=lambda kv: kv[1])
            max_net, max_len = max(routed_lengths.items(), key=lambda kv: kv[1])
            spread = max_len - min_len
            if spread > group.tolerance_mm + _EPS:
                violations.append(
                    LengthTuningViolation(
                        code="LEN001",
                        severity="ERROR",
                        group_name=group.name,
                        nets=list(routed_lengths.keys()),
                        message=(
                            f"Matched-length group {group.name!r} spread {spread:.3f} mm exceeds "
                            f"tolerance {group.tolerance_mm:.3f} mm "
                            f"(shortest {min_net}={min_len:.3f} mm, longest {max_net}={max_len:.3f} mm)"
                        ),
                        measured_mm=spread,
                        limit_mm=group.tolerance_mm,
                    )
                )

    has_errors = any(v.severity == "ERROR" for v in violations)
    return LengthCheckReport(
        passed=not has_errors,
        net_lengths=net_lengths,
        diff_pairs=[],
        violations=violations,
    )


# ---------------------------------------------------------------------------
# Public API 5: tune_net_length (serpentine / trombone meander generator)
# ---------------------------------------------------------------------------


def _wave_added_length(
    amplitude: float,
    half_pitch: float,
    corner_style: Literal["chamfer", "square"],
) -> float:
    if corner_style == "square":
        return 2.0 * amplitude
    chamfer = _CHAMFER_RATIO * min(half_pitch, amplitude)
    return 2.0 * amplitude - 4.0 * (2.0 - math.sqrt(2.0)) * chamfer


def _amplitude_for_wave_delta(
    delta_per_wave: float,
    half_pitch: float,
    corner_style: Literal["chamfer", "square"],
) -> float:
    """Invert _wave_added_length in exact closed form."""
    if delta_per_wave <= 0.0:
        return 0.0
    if corner_style == "square":
        return 0.5 * delta_per_wave
    k_factor = 4.0 * (2.0 - math.sqrt(2.0)) * _CHAMFER_RATIO
    threshold_delta = half_pitch * (2.0 - k_factor)
    if delta_per_wave <= threshold_delta:
        return delta_per_wave / (2.0 - k_factor)
    return 0.5 * (delta_per_wave + k_factor * half_pitch)


def _build_meander_polyline(
    start: Point2D,
    end: Point2D,
    t_window_start: float,
    n_waves: int,
    half_pitch: float,
    amplitude: float,
    side: int,
    corner_style: Literal["chamfer", "square"],
) -> tuple[list[Point2D], int, int]:
    """Generate exact meander polyline from start to end.

    Returns (points, first_wave_seg_idx, last_wave_seg_idx_exclusive) where segments
    [first_wave_seg_idx .. last_wave_seg_idx_exclusive - 1] are the meander wave segments.
    """
    seg_len = distance_point_to_point(start, end)
    ux = (end.x - start.x) / seg_len
    uy = (end.y - start.y) / seg_len
    nx_dir = -uy * float(side)
    ny_dir = ux * float(side)

    def _to_world(t_val: float, h_val: float) -> Point2D:
        return Point2D(
            x=start.x + t_val * ux + h_val * nx_dir,
            y=start.y + t_val * uy + h_val * ny_dir,
        )

    pts: list[Point2D] = [Point2D(x=start.x, y=start.y)]
    chamfer = _CHAMFER_RATIO * min(half_pitch, amplitude) if corner_style == "chamfer" else 0.0

    def _append_point(pt: Point2D) -> None:
        if distance_point_to_point(pts[-1], pt) > 1e-7:
            pts.append(pt)

    entry_t = t_window_start - chamfer
    if entry_t > 1e-7:
        _append_point(_to_world(entry_t, 0.0))
    wave_seg_start = len(pts) - 1

    for i in range(n_waves):
        x0 = t_window_start + 2.0 * i * half_pitch
        x1 = x0 + half_pitch
        if corner_style == "square":
            _append_point(_to_world(x0, 0.0))
            _append_point(_to_world(x0, amplitude))
            _append_point(_to_world(x1, amplitude))
            _append_point(_to_world(x1, 0.0))
        else:
            _append_point(_to_world(x0 - chamfer, 0.0))
            _append_point(_to_world(x0, chamfer))
            _append_point(_to_world(x0, amplitude - chamfer))
            _append_point(_to_world(x0 + chamfer, amplitude))
            _append_point(_to_world(x1 - chamfer, amplitude))
            _append_point(_to_world(x1, amplitude - chamfer))
            _append_point(_to_world(x1, chamfer))
            _append_point(_to_world(x1 + chamfer, 0.0))

    wave_seg_end = len(pts) - 1
    _append_point(Point2D(x=end.x, y=end.y))
    return pts, wave_seg_start, wave_seg_end


def _collect_layer_obstacles(
    board: PCB_Document,
    layer: int,
    net_name: str,
    exclude_track_uuid: str,
) -> tuple[
    list[tuple[Any, ...]],
    list[tuple[Any, ...]],
    list[tuple[Any, ...]],
    list[tuple[Any, ...]],
    list[Point2D] | None,
]:
    """Collect (foreign_copper_and_holes, cutout_polygons, keepout_polygons, same_net_other_shapes, outline_ring)."""
    foreign_shapes: list[tuple[Any, ...]] = []
    cutout_shapes: list[tuple[Any, ...]] = []
    keepout_shapes: list[tuple[Any, ...]] = []
    same_net_shapes: list[tuple[Any, ...]] = []
    all_copper_layers = set(board.layer_stack.active_copper_layer_ids())

    for prim in board.list_primitives():
        if isinstance(prim, PCB_PrimitiveComponent):
            for pad in prim.pads:
                w_pos = prim.world_pad_position(pad.pad_number)
                w_rot = prim.world_pad_rotation(pad)
                pad_shape = pad_to_shape(pad, center=w_pos, rotation_deg=w_rot)
                if pad.pad_type == PadType.NPTH:
                    if pad.drill_diameter > 0.0:
                        foreign_shapes.append(("circle", w_pos, pad.drill_diameter * 0.5))
                    continue
                layers = board._pad_copper_layers(pad)
                if layer in layers:
                    if pad.net_name == net_name:
                        same_net_shapes.append(pad_shape)
                    else:
                        foreign_shapes.append(pad_shape)
                if pad.drill_diameter > 0.0 and pad.net_name != net_name:
                    foreign_shapes.append(("circle", w_pos, pad.drill_diameter * 0.5))

        elif isinstance(prim, PCB_PrimitivePad):
            pos = Point2D(x=prim.x, y=prim.y)
            pad_shape = pad_to_shape(prim, center=pos, rotation_deg=prim.rotation)
            if prim.pad_type == PadType.NPTH:
                if prim.drill_diameter > 0.0:
                    foreign_shapes.append(("circle", pos, prim.drill_diameter * 0.5))
                continue
            layers = board._pad_copper_layers(prim)
            if layer in layers:
                if prim.net_name == net_name:
                    same_net_shapes.append(pad_shape)
                else:
                    foreign_shapes.append(pad_shape)
            if prim.drill_diameter > 0.0 and prim.net_name != net_name:
                foreign_shapes.append(("circle", pos, prim.drill_diameter * 0.5))

        elif isinstance(prim, PCB_PrimitiveLine):
            if prim.uuid == exclude_track_uuid or prim.layer != layer:
                continue
            shape = ("capsule", prim.start, prim.end, prim.width * 0.5)
            if prim.net_name == net_name:
                same_net_shapes.append(shape)
            else:
                foreign_shapes.append(shape)

        elif isinstance(prim, PCB_PrimitiveArc):
            if prim.layer != layer:
                continue
            pts = arc_to_polyline(
                prim.center, prim.radius, prim.start_angle, prim.end_angle, segments=16
            )
            shape = ("polyline", pts, prim.width * 0.5)
            if prim.net_name == net_name:
                same_net_shapes.append(shape)
            else:
                foreign_shapes.append(shape)

        elif isinstance(prim, PCB_PrimitiveVia):
            pos = Point2D(x=prim.x, y=prim.y)
            via_layers = board.layer_stack.copper_layers_between(prim.start_layer, prim.end_layer)
            if layer in via_layers:
                shape = ("circle", pos, prim.diameter * 0.5)
                if prim.net_name == net_name:
                    same_net_shapes.append(shape)
                else:
                    foreign_shapes.append(shape)
            elif prim.net_name != net_name:
                foreign_shapes.append(("circle", pos, prim.drill_diameter * 0.5))

        elif isinstance(prim, PCB_PrimitivePour):
            if prim.layer == layer and prim.net_name != net_name:
                foreign_shapes.append(("polygon", prim.points))

        elif isinstance(prim, PCB_PrimitiveHole):
            foreign_shapes.append(("circle", Point2D(x=prim.x, y=prim.y), prim.diameter * 0.5))

        elif isinstance(prim, PCB_PrimitiveRegion):
            if prim.region_type == "CUTOUT":
                # Board cutouts penetrate all copper layers regardless of region layer (e.g. BOARD_OUTLINE)
                cutout_shapes.append(("polygon", prim.points))
            elif prim.region_type == "KEEPOUT":
                if prim.layer in (int(PCB_LayerId.KEEPOUT), int(PCB_LayerId.MULTI_LAYER)):
                    ko_layers = all_copper_layers
                elif board.layer_stack.is_copper_layer(prim.layer):
                    ko_layers = {prim.layer}
                else:
                    ko_layers = set()
                if layer in ko_layers:
                    keepout_shapes.append(("polygon", prim.points))

    outline = board.get_board_outline()
    outline_ring: list[Point2D] | None = None
    if (
        len(outline) >= 4
        and is_closed_polygon(outline, tol=1e-4)
        and polygon_is_simple(outline[:-1])
        and polygon_area(outline[:-1]) > 0.0
    ):
        outline_ring = outline[:-1]

    return foreign_shapes, cutout_shapes, keepout_shapes, same_net_shapes, outline_ring


def _validate_meander_polyline(
    pts: list[Point2D],
    wave_seg_start: int,
    wave_seg_end: int,
    width: float,
    foreign_shapes_with_req: list[tuple[tuple[Any, ...], float]],
    keepout_shapes: list[tuple[Any, ...]],
    same_net_shapes: list[tuple[Any, ...]],
    outline_ring: list[Point2D] | None,
    clearance_mm: float,
    edge_clearance_mm: float,
) -> bool:
    """Return True if all meander wave segments clear outline, foreign obstacles, keepouts, and same-net copper."""
    half_w = width * 0.5
    for idx in range(wave_seg_start, wave_seg_end):
        seg_a = pts[idx]
        seg_b = pts[idx + 1]
        seg_shape = ("capsule", seg_a, seg_b, half_w)

        if outline_ring is not None:
            inside, edge_d = _shape_edge_clearance_to_outline(seg_shape, outline_ring)
            if (not inside) or edge_d < edge_clearance_mm - _EPS:
                return False

        for obs, req_clear in foreign_shapes_with_req:
            if distance_between_shapes(seg_shape, obs) < req_clear - 1e-6:
                return False

        for ko in keepout_shapes:
            if distance_between_shapes(seg_shape, ko) <= 1e-6:
                return False

        for same_obs in same_net_shapes:
            if distance_between_shapes(seg_shape, same_obs) < clearance_mm - _EPS:
                return False

    return True


def _compute_usable_t_bounds(
    track: PCB_PrimitiveLine,
    same_net_shapes: list[tuple[Any, ...]],
    half_pitch: float,
    clearance_mm: float,
) -> tuple[float, float]:
    """Compute [t_min, t_max] along track clear of pads/vias/other tracks at its endpoints."""
    seg_len = distance_point_to_point(track.start, track.end)
    base_margin = min(track.width + clearance_mm, 0.15 * seg_len)
    base_margin = max(base_margin, _CHAMFER_RATIO * half_pitch + 0.05)

    t_min = base_margin
    t_max = seg_len - base_margin
    half_w = track.width * 0.5
    ux = (track.end.x - track.start.x) / seg_len
    uy = (track.end.y - track.start.y) / seg_len

    # Push t_min / t_max past any same-net primitive touching the endpoints
    for obs in same_net_shapes:
        if distance_point_to_shape(track.start, obs) <= half_w + clearance_mm + _CONN_TOL_MM:
            # Sample outward along track to find first clear t
            step = 0.1
            probe = t_min
            while probe < seg_len * 0.5:
                pt = Point2D(x=track.start.x + probe * ux, y=track.start.y + probe * uy)
                if distance_point_to_shape(pt, obs) >= half_w + clearance_mm:
                    break
                probe += step
            t_min = max(t_min, probe)

        if distance_point_to_shape(track.end, obs) <= half_w + clearance_mm + _CONN_TOL_MM:
            step = 0.1
            probe = seg_len - t_max
            while probe < seg_len * 0.5:
                pt = Point2D(x=track.end.x - probe * ux, y=track.end.y - probe * uy)
                if distance_point_to_shape(pt, obs) >= half_w + clearance_mm:
                    break
                probe += step
            t_max = min(t_max, seg_len - probe)

    return t_min, t_max


def _window_start_positions(t_min: float, t_max: float, span: float, step: float) -> list[float]:
    """Return candidate window start coordinates (centered first, then shifted across [t_min, t_max - span])."""
    slack = t_max - t_min - span
    if slack < -_EPS:
        return []
    if slack <= 1e-6:
        return [t_min]

    center = t_min + 0.5 * slack
    positions = [center]
    stride = max(step, slack / 8.0)
    k = 1
    while True:
        added = False
        right = center + k * stride
        left = center - k * stride
        if right <= t_min + slack + 1e-9:
            positions.append(min(right, t_min + slack))
            added = True
        if left >= t_min - 1e-9:
            positions.append(max(left, t_min))
            added = True
        if not added:
            break
        k += 1

    if t_min not in positions:
        positions.append(t_min)
    end_pos = t_min + slack
    if end_pos not in positions:
        positions.append(end_pos)
    return positions


def _find_best_meander_on_track(
    board: PCB_Document,
    track: PCB_PrimitiveLine,
    net_name: str,
    goal_delta: float,
    config: MeanderConfig,
) -> tuple[list[Point2D], int, float] | None:
    """Find best DRC-safe meander on track; returns (polyline, n_waves, added_mm) or None."""
    seg_len = distance_point_to_point(track.start, track.end)
    if seg_len <= _EPS:
        return None

    half_pitch = max(config.pitch_mm * 0.5, track.width + config.clearance_mm)
    foreign_shapes, cutout_shapes, keepout_shapes, same_net_shapes, outline_ring = (
        _collect_layer_obstacles(board, track.layer, net_name, track.uuid)
    )
    orig_track_shape = ("capsule", track.start, track.end, track.width * 0.5)
    foreign_shapes_with_req: list[tuple[tuple[Any, ...], float]] = []
    for obs in foreign_shapes:
        base_d = distance_between_shapes(orig_track_shape, obs)
        # Never worsen clearance to an already-close neighbor (e.g., tight diff pair),
        # while enforcing full config.clearance_mm for all other foreign obstacles.
        req_clear = min(config.clearance_mm, base_d) if base_d < config.clearance_mm else config.clearance_mm
        foreign_shapes_with_req.append((obs, req_clear))
    cutout_req = max(config.clearance_mm, config.edge_clearance_mm)
    for cutout in cutout_shapes:
        foreign_shapes_with_req.append((cutout, cutout_req))
    t_min, t_max = _compute_usable_t_bounds(track, same_net_shapes, half_pitch, config.clearance_mm)
    chamfer_pad = _CHAMFER_RATIO * half_pitch if config.corner_style == "chamfer" else 0.0
    usable_span = t_max - t_min - 2.0 * chamfer_pad
    if usable_span < half_pitch - _EPS:
        return None

    max_waves = int(math.floor(((usable_span / half_pitch) + 1.0) * 0.5 + 1e-9))
    if max_waves < 1:
        return None

    min_amp = max(0.05, 0.25 * track.width)

    # Phase 1: Try exact target solutions ordered by proximity to preferred config.amplitude_mm
    exact_candidates: list[tuple[float, int, float]] = []
    for n_waves in range(1, max_waves + 1):
        amp = _amplitude_for_wave_delta(goal_delta / n_waves, half_pitch, config.corner_style)
        if min_amp - _EPS <= amp <= config.max_amplitude_mm + _EPS:
            amp_clamped = max(min_amp, min(config.max_amplitude_mm, amp))
            exact_candidates.append((abs(amp_clamped - config.amplitude_mm), n_waves, amp_clamped))

    exact_candidates.sort(key=lambda item: (item[0], item[1]))

    for _, n_waves, amp in exact_candidates:
        wave_span = (2 * n_waves - 1) * half_pitch
        chamfer = _CHAMFER_RATIO * min(half_pitch, amp) if config.corner_style == "chamfer" else 0.0
        starts = _window_start_positions(
            t_min + chamfer,
            t_max - chamfer,
            wave_span,
            half_pitch,
        )
        for t_win_start in starts:
            for side in (1, -1):
                pts, ws, we = _build_meander_polyline(
                    track.start,
                    track.end,
                    t_win_start,
                    n_waves,
                    half_pitch,
                    amp,
                    side,
                    config.corner_style,
                )
                if _validate_meander_polyline(
                    pts,
                    ws,
                    we,
                    track.width,
                    foreign_shapes_with_req,
                    keepout_shapes,
                    same_net_shapes,
                    outline_ring,
                    config.clearance_mm,
                    config.edge_clearance_mm,
                ):
                    added = n_waves * _wave_added_length(amp, half_pitch, config.corner_style)
                    return pts, n_waves, added

    # Phase 2: Partial meander (maximize added length <= goal_delta via binary search on amplitude)
    best_partial: tuple[float, list[Point2D], int] | None = None
    for n_waves in range(max_waves, 0, -1):
        wave_span = (2 * n_waves - 1) * half_pitch
        amp_upper = min(
            config.max_amplitude_mm,
            _amplitude_for_wave_delta(goal_delta / n_waves, half_pitch, config.corner_style),
        )
        if amp_upper < min_amp:
            continue

        # Upper bound pruning: cannot beat existing best_partial even at amp_upper
        max_possible_add = n_waves * _wave_added_length(amp_upper, half_pitch, config.corner_style)
        if best_partial is not None and max_possible_add <= best_partial[0] + 1e-6:
            continue

        chamfer_max = (
            _CHAMFER_RATIO * min(half_pitch, amp_upper)
            if config.corner_style == "chamfer"
            else 0.0
        )
        starts = _window_start_positions(
            t_min + chamfer_max,
            t_max - chamfer_max,
            wave_span,
            half_pitch,
        )
        for side in (1, -1):
            for t_win_start in starts:
                # Quick check at min_amp first
                pts_lo, ws_lo, we_lo = _build_meander_polyline(
                    track.start,
                    track.end,
                    t_win_start,
                    n_waves,
                    half_pitch,
                    min_amp,
                    side,
                    config.corner_style,
                )
                if not _validate_meander_polyline(
                    pts_lo,
                    ws_lo,
                    we_lo,
                    track.width,
                    foreign_shapes_with_req,
                    keepout_shapes,
                    same_net_shapes,
                    outline_ring,
                    config.clearance_mm,
                    config.edge_clearance_mm,
                ):
                    continue

                # Check if full amp_upper works immediately
                pts_hi, ws_hi, we_hi = _build_meander_polyline(
                    track.start,
                    track.end,
                    t_win_start,
                    n_waves,
                    half_pitch,
                    amp_upper,
                    side,
                    config.corner_style,
                )
                if _validate_meander_polyline(
                    pts_hi,
                    ws_hi,
                    we_hi,
                    track.width,
                    foreign_shapes_with_req,
                    keepout_shapes,
                    same_net_shapes,
                    outline_ring,
                    config.clearance_mm,
                    config.edge_clearance_mm,
                ):
                    added = n_waves * _wave_added_length(amp_upper, half_pitch, config.corner_style)
                    if best_partial is None or added > best_partial[0]:
                        best_partial = (added, pts_hi, n_waves)
                    continue

                # Binary search max feasible amplitude in [min_amp, amp_upper]
                lo = min_amp
                hi = amp_upper
                best_pts = pts_lo
                for _ in range(16):
                    mid = 0.5 * (lo + hi)
                    pts_m, ws_m, we_m = _build_meander_polyline(
                        track.start,
                        track.end,
                        t_win_start,
                        n_waves,
                        half_pitch,
                        mid,
                        side,
                        config.corner_style,
                    )
                    if _validate_meander_polyline(
                        pts_m,
                        ws_m,
                        we_m,
                        track.width,
                        foreign_shapes_with_req,
                        keepout_shapes,
                        same_net_shapes,
                        outline_ring,
                        config.clearance_mm,
                        config.edge_clearance_mm,
                    ):
                        lo = mid
                        best_pts = pts_m
                    else:
                        hi = mid
                added = n_waves * _wave_added_length(lo, half_pitch, config.corner_style)
                if best_partial is None or added > best_partial[0]:
                    best_partial = (added, best_pts, n_waves)

    if best_partial is None:
        return None
    return best_partial[1], best_partial[2], best_partial[0]


def tune_net_length(
    board: PCB_Document,
    net_name: str,
    target_length_mm: float,
    config: MeanderConfig | None = None,
) -> TuneResult:
    """Lengthen an under-length PCB net via DRC-safe serpentine/trombone meanders."""
    _validate_board(board)
    require_non_empty_str(net_name, "net_name")
    target = require_positive(target_length_mm, "target_length_mm")
    cfg = config if config is not None else MeanderConfig()
    if not isinstance(cfg, MeanderConfig):
        raise ValidationError("config must be a MeanderConfig instance")

    before_res, longest_uuids = _measure_net_length_internal(board, net_name)
    before_mm = _effective_net_length(before_res)
    warnings: list[str] = []

    if before_res.track_count == 0 and before_res.total_copper_mm <= _EPS:
        warnings.append(f"Net {net_name!r} has no routed copper tracks to tune")
        return TuneResult(
            net_name=net_name,
            before_mm=before_mm,
            after_mm=before_mm,
            target_mm=target,
            delta_added_mm=0.0,
            achieved=False,
            meander_waves=0,
            tracks_replaced=0,
            tracks_created=0,
            warnings=warnings,
        )

    needed = target - before_mm
    if needed <= cfg.tolerance_mm + _EPS:
        if before_mm > target + cfg.tolerance_mm:
            warnings.append(
                f"Net {net_name!r} length ({before_mm:.3f} mm) already exceeds target "
                f"({target:.3f} mm) by {before_mm - target:.3f} mm; no tuning applied"
            )
        return TuneResult(
            net_name=net_name,
            before_mm=before_mm,
            after_mm=before_mm,
            target_mm=target,
            delta_added_mm=0.0,
            achieved=True,
            meander_waves=0,
            tracks_replaced=0,
            tracks_created=0,
            warnings=warnings,
        )

    # Candidate straight copper tracks on net_name (prioritize tracks on the longest path, then longest first)
    eligible_tracks: list[PCB_PrimitiveLine] = [
        prim
        for prim in board.list_primitives(kind="track", net_name=net_name)
        if isinstance(prim, PCB_PrimitiveLine)
        and board.layer_stack.is_copper_layer(prim.layer)
        and distance_point_to_point(prim.start, prim.end) > _EPS
    ]
    if not eligible_tracks:
        warnings.append(f"Net {net_name!r} has no eligible straight copper track segments")
        return TuneResult(
            net_name=net_name,
            before_mm=before_mm,
            after_mm=before_mm,
            target_mm=target,
            delta_added_mm=0.0,
            achieved=False,
            meander_waves=0,
            tracks_replaced=0,
            tracks_created=0,
            warnings=warnings,
        )

    eligible_tracks.sort(
        key=lambda tr: (
            1 if (not longest_uuids or tr.uuid in longest_uuids) else 0,
            distance_point_to_point(tr.start, tr.end),
        ),
        reverse=True,
    )

    drc_checker = PCB_DRC()
    total_waves = 0
    tracks_replaced = 0
    tracks_created = 0
    remaining = needed

    for track in eligible_tracks:
        if remaining <= cfg.tolerance_mm * 0.5:
            break
        # Verify track still exists on board
        if track.uuid not in board._primitives:
            continue

        plan = _find_best_meander_on_track(board, track, net_name, remaining, cfg)
        if plan is None:
            continue

        pts, n_waves, _ = plan
        # Replace original track with meander segments cleanly
        board.delete_primitive(track.uuid)
        created_uuids: list[str] = []
        for idx in range(len(pts) - 1):
            new_tr = board.create_track(
                pts[idx],
                pts[idx + 1],
                width=track.width,
                layer=track.layer,
                net_name=track.net_name,
            )
            created_uuids.append(new_tr.uuid)

        # Verify created meander segments introduce zero DRC errors
        drc_report = drc_checker.check(board)
        created_set = set(created_uuids)
        meander_drc_errors = [
            v
            for v in drc_report.violations
            if v.severity.value == "ERROR"
            and any(uid in created_set for uid in v.primitive_uuids)
        ]
        if meander_drc_errors:
            # Rollback cleanly
            for uid in created_uuids:
                board.delete_primitive(uid)
            board._register_primitive(track)
            warnings.append(
                f"Skipped meander on track {track.uuid[:8]} due to DRC violation: "
                f"{meander_drc_errors[0].message}"
            )
            continue

        total_waves += n_waves
        tracks_replaced += 1
        tracks_created += len(created_uuids)

        current_res = measure_net_length(board, net_name)
        current_mm = _effective_net_length(current_res)
        remaining = target - current_mm

    after_res = measure_net_length(board, net_name)
    after_mm = _effective_net_length(after_res)
    delta_added = after_mm - before_mm
    achieved = abs(after_mm - target) <= cfg.tolerance_mm + _EPS

    if not achieved:
        warnings.append(
            f"Net {net_name!r} tuned from {before_mm:.3f} mm to {after_mm:.3f} mm "
            f"(target {target:.3f} +/- {cfg.tolerance_mm:.3f} mm); insufficient unobstructed space"
        )

    return TuneResult(
        net_name=net_name,
        before_mm=before_mm,
        after_mm=after_mm,
        target_mm=target,
        delta_added_mm=delta_added,
        achieved=achieved,
        meander_waves=total_waves,
        tracks_replaced=tracks_replaced,
        tracks_created=tracks_created,
        warnings=warnings,
    )


__all__ = [
    "DiffPairResult",
    "DiffPairSpec",
    "LengthCheckReport",
    "LengthMatchGroup",
    "LengthTuningViolation",
    "MeanderConfig",
    "NetLengthResult",
    "TuneResult",
    "check_diff_pairs",
    "check_matched_lengths",
    "estimate_diff_impedance",
    "measure_net_length",
    "tune_net_length",
]
