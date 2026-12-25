"""Production-grade Deep Gerber/Excellon Inspection and Complex Board Prototype DFM Review."""

from __future__ import annotations

import csv
import io
import math
import re
import tempfile
from collections.abc import Sequence
from enum import Enum
from pathlib import Path
from typing import Any, Literal
import inspect

from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.errors import ExportError, ValidationError
from jlceda.core.geometry import (
    BBox,
    Point2D,
    distance_point_to_point,
    distance_point_to_segment,
    distance_segment_to_segment,
    is_closed_polygon,
    point_in_polygon,
    polygon_area,
    polygon_is_simple,
    rotate_point,
    segments_intersect,
)
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import require_non_negative, require_positive
from jlceda.lib.models import PadShape, PadType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb.dfm_verify import (
    _COPPER_GERBER_EXTENSIONS,
    _COORD_CMD_RE,
    _D_SELECT_RE,
    _EXCELLON_EXTENSIONS,
    _EXC_COORD_RE,
    _EXC_TOOL_DEF_RE,
    _EXC_TOOL_SEL_RE,
    _FS_RE,
    _GERBER_EXTENSIONS,
    _INCH_TO_MM,
    _LP_RE,
    _MO_RE,
    _ADD_RE,
    _BBoxAccumulator,
    _decode_excellon_coord,
    _decode_gerber_coord,
    _parse_aperture_min_size,
    _parse_finite_float_field,
    _sample_gerber_arc_points,
)
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.drc import DrcRules, PCB_DRC
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.pcb.pour_engine import (
    _circumscribed_capsule_polygon,
    _circumscribed_circle_polygon,
    clip_pour,
    polygon_difference,
)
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
    _rot_rect_vertices,
    distance_between_shapes,
    distance_polygon_to_polygon,
    pad_to_shape,
)

__all__ = [
    "FabTier",
    "FabCapabilityProfile",
    "DeepDfmRules",
    "DeepDfmIssue",
    "GerberGeometryLayer",
    "DrillLayerAnalysis",
    "PrototypeReviewSummary",
    "PrototypeReviewReport",
    "extract_gerber_geometry",
    "review_manufacturing_bundle",
    "review_board_dfm",
    "PCB_DfmReviewer",
    "format_prototype_review_markdown",
]

_EPS = 1e-9
_TOUCH_TOL_MM = 1e-4
_SPATIAL_CELL_MM = 2.0
_IP_RE = re.compile(r"^IP(POS|NEG)$")
_TF_FUNC_RE = re.compile(r"^TF\.FileFunction,(.+)$")
_BLIND_DRL_RE = re.compile(r"^drill_blind_(\d+)_(\d+)\.drl$", re.IGNORECASE)
_LEAD_ZERO_RE = re.compile(r"(?:LZ|TZ)", re.IGNORECASE)

_LAYER_ID_TO_EXT: dict[int, str] = {
    int(PCB_LayerId.TOP_LAYER): ".gtl",
    int(PCB_LayerId.BOTTOM_LAYER): ".gbl",
    int(PCB_LayerId.INNER_1): ".g1",
    int(PCB_LayerId.INNER_2): ".g2",
    int(PCB_LayerId.INNER_3): ".g3",
    int(PCB_LayerId.INNER_4): ".g4",
}

_EXT_TO_LAYER_ID: dict[str, int] = {v: k for k, v in _LAYER_ID_TO_EXT.items()}


class FabTier(str, Enum):
    """Commercial prototype fabrication capability tiers."""

    STANDARD = "standard"
    PRECISION = "precision"
    ADVANCED = "advanced"
    BEYOND_CAPABILITY = "beyond_capability"


class FabCapabilityProfile(JlcBaseModel):
    """Fabrication capability limits for commercial PCB prototype manufacturing."""

    name: str = "jlcpcb_standard"
    min_trace_width_mm: float = 0.127
    min_trace_space_mm: float = 0.127
    min_via_drill_mm: float = 0.30
    min_via_diameter_mm: float = 0.45
    min_annular_ring_mm: float = 0.075
    min_hole_to_hole_mm: float = 0.25
    min_npth_to_copper_mm: float = 0.25
    min_board_edge_clearance_mm: float = 0.30
    min_solder_mask_bridge_mm: float = 0.08
    min_silk_width_mm: float = 0.12
    min_silk_height_mm: float = 0.80
    min_component_courtyard_clearance_mm: float = 0.0
    min_component_edge_clearance_mm: float = 0.30
    max_drill_aspect_ratio: float = 10.0
    min_acute_angle_deg: float = 45.0
    min_copper_sliver_mm: float = 0.10
    min_thermal_spokes: int = 2
    solder_mask_expansion_tol_mm: float = 0.05
    board_thickness_mm: float = 1.6

    @field_validator(
        "min_trace_width_mm",
        "min_trace_space_mm",
        "min_via_drill_mm",
        "min_via_diameter_mm",
        "max_drill_aspect_ratio",
        "min_silk_width_mm",
        "min_silk_height_mm",
        "board_thickness_mm",
        mode="before",
    )
    @classmethod
    def _val_pos(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator(
        "min_annular_ring_mm",
        "min_hole_to_hole_mm",
        "min_npth_to_copper_mm",
        "min_board_edge_clearance_mm",
        "min_solder_mask_bridge_mm",
        "min_component_courtyard_clearance_mm",
        "min_component_edge_clearance_mm",
        "min_acute_angle_deg",
        "min_copper_sliver_mm",
        "solder_mask_expansion_tol_mm",
        mode="before",
    )
    @classmethod
    def _val_non_neg(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")

    @field_validator("min_thermal_spokes", mode="before")
    @classmethod
    def _val_spokes(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValidationError("min_thermal_spokes must be an integer >= 1")
        return int(value)

    @classmethod
    def standard(cls, board_thickness_mm: float = 1.6) -> FabCapabilityProfile:
        """Return standard commercial 2-6 layer prototype capability profile."""
        return cls(
            name="jlcpcb_standard",
            board_thickness_mm=board_thickness_mm,
        )

    @classmethod
    def precision(cls, board_thickness_mm: float = 1.6) -> FabCapabilityProfile:
        """Return precision commercial prototype capability profile (3.5 mil / 0.15 mm via)."""
        return cls(
            name="jlcpcb_precision",
            min_trace_width_mm=0.09,
            min_trace_space_mm=0.09,
            min_via_drill_mm=0.15,
            min_via_diameter_mm=0.25,
            min_annular_ring_mm=0.05,
            min_hole_to_hole_mm=0.20,
            min_npth_to_copper_mm=0.20,
            min_board_edge_clearance_mm=0.25,
            min_solder_mask_bridge_mm=0.075,
            max_drill_aspect_ratio=12.0,
            board_thickness_mm=board_thickness_mm,
        )


class DeepDfmRules(JlcBaseModel):
    """Configurable toggles and optional threshold overrides for deep DFM review."""

    check_gerber_geometry: bool = True
    check_solder_mask_bridge: bool = True
    check_silk_over_mask: bool = True
    check_annular_ring: bool = True
    check_acid_traps: bool = True
    check_copper_islands: bool = True
    check_courtyard_collisions: bool = True
    check_bom_cpl_consistency: bool = True
    require_all_layer_pads: bool = False
    report_tented_vias: bool = False
    require_bom: bool = True
    require_cpl: bool = True
    require_outline: bool = True
    outline_margin_tol_mm: float = 0.5
    min_aperture_mm: float = 0.08
    min_trace_width_mm: float | None = None
    min_trace_space_mm: float | None = None
    min_drill_mm: float | None = None
    min_annular_ring_mm: float | None = None
    min_solder_mask_bridge_mm: float | None = None
    min_hole_to_hole_mm: float | None = None
    min_npth_to_copper_mm: float | None = None
    min_board_edge_clearance_mm: float | None = None

    @field_validator("min_aperture_mm", mode="before")
    @classmethod
    def _val_pos(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator(
        "min_trace_width_mm",
        "min_trace_space_mm",
        "min_drill_mm",
        mode="before",
    )
    @classmethod
    def _val_opt_pos(cls, value: Any, info: ValidationInfo) -> float | None:
        if value is None:
            return None
        return require_positive(value, info.field_name or "value")

    @field_validator("outline_margin_tol_mm", mode="before")
    @classmethod
    def _val_non_neg(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")

    @field_validator(
        "min_annular_ring_mm",
        "min_solder_mask_bridge_mm",
        "min_hole_to_hole_mm",
        "min_npth_to_copper_mm",
        "min_board_edge_clearance_mm",
        mode="before",
    )
    @classmethod
    def _val_opt_non_neg(cls, value: Any, info: ValidationInfo) -> float | None:
        if value is None:
            return None
        return require_non_negative(value, info.field_name or "value")


class DeepDfmIssue(JlcBaseModel):
    """Detailed production-grade DFM diagnostic."""

    code: str
    severity: Literal["ERROR", "WARNING", "INFO"]
    category: Literal[
        "gerber",
        "drill",
        "mask",
        "silkscreen",
        "copper",
        "stackup",
        "assembly",
        "bom_cpl",
        "outline",
    ]
    file: str = ""
    layer: str | None = None
    location: Point2D | None = None
    measured_mm: float | None = None
    limit_mm: float | None = None
    message: str
    recommendation: str = ""


class GerberGeometryLayer(JlcBaseModel):
    """Extracted geometry metrics for a single RS-274X Gerber layer."""

    filename: str
    role: str
    units: str
    format_spec: str
    segment_count: int
    arc_count: int
    flash_count: int
    region_count: int
    min_trace_width_mm: float | None = None
    min_flash_size_mm: float | None = None
    min_aperture_mm: float | None = None
    min_spacing_mm: float | None = None
    bbox: BBox | None = None
    syntax_errors: list[str] = Field(default_factory=list)


class DrillLayerAnalysis(JlcBaseModel):
    """Deep drill & slot analysis for a single Excellon NC drill file."""

    filename: str
    units: str
    tool_count: int
    plated_hits: int
    non_plated_hits: int
    slot_count: int
    min_drill_mm: float | None = None
    max_aspect_ratio: float | None = None
    duplicate_hits: int = 0
    bbox: BBox | None = None
    syntax_errors: list[str] = Field(default_factory=list)


class PrototypeReviewSummary(JlcBaseModel):
    """Aggregated physical & manufacturability metrics for prototype sign-off."""

    copper_layers: int
    board_width_mm: float | None = None
    board_height_mm: float | None = None
    board_thickness_mm: float
    recommended_fab_tier: FabTier
    min_trace_width_mm: float | None = None
    min_copper_clearance_mm: float | None = None
    min_drill_mm: float | None = None
    min_annular_ring_mm: float | None = None
    min_solder_mask_bridge_mm: float | None = None
    max_drill_aspect_ratio: float | None = None
    total_drills: int = 0
    plated_drills: int = 0
    non_plated_drills: int = 0
    blind_buried_vias: int = 0
    component_count: int = 0
    smt_count: int = 0
    tht_count: int = 0
    unrouted_airwires: int = 0
    dead_copper_islands: int = 0
    bom_rows: int = 0
    cpl_rows: int = 0
    error_count: int = 0
    warning_count: int = 0
    info_count: int = 0


class PrototypeReviewReport(JlcBaseModel):
    """Full prototype manufacturing review report."""

    passed: bool
    target: str
    profile_name: str
    summary: PrototypeReviewSummary
    gerber_layers: list[GerberGeometryLayer] = Field(default_factory=list)
    drill_layers: list[DrillLayerAnalysis] = Field(default_factory=list)
    issues: list[DeepDfmIssue] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Internal Geometry & Spatial Indexing Structures
# ---------------------------------------------------------------------------


class _SpatialGrid:
    """Deterministic uniform 2D grid for fast bbox-based neighbor queries."""

    def __init__(self, cell_size: float = _SPATIAL_CELL_MM) -> None:
        self._cell = max(cell_size, 0.25)
        self._buckets: dict[tuple[int, int], list[int]] = {}

    def insert(self, idx: int, bbox: tuple[float, float, float, float]) -> None:
        x0, y0, x1, y1 = bbox
        ix0 = math.floor(x0 / self._cell)
        ix1 = math.floor(x1 / self._cell)
        iy0 = math.floor(y0 / self._cell)
        iy1 = math.floor(y1 / self._cell)
        for gx in range(ix0, ix1 + 1):
            for gy in range(iy0, iy1 + 1):
                self._buckets.setdefault((gx, gy), []).append(idx)

    def query(self, bbox: tuple[float, float, float, float], pad: float = 0.0) -> list[int]:
        x0, y0, x1, y1 = bbox
        ix0 = math.floor((x0 - pad) / self._cell)
        ix1 = math.floor((x1 + pad) / self._cell)
        iy0 = math.floor((y0 - pad) / self._cell)
        iy1 = math.floor((y1 + pad) / self._cell)
        seen: set[int] = set()
        out: list[int] = []
        for gx in range(ix0, ix1 + 1):
            for gy in range(iy0, iy1 + 1):
                for idx in self._buckets.get((gx, gy), ()):
                    if idx not in seen:
                        seen.add(idx)
                        out.append(idx)
        return out


def _shape_bbox(shape: tuple[Any, ...]) -> tuple[float, float, float, float]:
    kind = shape[0]
    if kind == "circle":
        _, c, r = shape
        return (c.x - r, c.y - r, c.x + r, c.y + r)
    if kind == "capsule":
        _, a, b, r = shape
        return (min(a.x, b.x) - r, min(a.y, b.y) - r, max(a.x, b.x) + r, max(a.y, b.y) + r)
    if kind == "polyline":
        _, pts, r = shape
        xs = [p.x for p in pts]
        ys = [p.y for p in pts]
        return (min(xs) - r, min(ys) - r, max(xs) + r, max(ys) + r)
    if kind == "polygon":
        _, verts = shape
        xs = [v.x for v in verts]
        ys = [v.y for v in verts]
        return (min(xs), min(ys), max(xs), max(ys))
    raise ValidationError(f"Unsupported shape kind: {kind!r}")


def _bboxes_within(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    pad: float,
) -> bool:
    return not (
        a[2] + pad < b[0]
        or b[2] + pad < a[0]
        or a[3] + pad < b[1]
        or b[3] + pad < a[1]
    )


def _shape_center(shape: tuple[Any, ...]) -> Point2D:
    kind = shape[0]
    if kind == "circle":
        return shape[1]
    if kind == "capsule":
        _, a, b, _ = shape
        return Point2D(x=0.5 * (a.x + b.x), y=0.5 * (a.y + b.y))
    if kind == "polyline":
        _, pts, _ = shape
        return pts[len(pts) // 2]
    _, verts = shape
    n = len(verts)
    return Point2D(x=sum(v.x for v in verts) / n, y=sum(v.y for v in verts) / n)


class _GerberPrim:
    """Internal extracted Gerber geometric primitive before/after boolean resolution."""

    __slots__ = (
        "op_index",
        "kind",
        "polarity",
        "shape",
        "polygon",
        "bbox",
        "width_mm",
        "is_arc_chord",
        "arc_id",
        "is_pour_region",
        "is_synthesized_plane",
        "start",
        "end",
        "center",
        "holes",
        "group_id",
    )

    def __init__(
        self,
        *,
        op_index: int,
        kind: str,
        polarity: str,
        shape: tuple[Any, ...],
        polygon: list[Point2D],
        width_mm: float = 0.0,
        is_arc_chord: bool = False,
        arc_id: int | None = None,
        is_pour_region: bool = False,
        is_synthesized_plane: bool = False,
        start: Point2D | None = None,
        end: Point2D | None = None,
        center: Point2D | None = None,
        holes: list[list[Point2D]] | None = None,
    ) -> None:
        self.op_index = op_index
        self.kind = kind
        self.polarity = polarity
        self.shape = shape
        self.polygon = polygon
        self.bbox = _shape_bbox(shape)
        self.width_mm = width_mm
        self.is_arc_chord = is_arc_chord
        self.arc_id = arc_id
        self.is_pour_region = is_pour_region
        self.is_synthesized_plane = is_synthesized_plane
        self.start = start
        self.end = end
        self.center = center if center is not None else _shape_center(shape)
        self.holes = holes if holes is not None else []
        self.group_id = -1


# ---------------------------------------------------------------------------
# RS-274X Aperture Macro (%AM) Expression Evaluator & Primitive Builder
# ---------------------------------------------------------------------------


class _MacroExprParser:
    """Recursive-descent arithmetic evaluator for Gerber %AM expressions."""

    def __init__(self, expr: str, env: dict[int, float]) -> None:
        # Gerber %AM uses 'x' or 'X' for multiplication
        self._s = expr.replace(" ", "").replace("X", "*").replace("x", "*")
        self._n = len(self._s)
        self._pos = 0
        self._env = env

    def parse(self) -> float:
        val = self._parse_add_sub()
        return val

    def _parse_add_sub(self) -> float:
        val = self._parse_mul_div()
        while self._pos < self._n and self._s[self._pos] in "+-":
            op = self._s[self._pos]
            self._pos += 1
            rhs = self._parse_mul_div()
            val = val + rhs if op == "+" else val - rhs
        return val

    def _parse_mul_div(self) -> float:
        val = self._parse_unary()
        while self._pos < self._n and self._s[self._pos] in "*/":
            op = self._s[self._pos]
            self._pos += 1
            rhs = self._parse_unary()
            if op == "*":
                val = val * rhs
            else:
                val = val / rhs if abs(rhs) > 1e-12 else 0.0
        return val

    def _parse_unary(self) -> float:
        if self._pos < self._n and self._s[self._pos] in "+-":
            op = self._s[self._pos]
            self._pos += 1
            v = self._parse_unary()
            return -v if op == "-" else v
        return self._parse_atom()

    def _parse_atom(self) -> float:
        if self._pos < self._n and self._s[self._pos] == "(":
            self._pos += 1
            val = self._parse_add_sub()
            if self._pos < self._n and self._s[self._pos] == ")":
                self._pos += 1
            return val
        if self._pos < self._n and self._s[self._pos] == "$":
            self._pos += 1
            start = self._pos
            while self._pos < self._n and self._s[self._pos].isdigit():
                self._pos += 1
            idx = int(self._s[start : self._pos]) if self._pos > start else 0
            return self._env.get(idx, 0.0)
        start = self._pos
        while self._pos < self._n and (self._s[self._pos].isdigit() or self._s[self._pos] == "."):
            self._pos += 1
        if self._pos == start:
            return 0.0
        try:
            return float(self._s[start : self._pos])
        except ValueError:
            return 0.0


def _eval_macro_expr(expr: str, env: dict[int, float]) -> float:
    return _MacroExprParser(expr, env).parse()


def _rotate_pts_origin(pts: list[Point2D], angle_deg: float) -> list[Point2D]:
    if abs(angle_deg) <= 1e-9:
        return pts
    origin = Point2D(x=0.0, y=0.0)
    return [rotate_point(p, origin, angle_deg, mirrored=False) for p in pts]


def _evaluate_macro(
    macro_lines: list[str],
    params: list[float],
    unit_scale: float,
) -> tuple[list[tuple[int, tuple[Any, ...], list[Point2D]]], float | None]:
    """Evaluate a Gerber %AM macro into local shapes [(exposure, shape, polygon), ...] and min size."""
    env: dict[int, float] = {idx + 1: val for idx, val in enumerate(params)}
    shapes: list[tuple[int, tuple[Any, ...], list[Point2D]]] = []
    sizes: list[float] = []

    for raw_stmt in macro_lines:
        stmt = raw_stmt.strip()
        if not stmt or stmt.startswith("0"):
            continue
        if stmt.startswith("$") and "=" in stmt:
            lhs, rhs = stmt.split("=", 1)
            lhs_num = lhs.strip()[1:]
            if lhs_num.isdigit():
                env[int(lhs_num)] = _eval_macro_expr(rhs, env)
            continue

        parts = [p.strip() for p in stmt.split(",")]
        try:
            code = int(_eval_macro_expr(parts[0], env))
        except (ValueError, IndexError):
            continue
        vals = [_eval_macro_expr(p, env) for p in parts[1:]]

        if code == 1 and len(vals) >= 4:
            # Circle: exposure, diam, cx, cy [, rot]
            exp = 1 if vals[0] >= 0.5 else 0
            diam = abs(vals[1]) * unit_scale
            cx = vals[2] * unit_scale
            cy = vals[3] * unit_scale
            rot = vals[4] if len(vals) >= 5 else 0.0
            if diam > 0.0:
                c_pt = _rotate_pts_origin([Point2D(x=cx, y=cy)], rot)[0]
                shp = ("circle", c_pt, diam * 0.5)
                poly = _circumscribed_circle_polygon(c_pt.x, c_pt.y, diam * 0.5, 16)
                shapes.append((exp, shp, poly))
                if exp == 1:
                    sizes.append(diam)

        elif code == 4 and len(vals) >= 6:
            # Outline polygon: exposure, n_pts, x0, y0, ..., xn, yn [, rot]
            exp = 1 if vals[0] >= 0.5 else 0
            n_pts = int(round(vals[1]))
            rem = len(vals) - 2
            if rem == 2 * (n_pts + 1) + 1:
                rot = vals[-1]
                raw_coords = vals[2:-1]
            elif rem == 2 * (n_pts + 1):
                rot = 0.0
                raw_coords = vals[2:]
            elif rem == 2 * n_pts + 1:
                rot = vals[-1]
                raw_coords = vals[2:-1]
            else:
                rot = 0.0
                raw_coords = vals[2 : 2 + 2 * n_pts]
            pts: list[Point2D] = []
            for k in range(0, len(raw_coords) - 1, 2):
                pts.append(Point2D(x=raw_coords[k] * unit_scale, y=raw_coords[k + 1] * unit_scale))
            if len(pts) >= 2 and distance_point_to_point(pts[0], pts[-1]) <= 1e-6:
                pts = pts[:-1]
            if len(pts) >= 3 and polygon_area(pts) > 1e-12:
                rpts = _rotate_pts_origin(pts, rot)
                shapes.append((exp, ("polygon", rpts), rpts))
                if exp == 1:
                    xs = [p.x for p in rpts]
                    ys = [p.y for p in rpts]
                    sizes.append(min(max(xs) - min(xs), max(ys) - min(ys)))

        elif code == 5 and len(vals) >= 6:
            # Regular polygon: exposure, n_verts, cx, cy, outer_diam, rot
            exp = 1 if vals[0] >= 0.5 else 0
            n_verts = max(3, int(round(vals[1])))
            cx = vals[2] * unit_scale
            cy = vals[3] * unit_scale
            diam = abs(vals[4]) * unit_scale
            rot = vals[5]
            if diam > 0.0:
                r = diam * 0.5
                pts = [
                    Point2D(
                        x=cx + r * math.cos(math.radians(rot) + 2.0 * math.pi * k / n_verts),
                        y=cy + r * math.sin(math.radians(rot) + 2.0 * math.pi * k / n_verts),
                    )
                    for k in range(n_verts)
                ]
                shapes.append((exp, ("polygon", pts), pts))
                if exp == 1:
                    sizes.append(diam)

        elif code == 7 and len(vals) >= 6:
            # Thermal: cx, cy, outer_d, inner_d, gap, rot
            cx = vals[0] * unit_scale
            cy = vals[1] * unit_scale
            outer_d = abs(vals[2]) * unit_scale
            inner_d = abs(vals[3]) * unit_scale
            gap = abs(vals[4]) * unit_scale
            rot = vals[5]
            if outer_d > inner_d:
                outer_c = _circumscribed_circle_polygon(cx, cy, outer_d * 0.5, 24)
                inner_c = _circumscribed_circle_polygon(cx, cy, inner_d * 0.5, 24) if inner_d > 0 else []
                clips = [inner_c] if inner_c else []
                if gap > 0.0:
                    clips.append(_rot_rect_vertices(cx, cy, outer_d + 0.1, gap, rot))
                    clips.append(_rot_rect_vertices(cx, cy, gap, outer_d + 0.1, rot))
                faces = polygon_difference(outer_c, clips)
                for f_outer, _ in faces:
                    shapes.append((1, ("polygon", f_outer), f_outer))
                sizes.append(max(1e-4, (outer_d - inner_d) * 0.5))

        elif code == 20 and len(vals) >= 7:
            # Vector line: exposure, width, sx, sy, ex, ey, rot
            exp = 1 if vals[0] >= 0.5 else 0
            w = abs(vals[1]) * unit_scale
            sx = vals[2] * unit_scale
            sy = vals[3] * unit_scale
            ex = vals[4] * unit_scale
            ey = vals[5] * unit_scale
            rot = vals[6]
            if w > 0.0:
                a, b = _rotate_pts_origin([Point2D(x=sx, y=sy), Point2D(x=ex, y=ey)], rot)
                poly = _circumscribed_capsule_polygon(a, b, w * 0.5, 12)
                shapes.append((exp, ("capsule", a, b, w * 0.5), poly))
                if exp == 1:
                    sizes.append(w)

        elif code == 21 and len(vals) >= 6:
            # Center rectangle: exposure, width, height, cx, cy, rot
            exp = 1 if vals[0] >= 0.5 else 0
            w = abs(vals[1]) * unit_scale
            h = abs(vals[2]) * unit_scale
            cx = vals[3] * unit_scale
            cy = vals[4] * unit_scale
            rot = vals[5]
            if w > 0.0 and h > 0.0:
                local_verts = _rot_rect_vertices(cx, cy, w, h, 0.0)
                rpts = _rotate_pts_origin(local_verts, rot)
                shapes.append((exp, ("polygon", rpts), rpts))
                if exp == 1:
                    sizes.append(min(w, h))

        elif code == 22 and len(vals) >= 6:
            # Lower-left rectangle: exposure, width, height, llx, lly, rot
            exp = 1 if vals[0] >= 0.5 else 0
            w = abs(vals[1]) * unit_scale
            h = abs(vals[2]) * unit_scale
            llx = vals[3] * unit_scale
            lly = vals[4] * unit_scale
            rot = vals[5]
            if w > 0.0 and h > 0.0:
                local_verts = _rot_rect_vertices(llx + w * 0.5, lly + h * 0.5, w, h, 0.0)
                rpts = _rotate_pts_origin(local_verts, rot)
                shapes.append((exp, ("polygon", rpts), rpts))
                if exp == 1:
                    sizes.append(min(w, h))

    return shapes, (min(sizes) if sizes else None)


def _translate_shape(shape: tuple[Any, ...], dx: float, dy: float) -> tuple[Any, ...]:
    kind = shape[0]
    if kind == "circle":
        _, c, r = shape
        return ("circle", Point2D(x=c.x + dx, y=c.y + dy), r)
    if kind == "capsule":
        _, a, b, r = shape
        return ("capsule", Point2D(x=a.x + dx, y=a.y + dy), Point2D(x=b.x + dx, y=b.y + dy), r)
    if kind == "polyline":
        _, pts, r = shape
        return ("polyline", [Point2D(x=p.x + dx, y=p.y + dy) for p in pts], r)
    _, verts = shape
    return ("polygon", [Point2D(x=v.x + dx, y=v.y + dy) for v in verts])


def _infer_gerber_role(filename: str, file_function: str | None = None) -> str:
    ext = Path(filename).suffix.lower()
    role_map = {
        ".gtl": "top_copper",
        ".gbl": "bottom_copper",
        ".g1": "inner_copper",
        ".g2": "inner_copper",
        ".g3": "inner_copper",
        ".g4": "inner_copper",
        ".g5": "inner_copper",
        ".g6": "inner_copper",
        ".gts": "top_mask",
        ".gbs": "bottom_mask",
        ".gto": "top_silk",
        ".gbo": "bottom_silk",
        ".gtp": "top_paste",
        ".gbp": "bottom_paste",
        ".gko": "outline",
        ".gm1": "outline",
    }
    if ext in role_map:
        return role_map[ext]
    if file_function:
        upper = file_function.upper()
        if "COPPER" in upper:
            if "TOP" in upper:
                return "top_copper"
            if "BOT" in upper:
                return "bottom_copper"
            return "inner_copper"
        if "SOLDERMASK" in upper:
            return "top_mask" if "TOP" in upper else "bottom_mask"
        if "LEGEND" in upper or "SILK" in upper:
            return "top_silk" if "TOP" in upper else "bottom_silk"
        if "PASTE" in upper:
            return "top_paste" if "TOP" in upper else "bottom_paste"
        if "PROFILE" in upper:
            return "outline"
    return "unknown"


# ---------------------------------------------------------------------------
# Deep Gerber Extraction & Painter's-Algorithm Resolution
# ---------------------------------------------------------------------------


def _extract_gerber_internal(
    text: str,
    filename: str = "",
) -> tuple[GerberGeometryLayer, list[_GerberPrim], str]:
    """Parse RS-274X Gerber into structured summary + raw primitives + image polarity."""
    syntax_errors: list[str] = []
    units = ""
    format_spec = ""
    zero_omit = "L"
    coord_mode = "A"
    x_int, x_dec = 4, 6
    y_int, y_dec = 4, 6

    macros: dict[str, list[str]] = {}
    # apertures[dcode] = (shape_kind, params_list, macro_name_or_none, min_size_file_units)
    apertures: dict[int, tuple[str, list[float], str | None, float | None]] = {}
    active_aperture: int | None = None
    in_region = False
    polarity = "LPD"
    image_polarity = "POS"
    file_function: str | None = None

    segment_count = 0
    arc_count = 0
    flash_count = 0
    region_count = 0

    cur_x = 0.0
    cur_y = 0.0
    has_pos = False
    last_d_op: int | None = None
    interp_mode = 1
    single_quadrant = False
    bbox_acc = _BBoxAccumulator()

    raw_prims: list[_GerberPrim] = []
    op_counter = 0
    arc_counter = 0
    in_pour_comment_group = False
    region_contours: list[list[tuple[float, float]]] = []
    cur_contour: list[tuple[float, float]] = []
    region_is_pour = False

    in_extended = False
    ext_buf: list[str] = []
    ext_start_line = 0

    def _unit_scale() -> float:
        return _INCH_TO_MM if units == "IN" else 1.0

    def _flash_aperture_prims(dcode: int, fx_mm: float, fy_mm: float) -> float | None:
        nonlocal op_counter
        spec = apertures.get(dcode)
        if spec is None:
            return None
        shape_kind, vals, macro_name, min_sz = spec
        scale = _unit_scale()
        c_pt = Point2D(x=fx_mm, y=fy_mm)

        if macro_name is not None:
            m_lines = macros.get(macro_name, [])
            local_shapes, macro_min = _evaluate_macro(m_lines, vals, scale)
            for exp, l_shp, l_poly in local_shapes:
                w_shp = _translate_shape(l_shp, fx_mm, fy_mm)
                w_poly = [Point2D(x=p.x + fx_mm, y=p.y + fy_mm) for p in l_poly]
                eff_pol = polarity if exp == 1 else ("LPC" if polarity == "LPD" else "LPD")
                op_counter += 1
                raw_prims.append(
                    _GerberPrim(
                        op_index=op_counter,
                        kind="flash",
                        polarity=eff_pol,
                        shape=w_shp,
                        polygon=w_poly,
                        width_mm=macro_min or 0.0,
                        center=c_pt,
                    )
                )
            return macro_min

        if shape_kind == "C" and vals:
            diam = vals[0] * scale
            r = diam * 0.5
            poly = _circumscribed_circle_polygon(fx_mm, fy_mm, r, 16)
            op_counter += 1
            raw_prims.append(
                _GerberPrim(
                    op_index=op_counter,
                    kind="flash",
                    polarity=polarity,
                    shape=("circle", c_pt, r),
                    polygon=poly,
                    width_mm=diam,
                    center=c_pt,
                )
            )
            return diam

        if shape_kind == "R" and len(vals) >= 2:
            w = vals[0] * scale
            h = vals[1] * scale
            verts = _rot_rect_vertices(fx_mm, fy_mm, w, h, 0.0)
            op_counter += 1
            raw_prims.append(
                _GerberPrim(
                    op_index=op_counter,
                    kind="flash",
                    polarity=polarity,
                    shape=("polygon", verts),
                    polygon=verts,
                    width_mm=min(w, h),
                    center=c_pt,
                )
            )
            return min(w, h)

        if shape_kind == "O" and len(vals) >= 2:
            w = vals[0] * scale
            h = vals[1] * scale
            r = min(w, h) * 0.5
            half_span = abs(w - h) * 0.5
            if half_span <= 1e-9:
                shp: tuple[Any, ...] = ("circle", c_pt, r)
                poly = _circumscribed_circle_polygon(fx_mm, fy_mm, r, 16)
            else:
                if w >= h:
                    pa = Point2D(x=fx_mm - half_span, y=fy_mm)
                    pb = Point2D(x=fx_mm + half_span, y=fy_mm)
                else:
                    pa = Point2D(x=fx_mm, y=fy_mm - half_span)
                    pb = Point2D(x=fx_mm, y=fy_mm + half_span)
                shp = ("capsule", pa, pb, r)
                poly = _circumscribed_capsule_polygon(pa, pb, r, 16)
            op_counter += 1
            raw_prims.append(
                _GerberPrim(
                    op_index=op_counter,
                    kind="flash",
                    polarity=polarity,
                    shape=shp,
                    polygon=poly,
                    width_mm=min(w, h),
                    center=c_pt,
                )
            )
            return min(w, h)

        if shape_kind == "P" and len(vals) >= 2:
            diam = vals[0] * scale
            n_verts = max(3, int(round(vals[1])))
            rot = vals[2] if len(vals) >= 3 else 0.0
            r = diam * 0.5
            verts = [
                Point2D(
                    x=fx_mm + r * math.cos(math.radians(rot) + 2.0 * math.pi * k / n_verts),
                    y=fy_mm + r * math.sin(math.radians(rot) + 2.0 * math.pi * k / n_verts),
                )
                for k in range(n_verts)
            ]
            op_counter += 1
            raw_prims.append(
                _GerberPrim(
                    op_index=op_counter,
                    kind="flash",
                    polarity=polarity,
                    shape=("polygon", verts),
                    polygon=verts,
                    width_mm=diam,
                    center=c_pt,
                )
            )
            return diam

        return (min_sz * scale) if min_sz is not None else None

    def _process_extended_block(block: str, start_line: int) -> None:
        nonlocal units, format_spec, zero_omit, coord_mode, x_int, x_dec, y_int, y_dec
        nonlocal polarity, image_polarity, file_function, in_pour_comment_group

        stripped = block.strip()
        if not stripped:
            return
        if stripped.startswith("AM"):
            if not stripped.endswith("*"):
                syntax_errors.append(f"Line {start_line}: Unterminated %AM aperture macro")
                return
            parts = [p.strip() for p in stripped.split("*") if p.strip()]
            if parts:
                m_name = parts[0][2:].strip()
                macros[m_name] = parts[1:]
            return

        if not stripped.endswith("*"):
            syntax_errors.append(
                f"Line {start_line}: Extended command missing '*' terminator: %{stripped}%"
            )
            return

        cmds = [c.strip() for c in stripped.split("*") if c.strip()]
        for cmd in cmds:
            m_fs = _FS_RE.match(cmd)
            if m_fs:
                zero_omit = m_fs.group(1)
                coord_mode = m_fs.group(2)
                x_int, x_dec = int(m_fs.group(3)), int(m_fs.group(4))
                y_int, y_dec = int(m_fs.group(5)), int(m_fs.group(6))
                format_spec = f"{zero_omit}{coord_mode}X{x_int}{x_dec}Y{y_int}{y_dec}"
                continue

            m_mo = _MO_RE.match(cmd)
            if m_mo:
                units = m_mo.group(1)
                continue

            m_lp = _LP_RE.match(cmd)
            if m_lp:
                polarity = f"LP{m_lp.group(1)}"
                continue

            m_ip = _IP_RE.match(cmd)
            if m_ip:
                image_polarity = m_ip.group(1)
                in_pour_comment_group = False
                continue

            m_tf = _TF_FUNC_RE.match(cmd)
            if m_tf:
                file_function = m_tf.group(1)
                continue

            m_add = _ADD_RE.match(cmd)
            if m_add:
                in_pour_comment_group = False
                dcode = int(m_add.group(1))
                shape_type = m_add.group(2)
                params_str = m_add.group(3)
                if dcode < 10:
                    syntax_errors.append(
                        f"Line {start_line}: Aperture D-code must be >= 10, got D{dcode}"
                    )
                    continue
                size_val, err = _parse_aperture_min_size(shape_type, params_str)
                if err is not None:
                    syntax_errors.append(f"Line {start_line}: {err}")
                    continue
                vals: list[float] = []
                if params_str:
                    vals = [float(p) for p in params_str.split("X")]
                if shape_type in ("C", "R", "O", "P"):
                    apertures[dcode] = (shape_type, vals, None, size_val)
                else:
                    apertures[dcode] = ("M", vals, shape_type, size_val)
                continue

            if cmd[:2] in (
                "TF",
                "TA",
                "TD",
                "TO",
                "SR",
                "LM",
                "LR",
                "LS",
                "IN",
                "LN",
                "OF",
                "SF",
                "MI",
                "AB",
            ):
                continue

            syntax_errors.append(f"Line {start_line}: Unrecognized extended command '%{cmd}*%'")

    trace_widths: list[float] = []
    flash_sizes: list[float] = []

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue

        if in_extended:
            if "%" in line:
                before, _, after = line.partition("%")
                ext_buf.append(before)
                _process_extended_block("".join(ext_buf), ext_start_line)
                ext_buf = []
                in_extended = False
                if after.strip():
                    syntax_errors.append(
                        f"Line {lineno}: Unexpected trailing tokens after '%': {after.strip()!r}"
                    )
            else:
                ext_buf.append(line)
            continue

        if line.startswith("%"):
            rest = line[1:]
            if "%" in rest:
                pos = 0
                while pos < len(line):
                    if line[pos] != "%":
                        syntax_errors.append(
                            f"Line {lineno}: Unexpected text between extended commands: {line[pos:]!r}"
                        )
                        break
                    end_idx = line.find("%", pos + 1)
                    if end_idx == -1:
                        in_extended = True
                        ext_start_line = lineno
                        ext_buf = [line[pos + 1 :]]
                        break
                    _process_extended_block(line[pos + 1 : end_idx], lineno)
                    pos = end_idx + 1
                    while pos < len(line) and line[pos].isspace():
                        pos += 1
            else:
                in_extended = True
                ext_start_line = lineno
                ext_buf = [rest]
            continue

        if line.startswith("G04"):
            if not line.endswith("*"):
                syntax_errors.append(f"Line {lineno}: Unterminated G04 comment (missing '*')")
            elif line.find("*") != len(line) - 1:
                syntax_errors.append(
                    f"Line {lineno}: Malformed G04 comment containing unescaped '*': {line!r}"
                )
            else:
                if "G04 END_POUR" in line:
                    in_pour_comment_group = False
                elif "G04 POUR" in line:
                    in_pour_comment_group = True
                elif "G04 REMOVED_ISLANDS" not in line:
                    in_pour_comment_group = False
            continue

        if not line.endswith("*"):
            syntax_errors.append(f"Line {lineno}: Missing '*' command terminator: {line!r}")
            continue

        raw_cmds = line.split("*")[:-1]
        for cmd in raw_cmds:
            cmd = cmd.strip()
            if not cmd:
                continue
            if cmd.startswith("G04"):
                if "G04 END_POUR" in cmd:
                    in_pour_comment_group = False
                elif "G04 POUR" in cmd:
                    in_pour_comment_group = True
                elif "G04 REMOVED_ISLANDS" not in cmd:
                    in_pour_comment_group = False
                continue
            if cmd in ("M02", "M00"):
                continue

            if cmd == "G36":
                if in_region:
                    syntax_errors.append(f"Line {lineno}: Nested G36* region start before G37*")
                else:
                    in_region = True
                    region_contours = []
                    cur_contour = []
                    region_is_pour = in_pour_comment_group
                continue

            if cmd == "G37":
                if not in_region:
                    syntax_errors.append(f"Line {lineno}: Unexpected G37* without matching G36*")
                else:
                    in_region = False
                    if len(cur_contour) >= 3:
                        region_contours.append(cur_contour)
                    scale = _unit_scale()
                    for contour in region_contours:
                        pts = [Point2D(x=x * scale, y=y * scale) for x, y in contour]
                        if len(pts) >= 2 and distance_point_to_point(pts[0], pts[-1]) <= 1e-6:
                            pts = pts[:-1]
                        # Clean consecutive duplicate vertices
                        dedup: list[Point2D] = []
                        for p in pts:
                            if not dedup or distance_point_to_point(dedup[-1], p) > 1e-7:
                                dedup.append(p)
                        if len(dedup) >= 3 and polygon_area(dedup) > 1e-9:
                            op_counter += 1
                            raw_prims.append(
                                _GerberPrim(
                                    op_index=op_counter,
                                    kind="region",
                                    polarity=polarity,
                                    shape=("polygon", dedup),
                                    polygon=dedup,
                                    is_pour_region=region_is_pour,
                                )
                            )
                    region_count += 1
                    region_contours = []
                    cur_contour = []
                continue

            if cmd in ("G01", "G02", "G03"):
                interp_mode = int(cmd[1:])
                continue
            if cmd == "G74":
                single_quadrant = True
                continue
            if cmd == "G75":
                single_quadrant = False
                continue
            if cmd == "G70":
                units = "IN"
                continue
            if cmd == "G71":
                units = "MM"
                continue
            if cmd == "G90":
                coord_mode = "A"
                continue
            if cmd == "G91":
                coord_mode = "I"
                continue

            m_dsel = _D_SELECT_RE.match(cmd)
            if m_dsel:
                dnum = int(m_dsel.group(1))
                if dnum >= 10:
                    if dnum not in apertures:
                        syntax_errors.append(f"Line {lineno}: Undefined aperture D{dnum} selected")
                        active_aperture = None
                    else:
                        active_aperture = dnum
                    continue
                if dnum not in (1, 2, 3):
                    syntax_errors.append(f"Line {lineno}: Invalid/reserved D-code D{dnum}")
                    continue

            m_coord = _COORD_CMD_RE.match(cmd)
            if m_coord and any(m_coord.group(i) is not None for i in range(2, 7)):
                g_raw = m_coord.group(1)
                x_raw = m_coord.group(2)
                y_raw = m_coord.group(3)
                i_raw = m_coord.group(4)
                j_raw = m_coord.group(5)
                d_raw = m_coord.group(6)

                if g_raw is not None:
                    interp_mode = int(g_raw)

                prev_x, prev_y = cur_x, cur_y
                had_prev = has_pos

                if x_raw is not None:
                    val_x = _decode_gerber_coord(x_raw, x_int, x_dec, zero_omit)
                    cur_x = (cur_x + val_x) if coord_mode == "I" else val_x
                if y_raw is not None:
                    val_y = _decode_gerber_coord(y_raw, y_int, y_dec, zero_omit)
                    cur_y = (cur_y + val_y) if coord_mode == "I" else val_y
                has_pos = True

                op = int(d_raw) if d_raw is not None else last_d_op
                if op is None:
                    syntax_errors.append(
                        f"Line {lineno}: Coordinate command missing D01/D02/D03 operation: {cmd!r}"
                    )
                    continue
                last_d_op = op
                scale = _unit_scale()

                if op == 2:
                    if in_region:
                        if len(cur_contour) >= 3:
                            region_contours.append(cur_contour)
                        cur_contour = [(cur_x, cur_y)]
                    continue

                if op == 1:
                    is_arc = had_prev and interp_mode in (2, 3) and (i_raw is not None or j_raw is not None)
                    if is_arc:
                        i_val = _decode_gerber_coord(i_raw, x_int, x_dec, zero_omit) if i_raw is not None else 0.0
                        j_val = _decode_gerber_coord(j_raw, y_int, y_dec, zero_omit) if j_raw is not None else 0.0
                        eff_sq = single_quadrant and (i_val >= 0.0 and j_val >= 0.0)
                        arc_pts = _sample_gerber_arc_points(
                            prev_x,
                            prev_y,
                            cur_x,
                            cur_y,
                            i_val,
                            j_val,
                            is_cw=(interp_mode == 2),
                            single_quadrant=eff_sq,
                            segments=24,
                            include_cardinal_extrema=False,
                        )
                        if polarity == "LPD":
                            for ax, ay in _sample_gerber_arc_points(
                                prev_x,
                                prev_y,
                                cur_x,
                                cur_y,
                                i_val,
                                j_val,
                                is_cw=(interp_mode == 2),
                                single_quadrant=eff_sq,
                                segments=32,
                                include_cardinal_extrema=True,
                            ):
                                bbox_acc.add(ax, ay)
                    else:
                        arc_pts = [(prev_x, prev_y), (cur_x, cur_y)] if had_prev else [(cur_x, cur_y)]
                        if polarity == "LPD":
                            if had_prev:
                                bbox_acc.add(prev_x, prev_y)
                            bbox_acc.add(cur_x, cur_y)

                    if in_region:
                        if not cur_contour and had_prev:
                            cur_contour.append((prev_x, prev_y))
                        if is_arc:
                            cur_contour.extend(arc_pts[1:])
                            arc_count += 1
                        else:
                            cur_contour.append((cur_x, cur_y))
                    else:
                        in_pour_comment_group = False
                        if active_aperture is None:
                            syntax_errors.append(f"Line {lineno}: D01 draw without active aperture")
                            continue
                        spec = apertures.get(active_aperture)
                        w_mm = 0.0
                        if spec is not None and spec[3] is not None:
                            w_mm = spec[3] * scale
                        elif spec is not None and spec[2] is not None:
                            _, m_min = _evaluate_macro(macros.get(spec[2], []), spec[1], scale)
                            w_mm = m_min or 0.0
                        if w_mm > 0.0:
                            trace_widths.append(w_mm)
                        if is_arc:
                            arc_count += 1
                            arc_counter += 1
                            this_arc_id = arc_counter
                            for k in range(len(arc_pts) - 1):
                                pa = Point2D(x=arc_pts[k][0] * scale, y=arc_pts[k][1] * scale)
                                pb = Point2D(x=arc_pts[k + 1][0] * scale, y=arc_pts[k + 1][1] * scale)
                                if distance_point_to_point(pa, pb) <= 1e-9:
                                    continue
                                r_seg = max(w_mm * 0.5, 1e-6)
                                poly = _circumscribed_capsule_polygon(pa, pb, r_seg, 8)
                                op_counter += 1
                                segment_count += 1
                                raw_prims.append(
                                    _GerberPrim(
                                        op_index=op_counter,
                                        kind="segment",
                                        polarity=polarity,
                                        shape=("capsule", pa, pb, r_seg),
                                        polygon=poly,
                                        width_mm=w_mm,
                                        is_arc_chord=True,
                                        arc_id=this_arc_id,
                                        start=pa,
                                        end=pb,
                                    )
                                )
                        else:
                            pa = Point2D(x=prev_x * scale, y=prev_y * scale) if had_prev else Point2D(x=cur_x * scale, y=cur_y * scale)
                            pb = Point2D(x=cur_x * scale, y=cur_y * scale)
                            r_seg = max(w_mm * 0.5, 1e-6)
                            poly = (
                                _circumscribed_capsule_polygon(pa, pb, r_seg, 12)
                                if distance_point_to_point(pa, pb) > 1e-9
                                else _circumscribed_circle_polygon(pb.x, pb.y, r_seg, 12)
                            )
                            op_counter += 1
                            segment_count += 1
                            raw_prims.append(
                                _GerberPrim(
                                    op_index=op_counter,
                                    kind="segment",
                                    polarity=polarity,
                                    shape=("capsule", pa, pb, r_seg)
                                    if distance_point_to_point(pa, pb) > 1e-9
                                    else ("circle", pb, r_seg),
                                    polygon=poly,
                                    width_mm=w_mm,
                                    is_arc_chord=False,
                                    start=pa,
                                    end=pb,
                                )
                            )
                    continue

                if op == 3:
                    if in_region:
                        syntax_errors.append(f"Line {lineno}: D03 flash not allowed inside G36/G37 region")
                    elif active_aperture is None:
                        in_pour_comment_group = False
                        syntax_errors.append(f"Line {lineno}: D03 flash without active aperture")
                    else:
                        in_pour_comment_group = False
                        flash_count += 1
                        if polarity == "LPD":
                            bbox_acc.add(cur_x, cur_y)
                        flashed_sz = _flash_aperture_prims(active_aperture, cur_x * scale, cur_y * scale)
                        if flashed_sz is not None and flashed_sz > 0.0:
                            flash_sizes.append(flashed_sz)
                    continue

            syntax_errors.append(f"Line {lineno}: Unrecognized Gerber command: {cmd!r}")

    if in_extended:
        syntax_errors.append(f"Line {ext_start_line}: Unterminated extended command (missing closing '%')")
    if in_region:
        syntax_errors.append("Unclosed G36* region (missing G37*)")
    if not format_spec:
        syntax_errors.append("Missing %FS...*% format specification")
    if not units:
        syntax_errors.append("Missing %MOMM*% or %MOIN*% unit specification")

    scale = _unit_scale()
    ap_sizes_mm: list[float] = []
    for shape_kind, vals, macro_name, min_sz in apertures.values():
        if min_sz is not None:
            ap_sizes_mm.append(min_sz * scale)
        elif macro_name is not None:
            _, m_min = _evaluate_macro(macros.get(macro_name, []), vals, scale)
            if m_min is not None:
                ap_sizes_mm.append(m_min)

    bbox = bbox_acc.build(scale=scale)
    if bbox is None and raw_prims:
        xs = [p.bbox[0] for p in raw_prims] + [p.bbox[2] for p in raw_prims]
        ys = [p.bbox[1] for p in raw_prims] + [p.bbox[3] for p in raw_prims]
        if xs and ys:
            bbox = BBox(min_x=min(xs), min_y=min(ys), max_x=max(xs), max_y=max(ys))

    layer_info = GerberGeometryLayer(
        filename=filename,
        role=_infer_gerber_role(filename, file_function),
        units=units,
        format_spec=format_spec,
        segment_count=segment_count,
        arc_count=arc_count,
        flash_count=flash_count,
        region_count=region_count,
        min_trace_width_mm=min(trace_widths) if trace_widths else None,
        min_flash_size_mm=min(flash_sizes) if flash_sizes else None,
        min_aperture_mm=min(ap_sizes_mm) if ap_sizes_mm else None,
        min_spacing_mm=None,
        bbox=bbox,
        syntax_errors=syntax_errors,
    )
    return layer_info, raw_prims, image_polarity


def extract_gerber_geometry(text: str, filename: str = "") -> GerberGeometryLayer:
    """Parse an RS-274X Gerber file into rich geometric metrics and diagnostics."""
    layer_info, raw_prims, image_polarity = _extract_gerber_internal(text, filename=filename)
    if layer_info.role in ("top_copper", "bottom_copper", "inner_copper"):
        resolved = _resolve_effective_dark_primitives(raw_prims, image_polarity=image_polarity)
        min_sp = _compute_min_group_spacing(resolved, search_pad_mm=6.0)
        layer_info.min_spacing_mm = min_sp
    return layer_info


def _resolve_effective_dark_primitives(
    raw_prims: list[_GerberPrim],
    *,
    image_polarity: str = "POS",
    neg_plane_outline: list[Point2D] | None = None,
) -> list[_GerberPrim]:
    """Evaluate painter's-algorithm boolean resolution: union(LPD) - subsequent LPC."""
    if not raw_prims:
        return []

    work_prims = raw_prims
    if image_polarity == "NEG":
        # Negative plane: base plane is dark; LPD acts as clearance (LPC) and LPC restores dark (LPD)
        if neg_plane_outline is not None and len(neg_plane_outline) >= 3:
            plane_poly = list(neg_plane_outline)
        else:
            xs = [p.bbox[0] for p in raw_prims] + [p.bbox[2] for p in raw_prims]
            ys = [p.bbox[1] for p in raw_prims] + [p.bbox[3] for p in raw_prims]
            pad = 1.0
            plane_poly = [
                Point2D(x=min(xs) - pad, y=min(ys) - pad),
                Point2D(x=max(xs) + pad, y=min(ys) - pad),
                Point2D(x=max(xs) + pad, y=max(ys) + pad),
                Point2D(x=min(xs) - pad, y=max(ys) + pad),
            ]
        base = _GerberPrim(
            op_index=0,
            kind="region",
            polarity="LPD",
            shape=("polygon", plane_poly),
            polygon=plane_poly,
            is_pour_region=True,
            is_synthesized_plane=True,
        )
        flipped: list[_GerberPrim] = [base]
        for p in raw_prims:
            new_pol = "LPC" if p.polarity == "LPD" else "LPD"
            flipped.append(
                _GerberPrim(
                    op_index=p.op_index,
                    kind=p.kind,
                    polarity=new_pol,
                    shape=p.shape,
                    polygon=p.polygon,
                    width_mm=p.width_mm,
                    is_arc_chord=p.is_arc_chord,
                    arc_id=p.arc_id,
                    is_pour_region=p.is_pour_region,
                    start=p.start,
                    end=p.end,
                    center=p.center,
                )
            )
        work_prims = flipped

    has_clear = any(p.polarity == "LPC" for p in work_prims)
    if not has_clear:
        return [p for p in work_prims if p.polarity == "LPD"]

    clear_prims = [p for p in work_prims if p.polarity == "LPC"]
    clear_grid = _SpatialGrid(_SPATIAL_CELL_MM)
    for idx, cp in enumerate(clear_prims):
        clear_grid.insert(idx, cp.bbox)

    resolved: list[_GerberPrim] = []
    for dp in work_prims:
        if dp.polarity != "LPD":
            continue
        cand_indices = clear_grid.query(dp.bbox, pad=1e-4)
        later_clips: list[list[Point2D]] = []
        for idx in cand_indices:
            cp = clear_prims[idx]
            if cp.op_index > dp.op_index and _bboxes_within(dp.bbox, cp.bbox, 1e-4):
                if len(cp.polygon) >= 3:
                    later_clips.append(cp.polygon)
        if not later_clips:
            resolved.append(dp)
            continue
        faces = polygon_difference(dp.polygon, later_clips)
        for outer, holes in faces:
            if len(outer) >= 3 and polygon_area(outer) > 1e-9:
                resolved.append(
                    _GerberPrim(
                        op_index=dp.op_index,
                        kind=dp.kind,
                        polarity="LPD",
                        shape=("polygon", outer),
                        polygon=outer,
                        width_mm=dp.width_mm,
                        is_arc_chord=dp.is_arc_chord,
                        arc_id=dp.arc_id,
                        is_pour_region=dp.is_pour_region,
                        is_synthesized_plane=dp.is_synthesized_plane,
                        start=dp.start,
                        end=dp.end,
                        center=dp.center,
                        holes=holes,
                    )
                )
    return resolved


def _point_in_prim(pt: Point2D, prim: _GerberPrim, tol: float = 1e-5) -> bool:
    """Return True if pt is inside prim (accounting for interior holes if clipped)."""
    kind = prim.shape[0]
    if kind == "circle":
        _, c, r = prim.shape
        return distance_point_to_point(pt, c) <= r + tol
    if kind == "capsule":
        _, a, b, r = prim.shape
        return distance_point_to_segment(pt, a, b) <= r + tol
    if not point_in_polygon(pt, prim.polygon, tol=tol):
        return False
    for hole in prim.holes:
        if point_in_polygon(pt, hole, tol=0.0):
            return False
    return True


def _dist_to_prim_boundary(pt: Point2D, prim: _GerberPrim) -> float:
    """Signed-like interior margin from pt to nearest boundary of prim (assuming inside)."""
    kind = prim.shape[0]
    if kind == "circle":
        _, c, r = prim.shape
        return r - distance_point_to_point(pt, c)
    if kind == "capsule":
        _, a, b, r = prim.shape
        return r - distance_point_to_segment(pt, a, b)
    verts = prim.polygon
    n = len(verts)
    min_d = min(distance_point_to_segment(pt, verts[i], verts[(i + 1) % n]) for i in range(n))
    for hole in prim.holes:
        nh = len(hole)
        hd = min(distance_point_to_segment(pt, hole[i], hole[(i + 1) % nh]) for i in range(nh))
        if hd < min_d:
            min_d = hd
    return min_d


def _shape_inside_hole_ring(shape: tuple[Any, ...], hole_ring: list[Point2D]) -> bool:
    """Return True if shape lies entirely inside hole_ring (so outer face has a void around it)."""
    kind = shape[0]
    if kind == "circle":
        _, c, r = shape
        if not point_in_polygon(c, hole_ring, tol=1e-6):
            return False
        n = len(hole_ring)
        d_edge = min(distance_point_to_segment(c, hole_ring[i], hole_ring[(i + 1) % n]) for i in range(n))
        return d_edge >= r - 1e-6
    if kind == "capsule":
        _, a, b, r = shape
        if not (point_in_polygon(a, hole_ring, tol=1e-6) and point_in_polygon(b, hole_ring, tol=1e-6)):
            return False
        n = len(hole_ring)
        d_edge = min(distance_segment_to_segment(a, b, hole_ring[i], hole_ring[(i + 1) % n]) for i in range(n))
        return d_edge >= r - 1e-6
    if kind == "polyline":
        _, pts, r = shape
        if not all(point_in_polygon(p, hole_ring, tol=1e-6) for p in pts):
            return False
        n = len(hole_ring)
        d_edge = min(
            distance_segment_to_segment(pts[k], pts[k + 1], hole_ring[i], hole_ring[(i + 1) % n])
            for k in range(len(pts) - 1)
            for i in range(n)
        )
        return d_edge >= r - 1e-6
    _, verts = shape
    if not all(point_in_polygon(v, hole_ring, tol=1e-6) for v in verts):
        return False
    m = len(verts)
    n = len(hole_ring)
    for k in range(m):
        a1, a2 = verts[k], verts[(k + 1) % m]
        for i in range(n):
            if segments_intersect(a1, a2, hole_ring[i], hole_ring[(i + 1) % n], tol=1e-8):
                return False
    return True


def _shape_to_prim_distance(shape: tuple[Any, ...], prim: _GerberPrim) -> float:
    """Exact distance from shape to prim, respecting interior %LPC*% holes on prim."""
    if not prim.holes:
        return distance_between_shapes(shape, prim.shape)
    center = _shape_center(shape)
    for hole_ring in prim.holes:
        if point_in_polygon(center, hole_ring, tol=1e-5):
            if _shape_inside_hole_ring(shape, hole_ring):
                return max(0.0, _shape_distance_to_polygon_edges(shape, hole_ring))
            return 0.0
    return distance_between_shapes(shape, prim.shape)


def _prim_distance(pa: _GerberPrim, pb: _GerberPrim) -> float:
    """Exact distance between two Gerber primitives, respecting interior %LPC*% holes."""
    if pa.holes and not pb.holes:
        return _shape_to_prim_distance(pb.shape, pa)
    if pb.holes and not pa.holes:
        return _shape_to_prim_distance(pa.shape, pb)
    if pa.holes and pb.holes:
        d1 = _shape_to_prim_distance(pb.shape, pa)
        d2 = _shape_to_prim_distance(pa.shape, pb)
        return max(d1, d2)
    return distance_between_shapes(pa.shape, pb.shape)


def _group_touching_primitives(prims: list[_GerberPrim]) -> None:
    """Union-Find connected grouping of touching dark primitives (distance <= 1e-4 mm)."""
    n = len(prims)
    if n == 0:
        return
    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    grid = _SpatialGrid(_SPATIAL_CELL_MM)
    for i, p in enumerate(prims):
        grid.insert(i, p.bbox)

    for i, pa in enumerate(prims):
        for j in grid.query(pa.bbox, pad=_TOUCH_TOL_MM * 2.0):
            if j <= i:
                continue
            if _find(i) == _find(j):
                continue
            pb = prims[j]
            if not _bboxes_within(pa.bbox, pb.bbox, _TOUCH_TOL_MM * 2.0):
                continue
            if _prim_distance(pa, pb) <= _TOUCH_TOL_MM:
                _union(i, j)

    for i, p in enumerate(prims):
        p.group_id = _find(i)


def _compute_min_group_spacing(
    prims: list[_GerberPrim],
    search_pad_mm: float = 1.0,
) -> float | None:
    """Return minimum edge-to-edge gap between disconnected copper groups."""
    if len(prims) < 2:
        return None
    _group_touching_primitives(prims)
    grid = _SpatialGrid(_SPATIAL_CELL_MM)
    for i, p in enumerate(prims):
        grid.insert(i, p.bbox)

    min_gap: float | None = None
    for i, pa in enumerate(prims):
        for j in grid.query(pa.bbox, pad=search_pad_mm):
            if j <= i:
                continue
            pb = prims[j]
            if pa.group_id == pb.group_id:
                continue
            if not _bboxes_within(pa.bbox, pb.bbox, search_pad_mm):
                continue
            d = _prim_distance(pa, pb)
            if d > _TOUCH_TOL_MM:
                if min_gap is None or d < min_gap:
                    min_gap = d
    return min_gap


# ---------------------------------------------------------------------------
# Excellon Deep Extractor (LZ/TZ + G85 Slots + Plated/NPTH + Blind Spans)
# ---------------------------------------------------------------------------


class _DrillFeature:
    __slots__ = ("kind", "center", "end", "diameter_mm", "plated", "span")

    def __init__(
        self,
        *,
        kind: str,
        center: Point2D,
        diameter_mm: float,
        plated: bool,
        end: Point2D | None = None,
        span: tuple[int, int] | None = None,
    ) -> None:
        self.kind = kind
        self.center = center
        self.end = end
        self.diameter_mm = diameter_mm
        self.plated = plated
        self.span = span

    @property
    def shape(self) -> tuple[Any, ...]:
        if self.kind == "slot" and self.end is not None:
            return ("capsule", self.center, self.end, self.diameter_mm * 0.5)
        return ("circle", self.center, self.diameter_mm * 0.5)

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return _shape_bbox(self.shape)


def _decode_excellon_coord_mode(
    raw: str,
    units: str,
    int_digits: int | None,
    dec_digits: int | None,
    zero_mode: str,
) -> float:
    if "." in raw:
        return float(raw)
    if zero_mode == "LZ":
        # Leading zeros preserved, trailing zeros omitted -> pad right to int + dec
        sign = -1.0 if raw.startswith("-") else 1.0
        digits = raw[1:] if raw[0] in "+-" else raw
        int_d = int_digits if int_digits is not None else (2 if units == "INCH" else 3)
        dec_d = dec_digits if dec_digits is not None else (4 if units == "INCH" else 3)
        total = int_d + dec_d
        if len(digits) < total:
            digits = digits.ljust(total, "0")
        return sign * (int(digits) / (10**dec_d))
    return _decode_excellon_coord(raw, units, dec_digits)


def _extract_excellon_deep(
    text: str,
    filename: str,
    board_thickness_mm: float,
) -> tuple[DrillLayerAnalysis, list[_DrillFeature]]:
    syntax_errors: list[str] = []
    units = ""
    int_digits: int | None = None
    dec_digits: int | None = None
    zero_mode = "TZ"
    has_header = False
    has_eof = False
    in_header = False
    incremental = False

    tools: dict[int, float] = {}
    active_tool: int | None = None
    current_plated = "npth" not in filename.lower()
    span: tuple[int, int] | None = None
    m_blind = _BLIND_DRL_RE.match(Path(filename).name)
    if m_blind:
        span = (int(m_blind.group(1)), int(m_blind.group(2)))

    features: list[_DrillFeature] = []
    cur_x = 0.0
    cur_y = 0.0
    bbox_acc = _BBoxAccumulator()

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(";"):
            upper_c = line.upper()
            if "NON_PLATED" in upper_c or "NPTH" in upper_c:
                current_plated = False
            elif "PLATED" in upper_c or "PTH" in upper_c:
                current_plated = True
            continue

        upper = line.upper()
        if upper == "M48":
            has_header = True
            in_header = True
            continue
        if upper in ("%", "M95"):
            in_header = False
            continue
        if upper in ("M30", "M00"):
            has_eof = True
            continue
        if upper.startswith("METRIC") or upper == "M71":
            units = "METRIC"
            m_fmt = re.search(r"(0+)\.(0+)", upper)
            if m_fmt:
                int_digits = len(m_fmt.group(1))
                dec_digits = len(m_fmt.group(2))
            m_zm = _LEAD_ZERO_RE.search(upper)
            if m_zm:
                zero_mode = m_zm.group(0).upper()
            continue
        if upper.startswith("INCH") or upper == "M72":
            units = "INCH"
            m_fmt = re.search(r"(0+)\.(0+)", upper)
            if m_fmt:
                int_digits = len(m_fmt.group(1))
                dec_digits = len(m_fmt.group(2))
            m_zm = _LEAD_ZERO_RE.search(upper)
            if m_zm:
                zero_mode = m_zm.group(0).upper()
            continue
        if upper == "G90":
            incremental = False
            continue
        if upper == "G91":
            incremental = True
            continue
        if upper.startswith(("FMAT,", "ICI,", "VER,", "DETECT,", "ATC,")) or upper in (
            "G05",
            "G00",
            "G01",
            "G02",
            "G03",
            "M15",
            "M16",
            "M17",
            "R",
        ):
            continue

        m_tdef = _EXC_TOOL_DEF_RE.match(line)
        if m_tdef:
            tnum = int(m_tdef.group(1))
            diam = float(m_tdef.group(2))
            if not math.isfinite(diam) or diam <= 0.0:
                syntax_errors.append(f"Line {lineno}: Tool T{tnum:02d} has non-positive diameter {diam}")
            else:
                tools[tnum] = diam
                if not in_header:
                    active_tool = tnum
            continue

        m_tsel = _EXC_TOOL_SEL_RE.match(line)
        if m_tsel:
            tnum = int(m_tsel.group(1))
            if tnum == 0:
                active_tool = None
            elif tnum not in tools:
                syntax_errors.append(f"Line {lineno}: Undefined tool T{tnum:02d} selected")
                active_tool = None
            else:
                active_tool = tnum
            continue

        m_coord = _EXC_COORD_RE.match(line)
        if m_coord and (m_coord.group(1) is not None or m_coord.group(2) is not None):
            if active_tool is None:
                syntax_errors.append(f"Line {lineno}: Drill hit without an active defined tool: {line!r}")
            eff_units = units or "METRIC"
            unit_scale = _INCH_TO_MM if eff_units == "INCH" else 1.0
            if m_coord.group(1) is not None:
                vx = _decode_excellon_coord_mode(m_coord.group(1), eff_units, int_digits, dec_digits, zero_mode)
                cur_x = (cur_x + vx) if incremental else vx
            if m_coord.group(2) is not None:
                vy = _decode_excellon_coord_mode(m_coord.group(2), eff_units, int_digits, dec_digits, zero_mode)
                cur_y = (cur_y + vy) if incremental else vy
            bbox_acc.add(cur_x, cur_y)

            diam_mm = (tools.get(active_tool, 0.3) if active_tool is not None else 0.3) * unit_scale
            start_pt = Point2D(x=cur_x * unit_scale, y=cur_y * unit_scale)

            if m_coord.group(3) is not None or m_coord.group(4) is not None:
                sx = (
                    _decode_excellon_coord_mode(m_coord.group(3), eff_units, int_digits, dec_digits, zero_mode)
                    if m_coord.group(3) is not None
                    else cur_x
                )
                sy = (
                    _decode_excellon_coord_mode(m_coord.group(4), eff_units, int_digits, dec_digits, zero_mode)
                    if m_coord.group(4) is not None
                    else cur_y
                )
                if incremental:
                    sx = cur_x + sx if m_coord.group(3) is not None else cur_x
                    sy = cur_y + sy if m_coord.group(4) is not None else cur_y
                cur_x, cur_y = sx, sy
                bbox_acc.add(cur_x, cur_y)
                end_pt = Point2D(x=cur_x * unit_scale, y=cur_y * unit_scale)
                features.append(
                    _DrillFeature(
                        kind="slot",
                        center=start_pt,
                        end=end_pt,
                        diameter_mm=diam_mm,
                        plated=current_plated,
                        span=span,
                    )
                )
            else:
                features.append(
                    _DrillFeature(
                        kind="hit",
                        center=start_pt,
                        diameter_mm=diam_mm,
                        plated=current_plated,
                        span=span,
                    )
                )
            continue

        syntax_errors.append(f"Line {lineno}: Unrecognized Excellon command: {line!r}")

    if not has_header:
        syntax_errors.append("Excellon drill file is missing M48 header")
    if not has_eof:
        syntax_errors.append("Excellon drill file is missing M30 end-of-file command")

    unit_scale = _INCH_TO_MM if units == "INCH" else 1.0
    min_drill_mm = min(d * unit_scale for d in tools.values()) if tools else None
    max_ar = (board_thickness_mm / min_drill_mm) if (min_drill_mm and min_drill_mm > 0) else None
    plated_hits = sum(1 for f in features if f.plated)
    non_plated_hits = sum(1 for f in features if not f.plated)
    slot_count = sum(1 for f in features if f.kind == "slot")

    analysis = DrillLayerAnalysis(
        filename=filename,
        units=units,
        tool_count=len(tools),
        plated_hits=plated_hits,
        non_plated_hits=non_plated_hits,
        slot_count=slot_count,
        min_drill_mm=min_drill_mm,
        max_aspect_ratio=max_ar,
        duplicate_hits=0,
        bbox=bbox_acc.build(scale=unit_scale),
        syntax_errors=syntax_errors,
    )
    return analysis, features


# ---------------------------------------------------------------------------
# Outline Reconstruction Helper (Outer Polygon + Cutouts)
# ---------------------------------------------------------------------------


def _reconstruct_outline_loops(
    raw_prims: list[_GerberPrim],
    snap_tol: float = 1e-3,
) -> tuple[list[Point2D] | None, list[list[Point2D]], bool]:
    """Reconstruct (outer_polygon, cutout_polygons, has_open_segments) from outline Gerber primitives."""
    loops: list[list[Point2D]] = []
    segs: list[tuple[Point2D, Point2D]] = []

    for prim in raw_prims:
        if prim.kind == "region" and len(prim.polygon) >= 3:
            loops.append(prim.polygon)
        elif prim.kind == "segment" and prim.start is not None and prim.end is not None:
            if distance_point_to_point(prim.start, prim.end) > 1e-7:
                segs.append((prim.start, prim.end))

    has_open = False
    if segs:
        # Snap segment endpoints into canonical vertex nodes
        nodes: list[Point2D] = []

        def _get_node(pt: Point2D) -> int:
            for idx, existing in enumerate(nodes):
                if distance_point_to_point(pt, existing) <= snap_tol:
                    return idx
            nodes.append(pt)
            return len(nodes) - 1

        adj: dict[int, list[int]] = {}
        edges: list[tuple[int, int]] = []
        for a, b in segs:
            u = _get_node(a)
            v = _get_node(b)
            if u == v:
                continue
            adj.setdefault(u, []).append(v)
            adj.setdefault(v, []).append(u)
            edges.append((u, v))

        for nbrs in adj.values():
            if len(nbrs) != 2:
                has_open = True

        used_edges: set[int] = set()
        # Map undirected vertex pair -> edge indices
        edge_map: dict[tuple[int, int], list[int]] = {}
        for idx, (u, v) in enumerate(edges):
            key = (u, v) if u < v else (v, u)
            edge_map.setdefault(key, []).append(idx)

        for start_u in list(adj.keys()):
            for nxt_v in adj[start_u]:
                key0 = (start_u, nxt_v) if start_u < nxt_v else (nxt_v, start_u)
                avail0 = [ei for ei in edge_map.get(key0, []) if ei not in used_edges]
                if not avail0:
                    continue
                ring_vids = [start_u]
                prev_v = start_u
                cur_v = nxt_v
                used_edges.add(avail0[0])
                closed = False
                while True:
                    if cur_v == start_u:
                        closed = True
                        break
                    ring_vids.append(cur_v)
                    cands = adj.get(cur_v, [])
                    next_step: int | None = None
                    for cand in cands:
                        if cand == prev_v and len(cands) > 1:
                            continue
                        k = (cur_v, cand) if cur_v < cand else (cand, cur_v)
                        avail = [ei for ei in edge_map.get(k, []) if ei not in used_edges]
                        if avail:
                            used_edges.add(avail[0])
                            next_step = cand
                            break
                    if next_step is None:
                        break
                    prev_v, cur_v = cur_v, next_step
                if closed and len(ring_vids) >= 3:
                    poly = [nodes[vid] for vid in ring_vids]
                    if polygon_area(poly) > 1e-6:
                        loops.append(poly)
                else:
                    has_open = True

    if not loops:
        return None, [], has_open

    loops.sort(key=lambda ring: polygon_area(ring), reverse=True)
    outer = loops[0]
    cutouts: list[list[Point2D]] = []
    for sub in loops[1:]:
        # Verify strictly enclosed inside outer
        cx = sum(p.x for p in sub) / len(sub)
        cy = sum(p.y for p in sub) / len(sub)
        if point_in_polygon(Point2D(x=cx, y=cy), outer) or point_in_polygon(sub[0], outer):
            cutouts.append(sub)
    return outer, cutouts, has_open


def _shape_distance_to_polygon_edges(shape: tuple[Any, ...], ring: Sequence[Point2D]) -> float:
    n = len(ring)
    if n < 2:
        return float("inf")
    ring_list = list(ring)
    kind = shape[0]
    if kind == "circle":
        _, c, r = shape
        d = min(distance_point_to_segment(c, ring_list[i], ring_list[(i + 1) % n]) for i in range(n))
        return d - r
    if kind == "capsule":
        _, a, b, r = shape
        d = min(distance_segment_to_segment(a, b, ring_list[i], ring_list[(i + 1) % n]) for i in range(n))
        return d - r
    if kind == "polyline":
        _, pts, r = shape
        d = min(
            distance_segment_to_segment(pts[k], pts[k + 1], ring_list[i], ring_list[(i + 1) % n])
            for k in range(len(pts) - 1)
            for i in range(n)
        )
        return d - r
    _, verts = shape
    m = len(verts)
    return min(
        distance_segment_to_segment(verts[k], verts[(k + 1) % m], ring_list[i], ring_list[(i + 1) % n])
        for k in range(m)
        for i in range(n)
    )


def _check_shape_in_board_polygon(
    shape: tuple[Any, ...],
    outer: list[Point2D],
    cutouts: list[list[Point2D]],
) -> tuple[bool, float]:
    """Return (strictly_inside_outer_and_outside_cutouts, min_edge_clearance_mm)."""
    pts_to_check: list[Point2D]
    kind = shape[0]
    if kind == "circle":
        pts_to_check = [shape[1]]
    elif kind == "capsule":
        pts_to_check = [shape[1], shape[2]]
    elif kind == "polyline":
        pts_to_check = list(shape[1])
    else:
        pts_to_check = list(shape[1])

    for pt in pts_to_check:
        if not point_in_polygon(pt, outer, tol=1e-5):
            return False, -1.0
        for cut in cutouts:
            if point_in_polygon(pt, cut, tol=1e-5):
                return False, -1.0

    # Also verify polygon edges don't cross outer or cutout boundaries
    if kind == "polygon":
        verts = shape[1]
        m = len(verts)
        for ring in [outer, *cutouts]:
            nr = len(ring)
            for k in range(m):
                a1, a2 = verts[k], verts[(k + 1) % m]
                for i in range(nr):
                    if segments_intersect(a1, a2, ring[i], ring[(i + 1) % nr], tol=1e-7):
                        d_edge = _shape_distance_to_polygon_edges(shape, ring)
                        if d_edge < -1e-5:
                            return False, d_edge

    min_d = _shape_distance_to_polygon_edges(shape, outer)
    for cut in cutouts:
        d_cut = _shape_distance_to_polygon_edges(shape, cut)
        if d_cut < min_d:
            min_d = d_cut
    if min_d < -1e-5:
        return False, min_d
    return True, min_d


# ---------------------------------------------------------------------------
# Fab Capability Tier Classifier
# ---------------------------------------------------------------------------


def _classify_fab_tier(
    *,
    min_trace_width_mm: float | None,
    min_space_mm: float | None,
    min_drill_mm: float | None,
    min_annular_ring_mm: float | None,
    min_mask_bridge_mm: float | None,
    max_aspect_ratio: float | None,
    has_beyond_errors: bool,
) -> FabTier:
    if has_beyond_errors:
        return FabTier.BEYOND_CAPABILITY

    std = FabCapabilityProfile.standard()
    prec = FabCapabilityProfile.precision()

    # Check if strictly below commercial advanced feasibility
    if (
        (min_trace_width_mm is not None and min_trace_width_mm < 0.06 - _EPS)
        or (min_space_mm is not None and min_space_mm < 0.06 - _EPS)
        or (min_drill_mm is not None and min_drill_mm < 0.10 - _EPS)
        or (min_annular_ring_mm is not None and min_annular_ring_mm < 0.03 - _EPS)
        or (max_aspect_ratio is not None and max_aspect_ratio > 14.0 + _EPS)
    ):
        return FabTier.BEYOND_CAPABILITY

    # Check if below precision limits (advanced tier)
    if (
        (min_trace_width_mm is not None and min_trace_width_mm < prec.min_trace_width_mm - _EPS)
        or (min_space_mm is not None and min_space_mm < prec.min_trace_space_mm - _EPS)
        or (min_drill_mm is not None and min_drill_mm < prec.min_via_drill_mm - _EPS)
        or (min_annular_ring_mm is not None and min_annular_ring_mm < prec.min_annular_ring_mm - _EPS)
        or (min_mask_bridge_mm is not None and min_mask_bridge_mm < prec.min_solder_mask_bridge_mm - _EPS)
        or (max_aspect_ratio is not None and max_aspect_ratio > prec.max_drill_aspect_ratio + _EPS)
    ):
        return FabTier.ADVANCED

    # Check if requires precision tier
    if (
        (min_trace_width_mm is not None and min_trace_width_mm < std.min_trace_width_mm - _EPS)
        or (min_space_mm is not None and min_space_mm < std.min_trace_space_mm - _EPS)
        or (min_drill_mm is not None and min_drill_mm < std.min_via_drill_mm - _EPS)
        or (min_annular_ring_mm is not None and min_annular_ring_mm < std.min_annular_ring_mm - _EPS)
        or (min_mask_bridge_mm is not None and min_mask_bridge_mm < std.min_solder_mask_bridge_mm - _EPS)
        or (max_aspect_ratio is not None and max_aspect_ratio > std.max_drill_aspect_ratio + _EPS)
    ):
        return FabTier.PRECISION

    return FabTier.STANDARD


# ---------------------------------------------------------------------------
# DFM101 - DFM114: Deep Gerber, Excellon & BOM/CPL Bundle Review
# ---------------------------------------------------------------------------


def _eff_limit(override: float | None, default_val: float) -> float:
    return default_val if override is None else override


def _is_pad_sized_standalone_region(prim: _GerberPrim) -> bool:
    """Detect rotated SMD pads emitted as G36/G37 polygons rather than copper pours."""
    if prim.kind != "region" or prim.is_pour_region or prim.holes:
        return False
    bx0, by0, bx1, by1 = prim.bbox
    w = bx1 - bx0
    h = by1 - by0
    if w > 12.0 or h > 12.0:
        return False
    area = polygon_area(prim.polygon)
    return 1e-4 < area <= 36.0


def _detect_acid_traps_in_segments(
    segments: list[_GerberPrim],
    enclosing_pads: list[_GerberPrim],
    min_acute_deg: float,
) -> list[tuple[Point2D, float]]:
    """Detect acute interior angles (< min_acute_deg) between copper trace segments."""
    if len(segments) < 2:
        return []

    pad_grid = _SpatialGrid(_SPATIAL_CELL_MM)
    for idx, pad in enumerate(enclosing_pads):
        pad_grid.insert(idx, pad.bbox)

    def _vertex_inside_pad(pt: Point2D, probe: Point2D) -> bool:
        for idx in pad_grid.query((pt.x, pt.y, pt.x, pt.y), pad=0.05):
            p = enclosing_pads[idx]
            if _point_in_prim(pt, p, tol=1e-4) and _point_in_prim(probe, p, tol=1e-4):
                return True
        return False

    # Cluster endpoints within 1e-3 mm
    nodes: list[Point2D] = []
    node_grid = _SpatialGrid(0.5)

    def _node_id(pt: Point2D) -> int:
        for nid in node_grid.query((pt.x, pt.y, pt.x, pt.y), pad=2e-3):
            if distance_point_to_point(pt, nodes[nid]) <= 1e-3:
                return nid
        nid = len(nodes)
        nodes.append(pt)
        node_grid.insert(nid, (pt.x, pt.y, pt.x, pt.y))
        return nid

    incident: dict[int, list[tuple[Point2D, _GerberPrim]]] = {}
    for seg in segments:
        if seg.start is None or seg.end is None:
            continue
        if distance_point_to_point(seg.start, seg.end) <= 1e-5:
            continue
        u = _node_id(seg.start)
        v = _node_id(seg.end)
        if u == v:
            continue
        incident.setdefault(u, []).append((seg.end, seg))
        incident.setdefault(v, []).append((seg.start, seg))

    findings: list[tuple[Point2D, float]] = []
    for nid, arms in incident.items():
        if len(arms) < 2:
            continue
        vx = nodes[nid]
        for i in range(len(arms)):
            p1, s1 = arms[i]
            d1x, d1y = p1.x - vx.x, p1.y - vx.y
            l1 = math.hypot(d1x, d1y)
            if l1 <= 1e-9:
                continue
            u1x, u1y = d1x / l1, d1y / l1
            for j in range(i + 1, len(arms)):
                p2, s2 = arms[j]
                if s1.is_arc_chord and s2.is_arc_chord and s1.arc_id == s2.arc_id:
                    continue
                d2x, d2y = p2.x - vx.x, p2.y - vx.y
                l2 = math.hypot(d2x, d2y)
                if l2 <= 1e-9:
                    continue
                u2x, u2y = d2x / l2, d2y / l2
                # Compute interior angle theta = acos(dot(d1, d2)) where d1=-travel1, d2=travel2
                dot = max(-1.0, min(1.0, u1x * u2x + u1y * u2y))
                theta_deg = math.degrees(math.acos(dot))
                if theta_deg < min_acute_deg - 1e-4:
                    bx, by = u1x + u2x, u1y + u2y
                    bl = math.hypot(bx, by)
                    probe = (
                        Point2D(x=vx.x + 0.05 * (bx / bl), y=vx.y + 0.05 * (by / bl))
                        if bl > 1e-9
                        else vx
                    )
                    if not _vertex_inside_pad(vx, probe):
                        findings.append((vx, theta_deg))

    # Also detect mid-segment T-junctions where one segment's endpoint lands on another segment's interior
    seg_grid = _SpatialGrid(_SPATIAL_CELL_MM)
    valid_segs: list[_GerberPrim] = []
    for seg in segments:
        if seg.start is None or seg.end is None:
            continue
        if distance_point_to_point(seg.start, seg.end) <= 1e-5:
            continue
        idx = len(valid_segs)
        valid_segs.append(seg)
        seg_grid.insert(idx, (min(seg.start.x, seg.end.x), min(seg.start.y, seg.end.y), max(seg.start.x, seg.end.x), max(seg.start.y, seg.end.y)))

    for idx_a, sa in enumerate(valid_segs):
        assert sa.start is not None and sa.end is not None
        for pt, other_end in ((sa.start, sa.end), (sa.end, sa.start)):
            dax, day = other_end.x - pt.x, other_end.y - pt.y
            la = math.hypot(dax, day)
            if la <= 1e-9:
                continue
            uax, uay = dax / la, day / la
            for idx_b in seg_grid.query((pt.x, pt.y, pt.x, pt.y), pad=2e-3):
                if idx_b == idx_a:
                    continue
                sb = valid_segs[idx_b]
                assert sb.start is not None and sb.end is not None
                if sa.is_arc_chord and sb.is_arc_chord and sa.arc_id == sb.arc_id:
                    continue
                if distance_point_to_point(pt, sb.start) <= 1e-3 or distance_point_to_point(pt, sb.end) <= 1e-3:
                    continue
                if distance_point_to_segment(pt, sb.start, sb.end) > 1e-3:
                    continue
                # T-junction at interior point pt of sb: check both outgoing arms (pt -> sb.start) and (pt -> sb.end)
                db1x, db1y = sb.start.x - pt.x, sb.start.y - pt.y
                lb1 = math.hypot(db1x, db1y)
                db2x, db2y = sb.end.x - pt.x, sb.end.y - pt.y
                lb2 = math.hypot(db2x, db2y)
                if lb1 <= 1e-9 or lb2 <= 1e-9:
                    continue
                ub1x, ub1y = db1x / lb1, db1y / lb1
                ub2x, ub2y = db2x / lb2, db2y / lb2
                t1 = math.degrees(math.acos(max(-1.0, min(1.0, uax * ub1x + uay * ub1y))))
                t2 = math.degrees(math.acos(max(-1.0, min(1.0, uax * ub2x + uay * ub2y))))
                acute_ang, arm_ux, arm_uy = (t1, ub1x, ub1y) if t1 <= t2 else (t2, ub2x, ub2y)
                if acute_ang < min_acute_deg - 1e-4:
                    bx, by = uax + arm_ux, uay + arm_uy
                    bl = math.hypot(bx, by)
                    probe = (
                        Point2D(x=pt.x + 0.05 * (bx / bl), y=pt.y + 0.05 * (by / bl))
                        if bl > 1e-9
                        else pt
                    )
                    if not _vertex_inside_pad(pt, probe):
                        findings.append((pt, acute_ang))
    return findings


def review_manufacturing_bundle(
    output_dir: str | Path,
    rules: DeepDfmRules | None = None,
    profile: FabCapabilityProfile | None = None,
) -> PrototypeReviewReport:
    """Perform deep RS-274X, Excellon, and BOM/CPL prototype manufacturing verification (DFM101-DFM114)."""
    dir_path = Path(output_dir)
    if not dir_path.exists() or not dir_path.is_dir():
        raise ValidationError(
            f"Manufacturing output directory does not exist: {dir_path}",
            details={"output_dir": str(dir_path)},
        )

    eff_profile = profile if profile is not None else FabCapabilityProfile.standard()
    eff_rules = rules if rules is not None else DeepDfmRules()

    min_trace_w = _eff_limit(eff_rules.min_trace_width_mm, eff_profile.min_trace_width_mm)
    min_trace_sp = _eff_limit(eff_rules.min_trace_space_mm, eff_profile.min_trace_space_mm)
    min_drill_lim = _eff_limit(eff_rules.min_drill_mm, eff_profile.min_via_drill_mm)
    min_annular_lim = _eff_limit(eff_rules.min_annular_ring_mm, eff_profile.min_annular_ring_mm)
    min_mask_bridge_lim = _eff_limit(eff_rules.min_solder_mask_bridge_mm, eff_profile.min_solder_mask_bridge_mm)
    min_hole_hole_lim = _eff_limit(eff_rules.min_hole_to_hole_mm, eff_profile.min_hole_to_hole_mm)
    min_npth_cu_lim = _eff_limit(eff_rules.min_npth_to_copper_mm, eff_profile.min_npth_to_copper_mm)
    min_edge_lim = _eff_limit(eff_rules.min_board_edge_clearance_mm, eff_profile.min_board_edge_clearance_mm)

    issues: list[DeepDfmIssue] = []
    gerber_layers: list[GerberGeometryLayer] = []
    drill_layers: list[DrillLayerAnalysis] = []

    entries = sorted((p for p in dir_path.iterdir() if p.is_file()), key=lambda p: p.name.lower())
    gerber_paths: list[Path] = []
    drill_paths: list[Path] = []
    bom_path: Path | None = None
    cpl_path: Path | None = None

    for p in entries:
        ext = p.suffix.lower()
        nl = p.name.lower()
        if ext in _GERBER_EXTENSIONS:
            gerber_paths.append(p)
        elif ext in _EXCELLON_EXTENSIONS:
            drill_paths.append(p)
        elif nl == "bom.csv":
            bom_path = p
        elif nl == "cpl.csv":
            cpl_path = p

    # Parse all Gerber layers
    raw_by_file: dict[str, tuple[GerberGeometryLayer, list[_GerberPrim], str]] = {}
    by_ext: dict[str, tuple[GerberGeometryLayer, list[_GerberPrim], str]] = {}

    for gpath in gerber_paths:
        content = gpath.read_text(encoding="utf-8")
        ginfo, gprims, ip = _extract_gerber_internal(content, filename=gpath.name)
        raw_by_file[gpath.name] = (ginfo, gprims, ip)
        by_ext[gpath.suffix.lower()] = (ginfo, gprims, ip)

        for err in ginfo.syntax_errors:
            issues.append(
                DeepDfmIssue(
                    code="DFM001",
                    severity="ERROR",
                    category="gerber",
                    file=gpath.name,
                    layer=ginfo.role,
                    message=err,
                )
            )
        if "M02*" not in content and "M00*" not in content:
            issues.append(
                DeepDfmIssue(
                    code="DFM002",
                    severity="ERROR",
                    category="gerber",
                    file=gpath.name,
                    layer=ginfo.role,
                    message="Gerber file is missing M02* end-of-file command",
                )
            )

    # DFM101: Reconstruct complex outline + cutouts
    outline_entry = by_ext.get(".gko") or by_ext.get(".gm1")
    outer_poly: list[Point2D] | None = None
    cutout_polys: list[list[Point2D]] = []
    board_w: float | None = None
    board_h: float | None = None

    if outline_entry is None:
        if eff_rules.require_outline:
            issues.append(
                DeepDfmIssue(
                    code="DFM101",
                    severity="ERROR",
                    category="outline",
                    file="",
                    message="Missing board outline Gerber file (.GKO / .GM1)",
                    recommendation="Define a closed board outline before manufacturing export.",
                )
            )
    else:
        oinfo, oprims, _ = outline_entry
        outer_poly, cutout_polys, has_open = _reconstruct_outline_loops(oprims)
        if outer_poly is None or has_open or polygon_area(outer_poly) <= 1e-6:
            if eff_rules.require_outline:
                issues.append(
                    DeepDfmIssue(
                        code="DFM101",
                        severity="ERROR",
                        category="outline",
                        file=oinfo.filename,
                        layer="outline",
                        message=(
                            "Board outline (.GKO/.GM1) is open, unclosed, or has zero area"
                            if (has_open or outer_poly is not None)
                            else "Board outline (.GKO/.GM1) contains no valid closed polygon loop"
                        ),
                        recommendation="Ensure board outline and internal cutouts form closed loops.",
                    )
                )
        else:
            xs = [p.x for p in outer_poly]
            ys = [p.y for p in outer_poly]
            board_w = max(xs) - min(xs)
            board_h = max(ys) - min(ys)

    # Resolve effective dark primitives per Gerber layer
    resolved_by_ext: dict[str, list[_GerberPrim]] = {}
    resolved_by_file: dict[str, list[_GerberPrim]] = {}
    copper_exts_present: set[str] = set()
    min_trace_observed: float | None = None
    min_space_observed: float | None = None
    min_mask_bridge_observed: float | None = None

    for gpath in gerber_paths:
        ext = gpath.suffix.lower()
        ginfo, gprims, ip = raw_by_file[gpath.name]
        resolved = _resolve_effective_dark_primitives(
            gprims,
            image_polarity=ip,
            neg_plane_outline=outer_poly,
        )
        resolved_by_file[gpath.name] = resolved
        resolved_by_ext[ext] = resolved

        if ext in _COPPER_GERBER_EXTENSIONS:
            copper_exts_present.add(ext)
            if ginfo.min_trace_width_mm is not None:
                if min_trace_observed is None or ginfo.min_trace_width_mm < min_trace_observed:
                    min_trace_observed = ginfo.min_trace_width_mm

            # DFM103: Gerber drawn trace width
            if eff_rules.check_gerber_geometry:
                reported_seg_widths = 0
                for seg in gprims:
                    if seg.kind == "segment" and seg.polarity == "LPD" and seg.width_mm > 0.0:
                        if seg.width_mm < min_trace_w - 1e-6:
                            if reported_seg_widths < 20:
                                issues.append(
                                    DeepDfmIssue(
                                        code="DFM103",
                                        severity="ERROR",
                                        category="gerber",
                                        file=ginfo.filename,
                                        layer=ginfo.role,
                                        location=seg.start if seg.start is not None else seg.center,
                                        measured_mm=seg.width_mm,
                                        limit_mm=min_trace_w,
                                        message=(
                                            f"Gerber drawn trace width {seg.width_mm:.4f} mm is below "
                                            f"limit {min_trace_w:.4f} mm"
                                        ),
                                        recommendation=f"Widen traces to >= {min_trace_w:.3f} mm.",
                                    )
                                )
                            reported_seg_widths += 1

                # DFM104: Copper-to-copper spacing (after painter's-algorithm boolean & touch grouping)
                if resolved:
                    _group_touching_primitives(resolved)
                    c_grid = _SpatialGrid(_SPATIAL_CELL_MM)
                    for idx, p in enumerate(resolved):
                        c_grid.insert(idx, p.bbox)
                    layer_min_sp: float | None = None
                    reported_pairs: set[tuple[int, int]] = set()
                    for i, pa in enumerate(resolved):
                        for j in c_grid.query(pa.bbox, pad=max(min_trace_sp, 1.0)):
                            if j <= i or pa.group_id == resolved[j].group_id:
                                continue
                            pb = resolved[j]
                            if not _bboxes_within(pa.bbox, pb.bbox, max(min_trace_sp, 1.0)):
                                continue
                            d = _prim_distance(pa, pb)
                            if d <= _TOUCH_TOL_MM:
                                continue
                            if layer_min_sp is None or d < layer_min_sp:
                                layer_min_sp = d
                            if d < min_trace_sp - 1e-6:
                                gkey = (min(pa.group_id, pb.group_id), max(pa.group_id, pb.group_id))
                                if gkey not in reported_pairs and len(reported_pairs) < 20:
                                    reported_pairs.add(gkey)
                                    issues.append(
                                        DeepDfmIssue(
                                            code="DFM104",
                                            severity="ERROR",
                                            category="copper",
                                            file=ginfo.filename,
                                            layer=ginfo.role,
                                            location=pa.start if pa.start is not None else pa.center,
                                            measured_mm=d,
                                            limit_mm=min_trace_sp,
                                            message=(
                                                f"Gerber copper-to-copper spacing {d:.4f} mm is below "
                                                f"limit {min_trace_sp:.4f} mm"
                                            ),
                                            recommendation=f"Increase copper spacing to >= {min_trace_sp:.3f} mm.",
                                        )
                                    )
                    ginfo.min_spacing_mm = layer_min_sp
                    if layer_min_sp is not None:
                        if min_space_observed is None or layer_min_sp < min_space_observed:
                            min_space_observed = layer_min_sp

                # DFM102: Copper containment inside outer polygon & outside cutouts
                if outer_poly is not None:
                    reported_out = 0
                    for dp in resolved:
                        if dp.is_synthesized_plane:
                            continue
                        inside, edge_d = _check_shape_in_board_polygon(dp.shape, outer_poly, cutout_polys)
                        if (not inside) or (edge_d < min_edge_lim - 1e-6):
                            if reported_out < 15:
                                issues.append(
                                    DeepDfmIssue(
                                        code="DFM102",
                                        severity="ERROR",
                                        category="outline",
                                        file=ginfo.filename,
                                        layer=ginfo.role,
                                        location=dp.start if dp.start is not None else dp.center,
                                        measured_mm=edge_d,
                                        limit_mm=min_edge_lim,
                                        message=(
                                            f"Copper feature violates board outline/cutout containment "
                                            f"(edge clearance {edge_d:.4f} mm < {min_edge_lim:.4f} mm)"
                                        ),
                                        recommendation="Pull copper away from board outline and internal cutouts.",
                                    )
                                )
                            reported_out += 1

                # DFM113: Acid traps in Gerber copper
                if eff_rules.check_acid_traps:
                    trace_segs = [p for p in gprims if p.kind == "segment" and p.polarity == "LPD"]
                    pad_prims = [
                        p
                        for p in resolved
                        if p.kind == "flash" or _is_pad_sized_standalone_region(p) or p.is_pour_region
                    ]
                    traps = _detect_acid_traps_in_segments(
                        trace_segs, pad_prims, eff_profile.min_acute_angle_deg
                    )
                    for loc, ang in traps[:15]:
                        issues.append(
                            DeepDfmIssue(
                                code="DFM113",
                                severity="WARNING",
                                category="copper",
                                file=ginfo.filename,
                                layer=ginfo.role,
                                location=loc,
                                measured_mm=ang,
                                limit_mm=eff_profile.min_acute_angle_deg,
                                message=(
                                    f"Acute copper junction ({ang:.1f} deg < "
                                    f"{eff_profile.min_acute_angle_deg:.1f} deg) creates potential acid trap"
                                ),
                                recommendation="Use >= 45 deg mitered bends or widen junction angle.",
                            )
                        )

        gerber_layers.append(ginfo)

    # DFM112: Multi-layer pairing completeness
    inner_exts = sorted(ext for ext in copper_exts_present if ext in (".g1", ".g2", ".g3", ".g4", ".g5", ".g6"))
    if inner_exts:
        expected_pairs = {".g1", ".g2"}
        if any(e in inner_exts for e in (".g3", ".g4")):
            expected_pairs.update({".g3", ".g4"})
        if any(e in inner_exts for e in (".g5", ".g6")):
            expected_pairs.update({".g5", ".g6"})
        missing_inner = sorted(expected_pairs - set(inner_exts))
        for miss in missing_inner:
            issues.append(
                DeepDfmIssue(
                    code="DFM112",
                    severity="ERROR",
                    category="stackup",
                    file=miss,
                    message=f"Incomplete inner copper layer pair: missing {miss.upper()} for paired stackup",
                    recommendation="Export balanced 4-layer (.G1/.G2) or 6-layer (.G1-.G4) copper Gerbers.",
                )
            )

    # DFM105: Solder mask bridge / dam width (.GTS, .GBS)
    if eff_rules.check_solder_mask_bridge:
        for mask_ext, role_name in ((".gts", "top_mask"), (".gbs", "bottom_mask")):
            entry = by_ext.get(mask_ext)
            if entry is None:
                continue
            minfo, _, _ = entry
            mprims = resolved_by_ext.get(mask_ext, [])
            m_grid = _SpatialGrid(_SPATIAL_CELL_MM)
            for idx, mp in enumerate(mprims):
                m_grid.insert(idx, mp.bbox)
            reported_bridges = 0
            for i, ma in enumerate(mprims):
                for j in m_grid.query(ma.bbox, pad=max(min_mask_bridge_lim, 0.5)):
                    if j <= i:
                        continue
                    mb = mprims[j]
                    if not _bboxes_within(ma.bbox, mb.bbox, max(min_mask_bridge_lim, 0.5)):
                        continue
                    d = _prim_distance(ma, mb)
                    if d <= 1e-6:
                        continue
                    if min_mask_bridge_observed is None or d < min_mask_bridge_observed:
                        min_mask_bridge_observed = d
                    if d < min_mask_bridge_lim - 1e-6:
                        if reported_bridges < 20:
                            issues.append(
                                DeepDfmIssue(
                                    code="DFM105",
                                    severity="ERROR",
                                    category="mask",
                                    file=minfo.filename,
                                    layer=role_name,
                                    location=ma.center,
                                    measured_mm=d,
                                    limit_mm=min_mask_bridge_lim,
                                    message=(
                                        f"Solder mask bridge width {d:.4f} mm is below "
                                        f"limit {min_mask_bridge_lim:.4f} mm"
                                    ),
                                    recommendation="Reduce solder mask expansion or increase pad spacing.",
                                )
                            )
                        reported_bridges += 1

    # DFM106: Silkscreen over solder mask openings (.GTO vs .GTS, .GBO vs .GBS)
    if eff_rules.check_silk_over_mask:
        for silk_ext, mask_ext, role_name in (
            (".gto", ".gts", "top_silk"),
            (".gbo", ".gbs", "bottom_silk"),
        ):
            s_entry = by_ext.get(silk_ext)
            m_entry = by_ext.get(mask_ext)
            if s_entry is None or m_entry is None:
                continue
            sinfo, _, _ = s_entry
            sprims = resolved_by_ext.get(silk_ext, [])
            mprims = resolved_by_ext.get(mask_ext, [])
            if not sprims or not mprims:
                continue
            m_grid = _SpatialGrid(_SPATIAL_CELL_MM)
            for idx, mp in enumerate(mprims):
                m_grid.insert(idx, mp.bbox)
            reported_silk = 0
            for sp in sprims:
                for idx in m_grid.query(sp.bbox, pad=1e-4):
                    mp = mprims[idx]
                    if _shape_to_prim_distance(sp.shape, mp) <= 1e-6:
                        if reported_silk < 20:
                            issues.append(
                                DeepDfmIssue(
                                    code="DFM106",
                                    severity="WARNING",
                                    category="silkscreen",
                                    file=sinfo.filename,
                                    layer=role_name,
                                    location=sp.center,
                                    message="Silkscreen feature overlaps exposed solder mask opening",
                                    recommendation="Move silkscreen legend outside solder mask openings.",
                                )
                            )
                        reported_silk += 1
                        break

    # Extract Excellon drill layers & features
    all_drills: list[tuple[str, _DrillFeature]] = []
    min_drill_observed: float | None = None
    max_aspect_observed: float | None = None
    total_drills = 0
    plated_drills = 0
    non_plated_drills = 0
    blind_drills = 0

    for dpath in drill_paths:
        content = dpath.read_text(encoding="utf-8")
        dinfo, dfeats = _extract_excellon_deep(
            content, dpath.name, eff_profile.board_thickness_mm
        )
        for err in dinfo.syntax_errors:
            issues.append(
                DeepDfmIssue(
                    code="DFM001" if "M48" in err or "Tool" in err or "Unrecognized" in err or "active" in err else "DFM002",
                    severity="ERROR",
                    category="drill",
                    file=dpath.name,
                    message=err,
                )
            )
        if dinfo.min_drill_mm is not None:
            if min_drill_observed is None or dinfo.min_drill_mm < min_drill_observed:
                min_drill_observed = dinfo.min_drill_mm
        if dinfo.max_aspect_ratio is not None:
            if max_aspect_observed is None or dinfo.max_aspect_ratio > max_aspect_observed:
                max_aspect_observed = dinfo.max_aspect_ratio

        # DFM111: Drill aspect ratio & minimum drill diameter
        for feat in dfeats:
            total_drills += 1
            if feat.plated:
                plated_drills += 1
            else:
                non_plated_drills += 1
            if feat.span is not None:
                blind_drills += 1
            all_drills.append((dpath.name, feat))

            ar = eff_profile.board_thickness_mm / feat.diameter_mm
            if ar > eff_profile.max_drill_aspect_ratio + 1e-6:
                issues.append(
                    DeepDfmIssue(
                        code="DFM111",
                        severity="ERROR",
                        category="drill",
                        file=dpath.name,
                        location=feat.center,
                        measured_mm=ar,
                        limit_mm=eff_profile.max_drill_aspect_ratio,
                        message=(
                            f"Drill aspect ratio {ar:.2f}:1 (hole {feat.diameter_mm:.3f} mm in "
                            f"{eff_profile.board_thickness_mm:.2f} mm board) exceeds "
                            f"{eff_profile.max_drill_aspect_ratio:.1f}:1"
                        ),
                        recommendation="Increase drill diameter or reduce board thickness.",
                    )
                )
            if feat.diameter_mm < min_drill_lim - 1e-6:
                issues.append(
                    DeepDfmIssue(
                        code="DFM005",
                        severity="ERROR",
                        category="drill",
                        file=dpath.name,
                        location=feat.center,
                        measured_mm=feat.diameter_mm,
                        limit_mm=min_drill_lim,
                        message=(
                            f"Drill diameter {feat.diameter_mm:.4f} mm is below limit "
                            f"{min_drill_lim:.4f} mm"
                        ),
                    )
                )

            # DFM102: Drill containment inside outer polygon & outside cutouts
            if outer_poly is not None:
                inside, edge_d = _check_shape_in_board_polygon(feat.shape, outer_poly, cutout_polys)
                if (not inside) or (edge_d < min_edge_lim - 1e-6):
                    issues.append(
                        DeepDfmIssue(
                            code="DFM102",
                            severity="ERROR",
                            category="outline",
                            file=dpath.name,
                            location=feat.center,
                            measured_mm=edge_d,
                            limit_mm=min_edge_lim,
                            message=(
                                f"Drill/slot violates board outline/cutout clearance "
                                f"({edge_d:.4f} mm < {min_edge_lim:.4f} mm)"
                            ),
                        )
                    )

            # DFM112: Validate blind drill span endpoints
            if feat.span is not None:
                s_id, e_id = feat.span
                s_ext = _LAYER_ID_TO_EXT.get(s_id)
                e_ext = _LAYER_ID_TO_EXT.get(e_id)
                if s_ext not in copper_exts_present or e_ext not in copper_exts_present:
                    issues.append(
                        DeepDfmIssue(
                            code="DFM112",
                            severity="ERROR",
                            category="stackup",
                            file=dpath.name,
                            location=feat.center,
                            message=(
                                f"Blind/buried drill span ({s_id}, {e_id}) references missing "
                                f"copper Gerber layer(s)"
                            ),
                        )
                    )

        drill_layers.append(dinfo)

    # DFM110: Hole-to-hole wall clearance & duplicate hits
    if all_drills:
        d_grid = _SpatialGrid(_SPATIAL_CELL_MM)
        for idx, (_, feat) in enumerate(all_drills):
            d_grid.insert(idx, feat.bbox)
        dup_by_file: dict[str, int] = {}
        for i, (fname_a, fa) in enumerate(all_drills):
            for j in d_grid.query(fa.bbox, pad=max(min_hole_hole_lim, 0.5)):
                if j <= i:
                    continue
                fname_b, fb = all_drills[j]
                if not _bboxes_within(fa.bbox, fb.bbox, max(min_hole_hole_lim, 0.5)):
                    continue
                is_dup = (
                    fa.kind == fb.kind == "hit"
                    and distance_point_to_point(fa.center, fb.center) < 0.02
                ) or (
                    fa.kind == fb.kind == "slot"
                    and fa.end is not None
                    and fb.end is not None
                    and distance_point_to_point(fa.center, fb.center) < 0.02
                    and distance_point_to_point(fa.end, fb.end) < 0.02
                )
                if is_dup:
                    dup_by_file[fname_a] = dup_by_file.get(fname_a, 0) + 1
                    issues.append(
                        DeepDfmIssue(
                            code="DFM110",
                            severity="ERROR",
                            category="drill",
                            file=fname_a,
                            location=fa.center,
                            measured_mm=0.0,
                            limit_mm=min_hole_hole_lim,
                            message=f"Duplicate overlapping drill hit at ({fa.center.x:.3f}, {fa.center.y:.3f})",
                            recommendation="Remove redundant drill hit.",
                        )
                    )
                    continue
                wall_d = distance_between_shapes(fa.shape, fb.shape)
                if wall_d < min_hole_hole_lim - 1e-6:
                    issues.append(
                        DeepDfmIssue(
                            code="DFM110",
                            severity="ERROR",
                            category="drill",
                            file=fname_a,
                            location=fa.center,
                            measured_mm=wall_d,
                            limit_mm=min_hole_hole_lim,
                            message=(
                                f"Hole-to-hole wall clearance {wall_d:.4f} mm is below "
                                f"limit {min_hole_hole_lim:.4f} mm"
                            ),
                            recommendation=f"Separate drill holes by >= {min_hole_hole_lim:.3f} mm wall.",
                        )
                    )
        for dl in drill_layers:
            dl.duplicate_hits = dup_by_file.get(dl.filename, 0)

    # DFM109: NPTH & G85 slot-to-copper clearance (against boolean-resolved copper)
    npth_drills = [(fname, f) for fname, f in all_drills if not f.plated]
    if npth_drills:
        for ext in sorted(copper_exts_present):
            cprims = resolved_by_ext.get(ext, [])
            if not cprims:
                continue
            cinfo = by_ext[ext][0]
            c_grid = _SpatialGrid(_SPATIAL_CELL_MM)
            for idx, cp in enumerate(cprims):
                c_grid.insert(idx, cp.bbox)
            for fname, feat in npth_drills:
                for idx in c_grid.query(feat.bbox, pad=max(min_npth_cu_lim, 0.5)):
                    cp = cprims[idx]
                    d = _shape_to_prim_distance(feat.shape, cp)
                    if d < min_npth_cu_lim - 1e-6:
                        issues.append(
                            DeepDfmIssue(
                                code="DFM109",
                                severity="ERROR",
                                category="drill",
                                file=fname,
                                layer=cinfo.role,
                                location=feat.center,
                                measured_mm=d,
                                limit_mm=min_npth_cu_lim,
                                message=(
                                    f"NPTH/slot-to-copper clearance {d:.4f} mm on {cinfo.filename} "
                                    f"is below limit {min_npth_cu_lim:.4f} mm"
                                ),
                                recommendation=f"Keep copper >= {min_npth_cu_lim:.3f} mm from NPTH/slots.",
                            )
                        )
                        break

    # DFM107: Solder mask registration coverage (cross-referencing .drl for tented vias vs undrilled/rotated pads)
    plated_drill_pts = [f.center for _, f in all_drills if f.plated]
    drill_pt_grid = _SpatialGrid(_SPATIAL_CELL_MM)
    for idx, pt in enumerate(plated_drill_pts):
        drill_pt_grid.insert(idx, (pt.x, pt.y, pt.x, pt.y))

    def _has_plated_drill_inside(prim: _GerberPrim, tol: float = 0.05) -> bool:
        for idx in drill_pt_grid.query(prim.bbox, pad=tol):
            pt = plated_drill_pts[idx]
            if distance_point_to_point(pt, prim.center) <= tol or _point_in_prim(pt, prim, tol=1e-4):
                return True
        return False

    for cu_ext, mask_ext, role_label in (
        (".gtl", ".gts", "top_mask"),
        (".gbl", ".gbs", "bottom_mask"),
    ):
        if cu_ext not in copper_exts_present:
            continue
        cu_info = by_ext[cu_ext][0]
        cu_prims = resolved_by_ext.get(cu_ext, [])
        pad_candidates = [
            p for p in cu_prims if p.kind == "flash" or _is_pad_sized_standalone_region(p)
        ]
        if not pad_candidates:
            continue
        mask_entry = by_ext.get(mask_ext)
        if mask_entry is None:
            has_undrilled = any(not _has_plated_drill_inside(p) for p in pad_candidates)
            if has_undrilled:
                issues.append(
                    DeepDfmIssue(
                        code="DFM107",
                        severity="ERROR",
                        category="mask",
                        file=cu_info.filename,
                        layer=role_label,
                        message=f"Missing solder mask Gerber {mask_ext.upper()} for pads on {cu_info.filename}",
                    )
                )
            continue

        mprims = resolved_by_ext.get(mask_ext, [])
        m_grid = _SpatialGrid(_SPATIAL_CELL_MM)
        for idx, mp in enumerate(mprims):
            m_grid.insert(idx, mp.bbox)

        for pad in pad_candidates:
            has_opening = False
            for idx in m_grid.query(pad.bbox, pad=0.05):
                mp = mprims[idx]
                if _point_in_prim(pad.center, mp, tol=0.02) or _shape_to_prim_distance(pad.shape, mp) <= 0.0:
                    has_opening = True
                    break
            if has_opening:
                continue
            is_drilled = _has_plated_drill_inside(pad)
            if is_drilled:
                if eff_rules.report_tented_vias:
                    issues.append(
                        DeepDfmIssue(
                            code="DFM107",
                            severity="INFO",
                            category="mask",
                            file=mask_entry[0].filename,
                            layer=role_label,
                            location=pad.center,
                            message=f"Tented via/drilled pad detected without {mask_ext.upper()} opening",
                        )
                    )
            else:
                issues.append(
                    DeepDfmIssue(
                        code="DFM107",
                        severity="ERROR",
                        category="mask",
                        file=mask_entry[0].filename,
                        layer=role_label,
                        location=pad.center,
                        message=(
                            f"Undrilled pad on {cu_info.filename} at ({pad.center.x:.3f}, {pad.center.y:.3f}) "
                            f"lacks a matching solder mask opening in {mask_entry[0].filename}"
                        ),
                        recommendation="Ensure every exposed SMD/rotated pad has a matching solder mask opening.",
                    )
                )

    # DFM108: Drill-to-copper annular ring
    min_annular_observed: float | None = None
    if eff_rules.check_annular_ring and all_drills:
        copper_grids: dict[str, tuple[str, list[_GerberPrim], _SpatialGrid]] = {}
        for ext in sorted(copper_exts_present):
            cprims = resolved_by_ext.get(ext, [])
            cg = _SpatialGrid(_SPATIAL_CELL_MM)
            for idx, cp in enumerate(cprims):
                cg.insert(idx, cp.bbox)
            copper_grids[ext] = (by_ext[ext][0].filename, cprims, cg)

        for fname, feat in all_drills:
            if not feat.plated:
                continue
            if feat.span is not None:
                s_id, e_id = feat.span
                target_exts = [
                    e
                    for e in (_LAYER_ID_TO_EXT.get(s_id), _LAYER_ID_TO_EXT.get(e_id))
                    if e is not None and e in copper_grids
                ]
                require_all_target = True
            else:
                target_exts = sorted(copper_grids.keys())
                require_all_target = False

            layers_with_pad: list[str] = []
            for ext in target_exts:
                cfname, cprims, cg = copper_grids[ext]
                best_ring: float | None = None
                for idx in cg.query((feat.center.x, feat.center.y, feat.center.x, feat.center.y), pad=0.05):
                    cp = cprims[idx]
                    if _point_in_prim(feat.center, cp, tol=1e-4):
                        margin = _dist_to_prim_boundary(feat.center, cp)
                        ring = margin - feat.diameter_mm * 0.5
                        if best_ring is None or ring > best_ring:
                            best_ring = ring
                if best_ring is not None:
                    layers_with_pad.append(ext)
                    if min_annular_observed is None or best_ring < min_annular_observed:
                        min_annular_observed = best_ring
                    if best_ring < min_annular_lim - 1e-6:
                        issues.append(
                            DeepDfmIssue(
                                code="DFM108",
                                severity="ERROR",
                                category="drill",
                                file=fname,
                                layer=cfname,
                                location=feat.center,
                                measured_mm=best_ring,
                                limit_mm=min_annular_lim,
                                message=(
                                    f"Annular ring {best_ring:.4f} mm on {cfname} is below "
                                    f"limit {min_annular_lim:.4f} mm"
                                ),
                                recommendation=f"Increase pad/via diameter so annular ring >= {min_annular_lim:.3f} mm.",
                            )
                        )
                elif require_all_target:
                    issues.append(
                        DeepDfmIssue(
                            code="DFM108",
                            severity="ERROR",
                            category="drill",
                            file=fname,
                            layer=cfname,
                            location=feat.center,
                            message=(
                                f"Blind/buried drill hit at ({feat.center.x:.3f}, {feat.center.y:.3f}) "
                                f"lacks copper pad on endpoint layer {cfname}"
                            ),
                        )
                    )

            if not require_all_target:
                outer_present = [e for e in (".gtl", ".gbl") if e in copper_grids]
                if not any(e in layers_with_pad for e in outer_present) and not layers_with_pad:
                    issues.append(
                        DeepDfmIssue(
                            code="DFM108",
                            severity="ERROR",
                            category="drill",
                            file=fname,
                            location=feat.center,
                            message=(
                                f"Plated drill hit at ({feat.center.x:.3f}, {feat.center.y:.3f}) "
                                f"has no enclosing copper pad on any copper layer"
                            ),
                        )
                    )
                elif eff_rules.require_all_layer_pads:
                    for ext in target_exts:
                        if ext not in layers_with_pad:
                            cfname = copper_grids[ext][0]
                            issues.append(
                                DeepDfmIssue(
                                    code="DFM108",
                                    severity="WARNING",
                                    category="drill",
                                    file=fname,
                                    layer=cfname,
                                    location=feat.center,
                                    message=f"Plated drill hit lacks pad on layer {cfname}",
                                )
                            )

    # DFM114: BOM / CPL cross-consistency
    bom_rows = 0
    cpl_rows = 0
    bom_designators: set[str] = set()
    if bom_path is not None:
        text_bom = bom_path.read_text(encoding="utf-8")
        if text_bom.strip():
            reader = csv.DictReader(io.StringIO(text_bom))
            headers = {h.strip() for h in (reader.fieldnames or []) if h is not None}
            if {"Designator", "Quantity"} <= headers:
                for row in reader:
                    if None in row or any(v is None for v in row.values()):
                        continue
                    bom_rows += 1
                    des_raw = (row.get("Designator") or "").strip()
                    for token in des_raw.split(","):
                        tok = token.strip()
                        if tok:
                            bom_designators.add(tok)
                    lcsc = (row.get("LCSC Part") or "").strip()
                    if eff_rules.check_bom_cpl_consistency and "LCSC Part" in headers and not lcsc:
                        issues.append(
                            DeepDfmIssue(
                                code="DFM114",
                                severity="WARNING",
                                category="bom_cpl",
                                file=bom_path.name,
                                message=f"BOM row {des_raw!r} is missing LCSC Part number",
                                recommendation="Assign LCSC part codes for turnkey PCBA.",
                            )
                        )
    elif eff_rules.require_bom:
        issues.append(
            DeepDfmIssue(
                code="DFM114",
                severity="ERROR",
                category="bom_cpl",
                file="BOM.csv",
                message="Missing required BOM.csv file",
            )
        )

    if cpl_path is not None:
        text_cpl = cpl_path.read_text(encoding="utf-8")
        if text_cpl.strip():
            reader = csv.DictReader(io.StringIO(text_cpl))
            headers = {h.strip() for h in (reader.fieldnames or []) if h is not None}
            if {"Designator", "Mid X", "Mid Y", "Rotation", "Layer"} <= headers:
                for row in reader:
                    if None in row or any(v is None for v in row.values()):
                        continue
                    cpl_rows += 1
                    des = (row.get("Designator") or "").strip()
                    mx = _parse_finite_float_field(row.get("Mid X") or "")
                    my = _parse_finite_float_field(row.get("Mid Y") or "")
                    if eff_rules.check_bom_cpl_consistency and bom_path is not None and des and des not in bom_designators:
                        issues.append(
                            DeepDfmIssue(
                                code="DFM114",
                                severity="ERROR",
                                category="bom_cpl",
                                file=cpl_path.name,
                                location=Point2D(x=mx, y=my) if (mx is not None and my is not None) else None,
                                message=f"CPL component {des!r} is not present in BOM.csv",
                                recommendation="Reconcile BOM.csv and CPL.csv component lists.",
                            )
                        )
                    if outer_poly is not None and mx is not None and my is not None:
                        pt = Point2D(x=mx, y=my)
                        in_outer = point_in_polygon(pt, outer_poly, tol=eff_rules.outline_margin_tol_mm)
                        in_cutout = any(point_in_polygon(pt, cut, tol=0.0) for cut in cutout_polys)
                        if (not in_outer) or in_cutout:
                            issues.append(
                                DeepDfmIssue(
                                    code="DFM102",
                                    severity="ERROR",
                                    category="outline",
                                    file=cpl_path.name,
                                    location=pt,
                                    message=f"CPL component {des!r} placement ({mx:.3f}, {my:.3f}) falls outside board outline or inside cutout",
                                )
                            )
    elif eff_rules.require_cpl:
        issues.append(
            DeepDfmIssue(
                code="DFM114",
                severity="ERROR",
                category="bom_cpl",
                file="CPL.csv",
                message="Missing required CPL.csv file",
            )
        )

    copper_count = max(2, len(copper_exts_present))
    if copper_count % 2 != 0:
        copper_count += 1

    err_cnt = sum(1 for i in issues if i.severity == "ERROR")
    warn_cnt = sum(1 for i in issues if i.severity == "WARNING")
    info_cnt = sum(1 for i in issues if i.severity == "INFO")

    tier = _classify_fab_tier(
        min_trace_width_mm=min_trace_observed,
        min_space_mm=min_space_observed,
        min_drill_mm=min_drill_observed,
        min_annular_ring_mm=min_annular_observed,
        min_mask_bridge_mm=min_mask_bridge_observed,
        max_aspect_ratio=max_aspect_observed,
        has_beyond_errors=False,
    )

    summary = PrototypeReviewSummary(
        copper_layers=copper_count,
        board_width_mm=board_w,
        board_height_mm=board_h,
        board_thickness_mm=eff_profile.board_thickness_mm,
        recommended_fab_tier=tier,
        min_trace_width_mm=min_trace_observed,
        min_copper_clearance_mm=min_space_observed,
        min_drill_mm=min_drill_observed,
        min_annular_ring_mm=min_annular_observed,
        min_solder_mask_bridge_mm=min_mask_bridge_observed,
        max_drill_aspect_ratio=max_aspect_observed,
        total_drills=total_drills,
        plated_drills=plated_drills,
        non_plated_drills=non_plated_drills,
        blind_buried_vias=blind_drills,
        bom_rows=bom_rows,
        cpl_rows=cpl_rows,
        error_count=err_cnt,
        warning_count=warn_cnt,
        info_count=info_cnt,
    )
    return PrototypeReviewReport(
        passed=(err_cnt == 0),
        target=str(dir_path.resolve()),
        profile_name=eff_profile.name,
        summary=summary,
        gerber_layers=gerber_layers,
        drill_layers=drill_layers,
        issues=issues,
    )


# ---------------------------------------------------------------------------
# DFM201 - DFM210: Board-Level Complex DFM Review
# ---------------------------------------------------------------------------


def _component_courtyard_polygon(
    comp: PCB_PrimitiveComponent,
    lib_registry: LIB_LibrariesList | None,
) -> list[Point2D]:
    mirrored = comp.layer == int(PCB_LayerId.BOTTOM_LAYER)
    origin = Point2D(x=0.0, y=0.0)

    if lib_registry is not None:
        try:
            fp = lib_registry.get_footprint(comp.footprint_uuid)
            if fp.courtyard is not None:
                cy = fp.courtyard
                local = [
                    Point2D(x=cy.min_x, y=cy.min_y),
                    Point2D(x=cy.max_x, y=cy.min_y),
                    Point2D(x=cy.max_x, y=cy.max_y),
                    Point2D(x=cy.min_x, y=cy.max_y),
                ]
                return [
                    Point2D(x=comp.x + r.x, y=comp.y + r.y)
                    for r in (rotate_point(p, origin, comp.rotation, mirrored=mirrored) for p in local)
                ]
        except Exception:
            pass

    if comp.pads:
        xs: list[float] = []
        ys: list[float] = []
        for pad in comp.pads:
            w_pos = comp.world_pad_position(pad.pad_number)
            w_rot = comp.world_pad_rotation(pad)
            shp = pad_to_shape(pad, center=w_pos, rotation_deg=w_rot)
            bx0, by0, bx1, by1 = _shape_bbox(shp)
            xs.extend((bx0, bx1))
            ys.extend((by0, by1))
        margin = 0.25
        return [
            Point2D(x=min(xs) - margin, y=min(ys) - margin),
            Point2D(x=max(xs) + margin, y=min(ys) - margin),
            Point2D(x=max(xs) + margin, y=max(ys) + margin),
            Point2D(x=min(xs) - margin, y=max(ys) + margin),
        ]

    return _rot_rect_vertices(comp.x, comp.y, 1.0, 1.0, comp.rotation)


def _is_fiducial_component(comp: PCB_PrimitiveComponent) -> bool:
    if comp.designator.upper().startswith("FID"):
        return True
    if str(comp.attributes.get("role") or "").lower() == "fiducial":
        return True
    return "FIDUCIAL" in comp.name.upper()


def _detect_pour_slivers(
    outer: list[Point2D],
    holes: list[list[Point2D]],
    min_sliver_mm: float,
) -> list[tuple[Point2D, float]]:
    """Detect narrow copper necks/slivers (< min_sliver_mm) in a clipped copper pour face."""
    findings: list[tuple[Point2D, float]] = []
    n = len(outer)
    if n < 3:
        return findings

    def _is_interior_mid(a1: Point2D, a2: Point2D, b1: Point2D, b2: Point2D) -> Point2D:
        ma = Point2D(x=0.5 * (a1.x + a2.x), y=0.5 * (a1.y + a2.y))
        mb = Point2D(x=0.5 * (b1.x + b2.x), y=0.5 * (b1.y + b2.y))
        return Point2D(x=0.5 * (ma.x + mb.x), y=0.5 * (ma.y + mb.y))

    for i in range(n):
        a1, a2 = outer[i], outer[(i + 1) % n]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            b1, b2 = outer[j], outer[(j + 1) % n]
            d = distance_segment_to_segment(a1, a2, b1, b2)
            if 1e-6 < d < min_sliver_mm - 1e-6:
                mid = _is_interior_mid(a1, a2, b1, b2)
                if point_in_polygon(mid, outer) and not any(point_in_polygon(mid, h) for h in holes):
                    findings.append((mid, d))
                    return findings

    for h in holes:
        nh = len(h)
        for i in range(n):
            a1, a2 = outer[i], outer[(i + 1) % n]
            for j in range(nh):
                b1, b2 = h[j], h[(j + 1) % nh]
                d = distance_segment_to_segment(a1, a2, b1, b2)
                if 1e-6 < d < min_sliver_mm - 1e-6:
                    mid = _is_interior_mid(a1, a2, b1, b2)
                    if point_in_polygon(mid, outer) and not point_in_polygon(mid, h):
                        findings.append((mid, d))
                        return findings
    return findings


def review_board_dfm(
    board: PCB_Document,
    rules: DeepDfmRules | None = None,
    profile: FabCapabilityProfile | None = None,
    lib_registry: LIB_LibrariesList | None = None,
) -> PrototypeReviewReport:
    """Execute complex board-level DFM checks (DFM201-DFM210) on PCB_Document."""
    if not isinstance(board, PCB_Document):
        raise ValidationError("board must be a PCB_Document instance")

    eff_profile = profile if profile is not None else FabCapabilityProfile.standard()
    eff_rules = rules if rules is not None else DeepDfmRules()

    min_trace_w = _eff_limit(eff_rules.min_trace_width_mm, eff_profile.min_trace_width_mm)
    min_trace_sp = _eff_limit(eff_rules.min_trace_space_mm, eff_profile.min_trace_space_mm)
    min_drill_lim = _eff_limit(eff_rules.min_drill_mm, eff_profile.min_via_drill_mm)
    min_annular_lim = _eff_limit(eff_rules.min_annular_ring_mm, eff_profile.min_annular_ring_mm)
    min_mask_bridge_lim = _eff_limit(eff_rules.min_solder_mask_bridge_mm, eff_profile.min_solder_mask_bridge_mm)
    min_hole_hole_lim = _eff_limit(eff_rules.min_hole_to_hole_mm, eff_profile.min_hole_to_hole_mm)
    min_npth_cu_lim = _eff_limit(eff_rules.min_npth_to_copper_mm, eff_profile.min_npth_to_copper_mm)
    min_edge_lim = _eff_limit(eff_rules.min_board_edge_clearance_mm, eff_profile.min_board_edge_clearance_mm)

    issues: list[DeepDfmIssue] = []

    # DFM201: Run PCB_DRC baseline checks
    drc_rules = DrcRules(
        min_clearance_mm=min_trace_sp,
        min_track_width_mm=min_trace_w,
        min_via_diameter_mm=eff_profile.min_via_diameter_mm,
        min_via_drill_mm=min_drill_lim,
        min_annular_ring_mm=min_annular_lim,
        min_hole_to_hole_mm=min_hole_hole_lim,
        min_board_edge_clearance_mm=min_edge_lim,
    )
    drc_report = PCB_DRC().check(board, rules=drc_rules)
    for viol in drc_report.violations:
        cat: Literal[
            "gerber",
            "drill",
            "mask",
            "silkscreen",
            "copper",
            "stackup",
            "assembly",
            "bom_cpl",
            "outline",
        ] = "copper"
        if viol.rule_id == "DRC001" or viol.rule_id == "DRC005":
            cat = "outline"
        elif viol.rule_id in ("DRC003", "DRC008"):
            cat = "drill"
        elif viol.rule_id == "DRC007":
            cat = "assembly"
        elif viol.rule_id == "DRC009":
            cat = "silkscreen"
        issues.append(
            DeepDfmIssue(
                code="DFM201",
                severity=viol.severity.value,
                category=cat,
                layer=str(viol.layer) if viol.layer is not None else None,
                location=viol.location,
                message=f"[{viol.rule_id}] {viol.message}",
            )
        )

    outline = board.get_board_outline()
    outline_ring: list[Point2D] | None = None
    board_w: float | None = None
    board_h: float | None = None
    if (
        len(outline) >= 4
        and is_closed_polygon(outline, tol=1e-4)
        and polygon_is_simple(outline[:-1])
        and polygon_area(outline[:-1]) > 0.0
    ):
        outline_ring = outline[:-1]
        xs = [p.x for p in outline_ring]
        ys = [p.y for p in outline_ring]
        board_w = max(xs) - min(xs)
        board_h = max(ys) - min(ys)

    cutouts: list[list[Point2D]] = []
    components: list[PCB_PrimitiveComponent] = []
    tracks: list[PCB_PrimitiveLine] = []
    arcs: list[PCB_PrimitiveArc] = []
    vias: list[PCB_PrimitiveVia] = []
    pours: list[PCB_PrimitivePour] = []
    holes: list[PCB_PrimitiveHole] = []
    standalone_pads: list[PCB_PrimitivePad] = []
    texts: list[PCB_PrimitiveText] = []

    for prim in board.list_primitives():
        if isinstance(prim, PCB_PrimitiveComponent):
            components.append(prim)
        elif isinstance(prim, PCB_PrimitiveLine):
            tracks.append(prim)
        elif isinstance(prim, PCB_PrimitiveArc):
            arcs.append(prim)
        elif isinstance(prim, PCB_PrimitiveVia):
            vias.append(prim)
        elif isinstance(prim, PCB_PrimitivePour):
            pours.append(prim)
        elif isinstance(prim, PCB_PrimitiveHole):
            holes.append(prim)
        elif isinstance(prim, PCB_PrimitivePad):
            standalone_pads.append(prim)
        elif isinstance(prim, PCB_PrimitiveText):
            texts.append(prim)
        elif isinstance(prim, PCB_PrimitiveRegion) and prim.region_type == "CUTOUT":
            cutouts.append(prim.points)

    # DFM202: Stackup & Blind/Buried Via Rules using active_copper_layer_ids() index mapping
    copper_order = board.layer_stack.active_copper_layer_ids()
    blind_buried_vias = 0
    min_drill_obs: float | None = None
    max_ar_obs: float | None = None
    min_ring_obs: float | None = None

    for via in vias:
        if min_drill_obs is None or via.drill_diameter < min_drill_obs:
            min_drill_obs = via.drill_diameter
        ring = (via.diameter - via.drill_diameter) * 0.5
        if min_ring_obs is None or ring < min_ring_obs:
            min_ring_obs = ring
        ar = eff_profile.board_thickness_mm / via.drill_diameter
        if max_ar_obs is None or ar > max_ar_obs:
            max_ar_obs = ar
        if ar > eff_profile.max_drill_aspect_ratio + 1e-6:
            issues.append(
                DeepDfmIssue(
                    code="DFM202",
                    severity="ERROR",
                    category="stackup",
                    layer=str(via.start_layer),
                    location=Point2D(x=via.x, y=via.y),
                    measured_mm=ar,
                    limit_mm=eff_profile.max_drill_aspect_ratio,
                    message=(
                        f"Via drill aspect ratio {ar:.2f}:1 exceeds maximum "
                        f"{eff_profile.max_drill_aspect_ratio:.1f}:1"
                    ),
                )
            )

        if via.start_layer in copper_order and via.end_layer in copper_order:
            idx_s = copper_order.index(via.start_layer)
            idx_e = copper_order.index(via.end_layer)
            lo_idx, hi_idx = min(idx_s, idx_e), max(idx_s, idx_e)
            if lo_idx == hi_idx:
                issues.append(
                    DeepDfmIssue(
                        code="DFM202",
                        severity="ERROR",
                        category="stackup",
                        layer=str(via.start_layer),
                        location=Point2D(x=via.x, y=via.y),
                        message="Via start_layer and end_layer cannot be identical",
                    )
                )
            elif lo_idx != 0 or hi_idx != len(copper_order) - 1:
                blind_buried_vias += 1
                if lo_idx > 0 and hi_idx < len(copper_order) - 1 and (hi_idx - lo_idx) > 1:
                    issues.append(
                        DeepDfmIssue(
                            code="DFM202",
                            severity="WARNING",
                            category="stackup",
                            layer=str(via.start_layer),
                            location=Point2D(x=via.x, y=via.y),
                            message=(
                                f"Buried via ({via.start_layer}->{via.end_layer}) spans non-adjacent "
                                f"inner layers and requires sequential lamination"
                            ),
                        )
                    )

    # Track/pad copper metrics
    min_trace_obs: float | None = None
    copper_tracks: list[PCB_PrimitiveLine] = []
    for tr in tracks:
        if board.layer_stack.is_copper_layer(tr.layer):
            copper_tracks.append(tr)
            if min_trace_obs is None or tr.width < min_trace_obs:
                min_trace_obs = tr.width
    for arc in arcs:
        if board.layer_stack.is_copper_layer(arc.layer):
            if min_trace_obs is None or arc.width < min_trace_obs:
                min_trace_obs = arc.width

    # Collect pads & holes
    all_pads_world: list[tuple[PCB_PrimitivePad, Point2D, float, str]] = []
    npth_shapes: list[tuple[str, tuple[Any, ...], Point2D]] = []
    smt_count = 0
    tht_count = 0
    fiducial_count = 0

    for hole in holes:
        pos = Point2D(x=hole.x, y=hole.y)
        if min_drill_obs is None or hole.diameter < min_drill_obs:
            min_drill_obs = hole.diameter
        ar = eff_profile.board_thickness_mm / hole.diameter
        if max_ar_obs is None or ar > max_ar_obs:
            max_ar_obs = ar
        if not hole.plated:
            npth_shapes.append((f"Hole({hole.uuid[:8]})", ("circle", pos, hole.diameter * 0.5), pos))

    for comp in components:
        if _is_fiducial_component(comp):
            fiducial_count += 1
        has_tht = any(p.pad_type == PadType.THT for p in comp.pads)
        if has_tht:
            tht_count += 1
        elif comp.pads:
            smt_count += 1

        for pad in comp.pads:
            w_pos = comp.world_pad_position(pad.pad_number)
            w_rot = comp.world_pad_rotation(pad)
            label = f"{comp.designator}.{pad.pad_number}"
            if pad.drill_diameter > 0.0:
                if min_drill_obs is None or pad.drill_diameter < min_drill_obs:
                    min_drill_obs = pad.drill_diameter
                ar = eff_profile.board_thickness_mm / pad.drill_diameter
                if max_ar_obs is None or ar > max_ar_obs:
                    max_ar_obs = ar
                if pad.pad_type == PadType.THT:
                    ring = (min(pad.width, pad.height) - pad.drill_diameter) * 0.5
                    if min_ring_obs is None or ring < min_ring_obs:
                        min_ring_obs = ring
            if pad.pad_type == PadType.NPTH:
                npth_shapes.append((label, ("circle", w_pos, pad.drill_diameter * 0.5), w_pos))
            else:
                all_pads_world.append((pad, w_pos, w_rot, label))

    for pad in standalone_pads:
        pos = Point2D(x=pad.x, y=pad.y)
        label = f"PAD.{pad.pad_number}"
        if pad.pad_number.upper().startswith("FID"):
            fiducial_count += 1
        if pad.drill_diameter > 0.0:
            if min_drill_obs is None or pad.drill_diameter < min_drill_obs:
                min_drill_obs = pad.drill_diameter
        if pad.pad_type == PadType.NPTH:
            npth_shapes.append((label, ("circle", pos, pad.drill_diameter * 0.5), pos))
        else:
            all_pads_world.append((pad, pos, pad.rotation, label))

    # Copper-to-copper min spacing & DFM207 NPTH clearance
    copper_shapes: list[tuple[str, set[int], str | None, tuple[Any, ...], Point2D]] = []
    for pad, w_pos, w_rot, label in all_pads_world:
        layers = board._pad_copper_layers(pad)
        if layers:
            copper_shapes.append((label, layers, pad.net_name, pad_to_shape(pad, w_pos, w_rot), w_pos))
    for tr in copper_tracks:
        copper_shapes.append((f"Track({tr.uuid[:8]})", {tr.layer}, tr.net_name, ("capsule", tr.start, tr.end, tr.width * 0.5), tr.start))
    for via in vias:
        v_layers = board.layer_stack.copper_layers_between(via.start_layer, via.end_layer)
        vp = Point2D(x=via.x, y=via.y)
        copper_shapes.append((f"Via({via.uuid[:8]})", v_layers, via.net_name, ("circle", vp, via.diameter * 0.5), vp))

    min_cu_clear_obs: float | None = None
    for i in range(len(copper_shapes)):
        la, lays_a, net_a, shp_a, _ = copper_shapes[i]
        for j in range(i + 1, len(copper_shapes)):
            lb, lays_b, net_b, shp_b, _ = copper_shapes[j]
            if not (lays_a & lays_b):
                continue
            if net_a and net_b and net_a == net_b:
                continue
            d = distance_between_shapes(shp_a, shp_b)
            if min_cu_clear_obs is None or d < min_cu_clear_obs:
                min_cu_clear_obs = d

    # DFM207: NPTH / Mounting hole-to-copper clearance
    for n_label, n_shp, n_pos in npth_shapes:
        for c_label, c_lays, _, c_shp, _ in copper_shapes:
            d = distance_between_shapes(n_shp, c_shp)
            if d < min_npth_cu_lim - 1e-6:
                issues.append(
                    DeepDfmIssue(
                        code="DFM207",
                        severity="ERROR",
                        category="drill",
                        layer=str(min(c_lays)),
                        location=n_pos,
                        measured_mm=d,
                        limit_mm=min_npth_cu_lim,
                        message=(
                            f"NPTH/mounting hole {n_label} clearance to {c_label} is "
                            f"{d:.4f} mm < {min_npth_cu_lim:.4f} mm"
                        ),
                        recommendation=f"Maintain >= {min_npth_cu_lim:.3f} mm copper clearance from NPTH holes.",
                    )
                )

    # DFM203: Isolated / Dead Copper Islands & Thermal Relief Spokes
    dead_islands = 0
    for pour in pours:
        clip_res = clip_pour(board, pour, remove_islands=True, clip_to_outline=True)
        if eff_rules.check_copper_islands and clip_res.removed_islands:
            dead_islands += len(clip_res.removed_islands)
            total_area = sum(f.area_mm2 for f in clip_res.removed_islands)
            issues.append(
                DeepDfmIssue(
                    code="DFM203",
                    severity="WARNING",
                    category="copper",
                    layer=str(pour.layer),
                    location=clip_res.removed_islands[0].outer[0],
                    measured_mm=total_area,
                    message=(
                        f"Copper pour ({pour.net_name}) on layer {pour.layer} contains "
                        f"{len(clip_res.removed_islands)} isolated dead copper island(s) "
                        f"(total {total_area:.2f} mm^2)"
                    ),
                    recommendation="Remove dead copper islands or stitch to ground with vias.",
                )
            )

        if pour.thermal_relief and clip_res.thermal_spokes:
            spokes_by_pad: dict[str, list[Any]] = {}
            for sp in clip_res.thermal_spokes:
                spokes_by_pad.setdefault(sp.pad_uuid, []).append(sp)
            for pad_uid, sps in spokes_by_pad.items():
                kept_cnt = sum(1 for sp in sps if sp.kept)
                if kept_cnt < eff_profile.min_thermal_spokes:
                    issues.append(
                        DeepDfmIssue(
                            code="DFM203",
                            severity="ERROR" if kept_cnt == 0 else "WARNING",
                            category="copper",
                            layer=str(pour.layer),
                            location=sps[0].start,
                            message=(
                                f"Pad {pad_uid[:8]} has insufficient thermal relief spokes "
                                f"({kept_cnt} < {eff_profile.min_thermal_spokes}) in pour {pour.net_name}"
                            ),
                            recommendation="Adjust nearby obstacles or pour clearance to allow >= 2 thermal spokes.",
                        )
                    )

        # DFM204: Copper sliver check on kept pour faces
        for face in clip_res.kept_faces:
            slivers = _detect_pour_slivers(face.outer, face.holes, eff_profile.min_copper_sliver_mm)
            for loc, w_sliv in slivers:
                issues.append(
                    DeepDfmIssue(
                        code="DFM204",
                        severity="WARNING",
                        category="copper",
                        layer=str(pour.layer),
                        location=loc,
                        measured_mm=w_sliv,
                        limit_mm=eff_profile.min_copper_sliver_mm,
                        message=(
                            f"Narrow copper pour neck/sliver ({w_sliv:.4f} mm < "
                            f"{eff_profile.min_copper_sliver_mm:.4f} mm) in {pour.net_name}"
                        ),
                    )
                )

    # DFM204: Board-level acid traps on same-net copper tracks
    if eff_rules.check_acid_traps and copper_tracks:
        tracks_by_layer_net: dict[tuple[int, str | None], list[_GerberPrim]] = {}
        for tr in copper_tracks:
            tracks_by_layer_net.setdefault((tr.layer, tr.net_name), []).append(
                _GerberPrim(
                    op_index=0,
                    kind="segment",
                    polarity="LPD",
                    shape=("capsule", tr.start, tr.end, tr.width * 0.5),
                    polygon=[],
                    width_mm=tr.width,
                    start=tr.start,
                    end=tr.end,
                )
            )
        pads_by_layer: dict[int, list[_GerberPrim]] = {}
        for pad, w_pos, w_rot, _ in all_pads_world:
            shp = pad_to_shape(pad, w_pos, w_rot)
            poly = shp[1] if shp[0] == "polygon" else _circumscribed_circle_polygon(w_pos.x, w_pos.y, max(pad.width, pad.height) * 0.5, 16)
            gp = _GerberPrim(op_index=0, kind="flash", polarity="LPD", shape=shp, polygon=poly, center=w_pos)
            for lid in board._pad_copper_layers(pad):
                pads_by_layer.setdefault(lid, []).append(gp)

        for (lid, net_n), seg_list in tracks_by_layer_net.items():
            traps = _detect_acid_traps_in_segments(
                seg_list, pads_by_layer.get(lid, []), eff_profile.min_acute_angle_deg
            )
            for loc, ang in traps[:10]:
                issues.append(
                    DeepDfmIssue(
                        code="DFM204",
                        severity="WARNING",
                        category="copper",
                        layer=str(lid),
                        location=loc,
                        measured_mm=ang,
                        limit_mm=eff_profile.min_acute_angle_deg,
                        message=(
                            f"Acute trace junction ({ang:.1f} deg < {eff_profile.min_acute_angle_deg:.1f} deg) "
                            f"on net {net_n or 'unassigned'}"
                        ),
                        recommendation="Route junctions with >= 45 deg mitered corners.",
                    )
                )

    # DFM205 & DFM209 & DFM210: Fine-pitch pad mask bridge, fiducial requirement, rotated pad checks
    min_mask_bridge_obs: float | None = None
    has_fine_pitch_smd = False

    for comp in components:
        smd_pads = [p for p in comp.pads if p.pad_type == PadType.SMD]
        if len(smd_pads) >= 2:
            # Compute min center-to-center & edge-to-edge gap among component pads
            pad_entries: list[tuple[PCB_PrimitivePad, Point2D, float, tuple[Any, ...]]] = []
            for p in smd_pads:
                wp = comp.world_pad_position(p.pad_number)
                wr = comp.world_pad_rotation(p)
                pad_entries.append((p, wp, wr, pad_to_shape(p, wp, wr)))

            comp_min_gap: float | None = None
            comp_min_pitch: float | None = None
            for i in range(len(pad_entries)):
                for j in range(i + 1, len(pad_entries)):
                    pi, wpi, _, si = pad_entries[i]
                    pj, wpj, _, sj = pad_entries[j]
                    if pi.layer != pj.layer:
                        continue
                    cpitch = distance_point_to_point(wpi, wpj)
                    if comp_min_pitch is None or cpitch < comp_min_pitch:
                        comp_min_pitch = cpitch
                    gap = distance_between_shapes(si, sj)
                    if comp_min_gap is None or gap < comp_min_gap:
                        comp_min_gap = gap

            if len(smd_pads) >= 4 and comp_min_pitch is not None and comp_min_pitch <= 0.50 + 1e-4:
                has_fine_pitch_smd = True

            if eff_rules.check_solder_mask_bridge and comp_min_gap is not None:
                bridge = comp_min_gap - 2.0 * eff_profile.solder_mask_expansion_tol_mm
                if min_mask_bridge_obs is None or bridge < min_mask_bridge_obs:
                    min_mask_bridge_obs = bridge
                if bridge < 0.0:
                    issues.append(
                        DeepDfmIssue(
                            code="DFM205",
                            severity="ERROR",
                            category="mask",
                            layer=str(comp.layer),
                            location=Point2D(x=comp.x, y=comp.y),
                            measured_mm=bridge,
                            limit_mm=min_mask_bridge_lim,
                            message=(
                                f"Component {comp.designator} solder mask openings merge "
                                f"(bridge {bridge:.4f} mm < 0)"
                            ),
                        )
                    )
                elif bridge < min_mask_bridge_lim - 1e-6:
                    issues.append(
                        DeepDfmIssue(
                            code="DFM205",
                            severity="WARNING",
                            category="mask",
                            layer=str(comp.layer),
                            location=Point2D(x=comp.x, y=comp.y),
                            measured_mm=bridge,
                            limit_mm=min_mask_bridge_lim,
                            message=(
                                f"Component {comp.designator} fine-pitch solder mask dam "
                                f"({bridge:.4f} mm < {min_mask_bridge_lim:.4f} mm)"
                            ),
                        )
                    )

    # DFM210: Board-level rotated pad & mask/edge geometry
    rotated_pads: list[tuple[PCB_PrimitivePad, Point2D, float, str, tuple[Any, ...]]] = []
    normal_pads: list[tuple[PCB_PrimitivePad, Point2D, float, str, tuple[Any, ...]]] = []
    for pad, w_pos, w_rot, label in all_pads_world:
        shp = pad_to_shape(pad, w_pos, w_rot)
        mod90 = abs(w_rot % 90.0)
        is_non_orthogonal = (pad.shape != PadShape.ROUND or abs(pad.width - pad.height) > 1e-6) and (
            1e-4 < mod90 < 90.0 - 1e-4
        )
        if is_non_orthogonal:
            rotated_pads.append((pad, w_pos, w_rot, label, shp))
            if outline_ring is not None:
                inside, edge_d = _check_shape_in_board_polygon(shp, outline_ring, cutouts)
                if (not inside) or (edge_d < min_edge_lim - 1e-6):
                    issues.append(
                        DeepDfmIssue(
                            code="DFM210",
                            severity="ERROR",
                            category="mask",
                            layer=str(pad.layer),
                            location=w_pos,
                            measured_mm=edge_d,
                            limit_mm=min_edge_lim,
                            message=(
                                f"Rotated pad {label} ({w_rot:.1f} deg) violates board outline/cutout "
                                f"clearance ({edge_d:.4f} mm < {min_edge_lim:.4f} mm)"
                            ),
                        )
                    )
        else:
            normal_pads.append((pad, w_pos, w_rot, label, shp))

    for i, (pa, wpa, wra, la, sa) in enumerate(rotated_pads):
        for pb, wpb, wrb, lb, sb in rotated_pads[i + 1 :] + normal_pads:
            if pa.layer != pb.layer and pa.layer != int(PCB_LayerId.MULTI_LAYER) and pb.layer != int(PCB_LayerId.MULTI_LAYER):
                continue
            gap = distance_between_shapes(sa, sb)
            bridge = gap - 2.0 * eff_profile.solder_mask_expansion_tol_mm
            if min_mask_bridge_obs is None or bridge < min_mask_bridge_obs:
                min_mask_bridge_obs = bridge
            if bridge < 0.0:
                issues.append(
                    DeepDfmIssue(
                        code="DFM210",
                        severity="ERROR",
                        category="mask",
                        layer=str(pa.layer),
                        location=wpa,
                        measured_mm=bridge,
                        limit_mm=min_mask_bridge_lim,
                        message=(
                            f"Rotated pad {la} mask opening overlaps/merges with {lb} "
                            f"(bridge {bridge:.4f} mm < 0)"
                        ),
                    )
                )
            elif bridge < min_mask_bridge_lim - 1e-6:
                issues.append(
                    DeepDfmIssue(
                        code="DFM210",
                        severity="WARNING",
                        category="mask",
                        layer=str(pa.layer),
                        location=wpa,
                        measured_mm=bridge,
                        limit_mm=min_mask_bridge_lim,
                        message=(
                            f"Rotated pad {la} solder mask bridge to {lb} is "
                            f"{bridge:.4f} mm < {min_mask_bridge_lim:.4f} mm"
                        ),
                    )
                )

    # DFM206: Component courtyard / body collision & edge clearance
    if eff_rules.check_courtyard_collisions and components:
        courtyards = [
            (comp, _component_courtyard_polygon(comp, lib_registry))
            for comp in components
        ]
        for i in range(len(courtyards)):
            ca, poly_a = courtyards[i]
            for j in range(i + 1, len(courtyards)):
                cb, poly_b = courtyards[j]
                if ca.layer != cb.layer:
                    continue
                d = distance_polygon_to_polygon(poly_a, poly_b)
                if d < eff_profile.min_component_courtyard_clearance_mm - 1e-6 or d <= 1e-6:
                    issues.append(
                        DeepDfmIssue(
                            code="DFM206",
                            severity="ERROR",
                            category="assembly",
                            layer=str(ca.layer),
                            location=Point2D(x=ca.x, y=ca.y),
                            measured_mm=d,
                            limit_mm=eff_profile.min_component_courtyard_clearance_mm,
                            message=(
                                f"Component courtyard collision between {ca.designator} and {cb.designator} "
                                f"(gap {d:.4f} mm)"
                            ),
                            recommendation="Separate components so courtyards do not overlap.",
                        )
                    )

            if outline_ring is not None:
                inside, edge_d = _check_shape_in_board_polygon(("polygon", poly_a), outline_ring, cutouts)
                if (not inside) or (edge_d < eff_profile.min_component_edge_clearance_mm - 1e-6):
                    issues.append(
                        DeepDfmIssue(
                            code="DFM206",
                            severity="WARNING",
                            category="assembly",
                            layer=str(ca.layer),
                            location=Point2D(x=ca.x, y=ca.y),
                            measured_mm=edge_d,
                            limit_mm=eff_profile.min_component_edge_clearance_mm,
                            message=(
                                f"Component {ca.designator} courtyard violates board edge/cutout "
                                f"clearance ({edge_d:.4f} mm < {eff_profile.min_component_edge_clearance_mm:.4f} mm)"
                            ),
                        )
                    )

    # DFM208: Silkscreen readability
    for txt in texts:
        if txt.layer in (int(PCB_LayerId.TOP_SILK), int(PCB_LayerId.BOTTOM_SILK)):
            if (
                txt.stroke_width < eff_profile.min_silk_width_mm - 1e-6
                or txt.height < eff_profile.min_silk_height_mm - 1e-6
            ):
                issues.append(
                    DeepDfmIssue(
                        code="DFM208",
                        severity="WARNING",
                        category="silkscreen",
                        layer=str(txt.layer),
                        location=Point2D(x=txt.x, y=txt.y),
                        measured_mm=min(txt.stroke_width, txt.height),
                        limit_mm=eff_profile.min_silk_width_mm,
                        message=(
                            f"Silkscreen text {txt.text!r} (stroke={txt.stroke_width:.3f} mm, "
                            f"height={txt.height:.3f} mm) is below readability limits "
                            f"({eff_profile.min_silk_width_mm:.2f}/{eff_profile.min_silk_height_mm:.2f} mm)"
                        ),
                    )
                )

    # DFM209: Assembly & BOM readiness (LCSC part, airwires, fiducials)
    airwires = board.compute_ratsnest()
    for aw in airwires:
        fx, fy = aw["from_pos"]
        issues.append(
            DeepDfmIssue(
                code="DFM209",
                severity="WARNING",
                category="assembly",
                location=Point2D(x=fx, y=fy),
                message=(
                    f"Unrouted airwire on net {aw['net_name']!r}: "
                    f"{aw['from_designator']}.{aw['from_pad']} -> {aw['to_designator']}.{aw['to_pad']}"
                ),
            )
        )

    for comp in components:
        if bool(comp.attributes.get("bom_exclude", False)):
            continue
        lcsc = comp.lcsc_part or str(comp.attributes.get("lcsc_part") or "")
        if not lcsc:
            issues.append(
                DeepDfmIssue(
                    code="DFM209",
                    severity="WARNING",
                    category="assembly",
                    layer=str(comp.layer),
                    location=Point2D(x=comp.x, y=comp.y),
                    message=f"Component {comp.designator} is missing LCSC part number for PCBA",
                )
            )

    if has_fine_pitch_smd and fiducial_count < 2:
        issues.append(
            DeepDfmIssue(
                code="DFM209",
                severity="WARNING",
                category="assembly",
                message=(
                    f"Fine-pitch SMD assembly (pitch <= 0.50 mm) has {fiducial_count} fiducial(s); "
                    f"at least 2 optical fiducials are recommended"
                ),
                recommendation="Add >= 2 fiducial marks on opposite corners of the board.",
            )
        )

    err_cnt = sum(1 for i in issues if i.severity == "ERROR")
    warn_cnt = sum(1 for i in issues if i.severity == "WARNING")
    info_cnt = sum(1 for i in issues if i.severity == "INFO")

    tier = _classify_fab_tier(
        min_trace_width_mm=min_trace_obs,
        min_space_mm=min_cu_clear_obs,
        min_drill_mm=min_drill_obs,
        min_annular_ring_mm=min_ring_obs,
        min_mask_bridge_mm=min_mask_bridge_obs,
        max_aspect_ratio=max_ar_obs,
        has_beyond_errors=False,
    )

    summary = PrototypeReviewSummary(
        copper_layers=board.copper_layers,
        board_width_mm=board_w,
        board_height_mm=board_h,
        board_thickness_mm=eff_profile.board_thickness_mm,
        recommended_fab_tier=tier,
        min_trace_width_mm=min_trace_obs,
        min_copper_clearance_mm=min_cu_clear_obs,
        min_drill_mm=min_drill_obs,
        min_annular_ring_mm=min_ring_obs,
        min_solder_mask_bridge_mm=min_mask_bridge_obs,
        max_drill_aspect_ratio=max_ar_obs,
        total_drills=len(vias) + len(holes) + sum(1 for c in components for p in c.pads if p.drill_diameter > 0),
        plated_drills=len(vias) + sum(1 for h in holes if h.plated) + sum(1 for c in components for p in c.pads if p.drill_diameter > 0 and p.pad_type == PadType.THT),
        non_plated_drills=len(npth_shapes),
        blind_buried_vias=blind_buried_vias,
        component_count=len(components),
        smt_count=smt_count,
        tht_count=tht_count,
        unrouted_airwires=len(airwires),
        dead_copper_islands=dead_islands,
        error_count=err_cnt,
        warning_count=warn_cnt,
        info_count=info_cnt,
    )
    return PrototypeReviewReport(
        passed=(err_cnt == 0),
        target=board.name,
        profile_name=eff_profile.name,
        summary=summary,
        issues=issues,
    )


# ---------------------------------------------------------------------------
# Cross-Pass Deduplication, Unified Reviewer Class & Markdown Formatter
# ---------------------------------------------------------------------------


def _canonical_issue_group(issue: DeepDfmIssue) -> str | None:
    if issue.code in ("DFM103",):
        return "trace_width"
    if issue.code in ("DFM104",):
        return "copper_spacing"
    if issue.code in ("DFM102",):
        return "outline_containment"
    if issue.code in ("DFM110",):
        return "hole_spacing"
    if issue.code in ("DFM109", "DFM207"):
        return "npth_copper"
    if issue.code in ("DFM113", "DFM204"):
        return "acid_trap"
    if issue.code == "DFM201":
        msg = issue.message
        if msg.startswith("[DRC002]"):
            return "trace_width"
        if msg.startswith("[DRC004]"):
            return "copper_spacing"
        if msg.startswith("[DRC005]"):
            return "outline_containment"
        if msg.startswith("[DRC008]"):
            return "hole_spacing"
    return None


def _layer_group(layer: str | None) -> str:
    if not layer:
        return "any"
    low = layer.lower()
    if low in ("1", "top_copper", "top_mask", "top_silk") or ".gtl" in low:
        return "top"
    if low in ("2", "bottom_copper", "bottom_mask", "bottom_silk") or ".gbl" in low:
        return "bottom"
    if low in ("15", ".g1") or "innerlayer1" in low:
        return "in1"
    if low in ("16", ".g2") or "innerlayer2" in low:
        return "in2"
    if low in ("17", ".g3") or "innerlayer3" in low:
        return "in3"
    if low in ("18", ".g4") or "innerlayer4" in low:
        return "in4"
    return low


def _merge_and_dedup_reports(
    board_rep: PrototypeReviewReport,
    mfg_rep: PrototypeReviewReport,
    target_label: str,
) -> PrototypeReviewReport:
    merged: list[DeepDfmIssue] = list(board_rep.issues)
    seen_keys: dict[tuple[str, str, float, float], int] = {}

    for idx, iss in enumerate(merged):
        grp = _canonical_issue_group(iss)
        if grp is not None and iss.location is not None:
            key = (grp, _layer_group(iss.layer), round(iss.location.x, 2), round(iss.location.y, 2))
            seen_keys[key] = idx

    for m_iss in mfg_rep.issues:
        grp = _canonical_issue_group(m_iss)
        if grp is not None and m_iss.location is not None:
            key = (grp, _layer_group(m_iss.layer), round(m_iss.location.x, 2), round(m_iss.location.y, 2))
            if key in seen_keys:
                b_idx = seen_keys[key]
                if "Gerber corroborated" not in merged[b_idx].message:
                    merged[b_idx].message = f"{merged[b_idx].message} [Gerber corroborated: {m_iss.code}]"
                continue
        merged.append(m_iss)

    def _opt_min(a: float | None, b: float | None) -> float | None:
        if a is None:
            return b
        if b is None:
            return a
        return min(a, b)

    def _opt_max(a: float | None, b: float | None) -> float | None:
        if a is None:
            return b
        if b is None:
            return a
        return max(a, b)

    bs = board_rep.summary
    ms = mfg_rep.summary
    err_cnt = sum(1 for i in merged if i.severity == "ERROR")
    warn_cnt = sum(1 for i in merged if i.severity == "WARNING")
    info_cnt = sum(1 for i in merged if i.severity == "INFO")

    min_tw = _opt_min(bs.min_trace_width_mm, ms.min_trace_width_mm)
    min_sp = _opt_min(bs.min_copper_clearance_mm, ms.min_copper_clearance_mm)
    min_dr = _opt_min(bs.min_drill_mm, ms.min_drill_mm)
    min_ar = _opt_min(bs.min_annular_ring_mm, ms.min_annular_ring_mm)
    min_mb = _opt_min(bs.min_solder_mask_bridge_mm, ms.min_solder_mask_bridge_mm)
    max_ratio = _opt_max(bs.max_drill_aspect_ratio, ms.max_drill_aspect_ratio)

    tier = _classify_fab_tier(
        min_trace_width_mm=min_tw,
        min_space_mm=min_sp,
        min_drill_mm=min_dr,
        min_annular_ring_mm=min_ar,
        min_mask_bridge_mm=min_mb,
        max_aspect_ratio=max_ratio,
        has_beyond_errors=False,
    )

    combined_summary = PrototypeReviewSummary(
        copper_layers=bs.copper_layers,
        board_width_mm=bs.board_width_mm or ms.board_width_mm,
        board_height_mm=bs.board_height_mm or ms.board_height_mm,
        board_thickness_mm=bs.board_thickness_mm,
        recommended_fab_tier=tier,
        min_trace_width_mm=min_tw,
        min_copper_clearance_mm=min_sp,
        min_drill_mm=min_dr,
        min_annular_ring_mm=min_ar,
        min_solder_mask_bridge_mm=min_mb,
        max_drill_aspect_ratio=max_ratio,
        total_drills=ms.total_drills or bs.total_drills,
        plated_drills=ms.plated_drills or bs.plated_drills,
        non_plated_drills=ms.non_plated_drills or bs.non_plated_drills,
        blind_buried_vias=max(bs.blind_buried_vias, ms.blind_buried_vias),
        component_count=bs.component_count,
        smt_count=bs.smt_count,
        tht_count=bs.tht_count,
        unrouted_airwires=bs.unrouted_airwires,
        dead_copper_islands=bs.dead_copper_islands,
        bom_rows=ms.bom_rows,
        cpl_rows=ms.cpl_rows,
        error_count=err_cnt,
        warning_count=warn_cnt,
        info_count=info_cnt,
    )

    return PrototypeReviewReport(
        passed=(err_cnt == 0),
        target=target_label,
        profile_name=board_rep.profile_name,
        summary=combined_summary,
        gerber_layers=mfg_rep.gerber_layers,
        drill_layers=mfg_rep.drill_layers,
        issues=merged,
    )


class PCB_DfmReviewer:
    """Unified prototype DFM & deep Gerber/Excellon reviewer."""

    def __init__(
        self,
        profile: FabCapabilityProfile | None = None,
        rules: DeepDfmRules | None = None,
    ) -> None:
        if profile is not None and not isinstance(profile, FabCapabilityProfile):
            raise ValidationError("profile must be a FabCapabilityProfile instance")
        if rules is not None and not isinstance(rules, DeepDfmRules):
            raise ValidationError("rules must be a DeepDfmRules instance")
        self.profile: FabCapabilityProfile = profile if profile is not None else FabCapabilityProfile.standard()
        self.rules: DeepDfmRules = rules if rules is not None else DeepDfmRules()

    def review_board(
        self,
        board: PCB_Document,
        lib_registry: LIB_LibrariesList | None = None,
    ) -> PrototypeReviewReport:
        """Run board-level complex DFM checks (DFM201-DFM210)."""
        return review_board_dfm(
            board,
            rules=self.rules,
            profile=self.profile,
            lib_registry=lib_registry,
        )

    def review_manufacturing_dir(
        self,
        output_dir: str | Path,
    ) -> PrototypeReviewReport:
        """Run deep Gerber, Excellon, and BOM/CPL checks (DFM101-DFM114) on output_dir."""
        return review_manufacturing_bundle(
            output_dir,
            rules=self.rules,
            profile=self.profile,
        )

    def review_prototype(
        self,
        board: PCB_Document,
        output_dir: str | Path | None = None,
        lib_registry: LIB_LibrariesList | None = None,
        solder_mask_expansion_mm: float = 0.0,
    ) -> PrototypeReviewReport:
        """Execute combined board-level DFM + exported Gerber/Excellon prototype review."""
        if not isinstance(board, PCB_Document):
            raise ValidationError("board must be a PCB_Document instance")
        expansion = require_non_negative(solder_mask_expansion_mm, "solder_mask_expansion_mm")

        board_report = self.review_board(board, lib_registry=lib_registry)

        outline = board.get_board_outline()
        has_valid_outline = (
            len(outline) >= 4
            and is_closed_polygon(outline, tol=1e-4)
            and polygon_is_simple(outline[:-1])
            and polygon_area(outline[:-1]) > 0.0
        )
        if not has_valid_outline:
            return board_report

        mfg = PCB_ManufactureData()
        export_sig = inspect.signature(mfg.export_all)

        def _export_and_review(target_path: Path) -> PrototypeReviewReport:
            try:
                if "solder_mask_expansion_mm" in export_sig.parameters:
                    mfg.export_all(board, target_path, solder_mask_expansion_mm=expansion)
                else:
                    mfg.export_all(board, target_path)
            except ExportError:
                return board_report
            mfg_report = self.review_manufacturing_dir(target_path)
            return _merge_and_dedup_reports(board_report, mfg_report, target_label=board.name)

        if output_dir is not None:
            return _export_and_review(Path(output_dir))

        with tempfile.TemporaryDirectory() as tmp_dir:
            return _export_and_review(Path(tmp_dir))


def format_prototype_review_markdown(report: PrototypeReviewReport) -> str:
    """Format a PrototypeReviewReport into a production sign-off Markdown report."""
    s = report.summary
    status = "PASSED" if report.passed else "FAILED"
    dim_str = (
        f"{s.board_width_mm:.2f} x {s.board_height_mm:.2f} mm"
        if s.board_width_mm is not None and s.board_height_mm is not None
        else "N/A"
    )
    lines: list[str] = [
        f"# Prototype Manufacturing Review — {report.target}",
        "",
        f"- **Status**: **{status}**",
        f"- **Profile**: `{report.profile_name}`",
        f"- **Recommended Fab Tier**: `{s.recommended_fab_tier.value}`",
        f"- **Board Size / Layers / Thickness**: {dim_str} | {s.copper_layers}-layer | {s.board_thickness_mm:.2f} mm",
        f"- **Issues**: {s.error_count} ERROR, {s.warning_count} WARNING, {s.info_count} INFO",
        "",
        "## Geometry & Fabrication Metrics",
        "",
        "| Metric | Measured |",
        "| :--- | :--- |",
        f"| Min Trace Width | {f'{s.min_trace_width_mm:.4f} mm' if s.min_trace_width_mm is not None else 'N/A'} |",
        f"| Min Copper Clearance | {f'{s.min_copper_clearance_mm:.4f} mm' if s.min_copper_clearance_mm is not None else 'N/A'} |",
        f"| Min Drill Diameter | {f'{s.min_drill_mm:.4f} mm' if s.min_drill_mm is not None else 'N/A'} |",
        f"| Min Annular Ring | {f'{s.min_annular_ring_mm:.4f} mm' if s.min_annular_ring_mm is not None else 'N/A'} |",
        f"| Min Solder Mask Bridge | {f'{s.min_solder_mask_bridge_mm:.4f} mm' if s.min_solder_mask_bridge_mm is not None else 'N/A'} |",
        f"| Max Drill Aspect Ratio | {f'{s.max_drill_aspect_ratio:.2f}:1' if s.max_drill_aspect_ratio is not None else 'N/A'} |",
        f"| Drills (Plated / NPTH / Blind) | {s.total_drills} ({s.plated_drills} / {s.non_plated_drills} / {s.blind_buried_vias}) |",
        f"| Components (SMT / THT) | {s.component_count} ({s.smt_count} / {s.tht_count}) |",
        f"| Unrouted Airwires / Dead Islands | {s.unrouted_airwires} / {s.dead_copper_islands} |",
        f"| BOM / CPL Rows | {s.bom_rows} / {s.cpl_rows} |",
        "",
    ]

    if report.gerber_layers:
        lines.extend(
            [
                "## Gerber Layer Summary",
                "",
                "| File | Role | Segments | Arcs | Flashes | Regions | Min Trace | Min Spacing |",
                "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for gl in report.gerber_layers:
            tw = f"{gl.min_trace_width_mm:.3f}" if gl.min_trace_width_mm is not None else "-"
            sp = f"{gl.min_spacing_mm:.3f}" if gl.min_spacing_mm is not None else "-"
            lines.append(
                f"| `{gl.filename}` | {gl.role} | {gl.segment_count} | {gl.arc_count} | {gl.flash_count} | {gl.region_count} | {tw} | {sp} |"
            )
        lines.append("")

    if report.drill_layers:
        lines.extend(
            [
                "## Drill Layer Summary",
                "",
                "| File | Units | Tools | Plated | NPTH | Slots | Min Drill | Max Aspect | Duplicates |",
                "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for dl in report.drill_layers:
            md = f"{dl.min_drill_mm:.3f}" if dl.min_drill_mm is not None else "-"
            ar = f"{dl.max_aspect_ratio:.2f}:1" if dl.max_aspect_ratio is not None else "-"
            lines.append(
                f"| `{dl.filename}` | {dl.units or '-'} | {dl.tool_count} | {dl.plated_hits} | {dl.non_plated_hits} | {dl.slot_count} | {md} | {ar} | {dl.duplicate_hits} |"
            )
        lines.append("")

    if report.issues:
        lines.extend(
            [
                "## Findings",
                "",
                "| Severity | Code | Category | File / Layer | Message |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for iss in report.issues:
            loc = iss.file or iss.layer or "-"
            msg = iss.message.replace("|", "\\|")
            lines.append(f"| **{iss.severity}** | `{iss.code}` | {iss.category} | `{loc}` | {msg} |")
        lines.append("")
    else:
        lines.append("## Findings\n\nNo DFM issues detected.\n")

    return "\n".join(lines)
