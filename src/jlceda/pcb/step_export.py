"""ISO-10303-21 STEP AP214 (`AUTOMOTIVE_DESIGN`) 3D PCB B-Rep exporter and validator."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.errors import ExportError, ValidationError
from jlceda.core.geometry import (
    Point2D,
    distance_point_to_point,
    distance_point_to_segment,
    distance_segment_to_segment,
    is_closed_polygon,
    point_in_polygon,
    polygon_area,
    polygon_is_simple,
    rotate_point,
)
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import require_non_negative, require_positive
from jlceda.lib.models import PadType
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.primitives import (
    PCB_PrimitiveComponent,
    PCB_PrimitiveHole,
    PCB_PrimitivePad,
    PCB_PrimitiveRegion,
    _rot_rect_vertices,
    distance_polygon_to_polygon,
)
from jlceda.pcb.step_profiles import (
    STEP_COLOR_PALETTE,
    Component3DPart,
    GullWingLeadSpec,
    resolve_component_3d_model,
)

_PACKAGE_HEIGHT_RULES: tuple[tuple[str, float], ...] = (
    ("USB_TYPE_C", 3.20),
    ("USB-C", 3.20),
    ("USB_C", 3.20),
    ("TYPE-C", 3.20),
    ("TYPE_C", 3.20),
    ("HDR", 8.50),
    ("HEADER", 8.50),
    ("PINHEADER", 8.50),
    ("SOT-223", 1.70),
    ("SOT223", 1.70),
    ("SOT-23", 1.10),
    ("SOT23", 1.10),
    ("TSSOP", 1.10),
    ("SOIC-8", 1.75),
    ("SOIC8", 1.75),
    ("SOIC", 1.75),
    ("SOD-123", 1.10),
    ("SOD123", 1.10),
    ("XTAL", 0.85),
    ("CRYSTAL", 0.85),
    ("3225", 0.85),
    ("SW_TACT", 2.50),
    ("TACT", 2.50),
    ("QFN", 0.90),
    ("LQFP", 1.60),
    ("QFP", 1.60),
    ("DIP", 3.60),
    ("1206", 0.95),
    ("0805", 0.80),
    ("0603", 0.55),
    ("0402", 0.40),
)

_ENTITY_DEF_RE = re.compile(r"^#(\d+)\s*=\s*(.+)$", re.DOTALL)
_ENTITY_TYPE_RE = re.compile(r"^([A-Z0-9_]+)\s*\((.*)\)$", re.DOTALL)
_ENTITY_REF_RE = re.compile(r"#(\d+)")
_FILE_SCHEMA_RE = re.compile(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']*)'\s*\)\s*\)\s*;")
_CARTESIAN_POINT_RE = re.compile(
    r"^CARTESIAN_POINT\s*\(\s*'(?:[^']|'')*'\s*,\s*\(\s*"
    r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?)\s*,\s*"
    r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?)\s*,\s*"
    r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?)\s*\)\s*\)$"
)


class StepExportOptions(JlcBaseModel):
    """Options controlling ISO-10303-21 STEP AP214 3D PCB export."""

    board_thickness_mm: float = 1.6
    default_component_height_mm: float = 1.2
    include_components: bool = True
    output_path: str | Path | None = None
    detail_level: Literal["standard", "detailed"] = "standard"
    include_holes: bool = True
    include_colors: bool = True
    default_component_standoff_mm: float = 0.0

    @field_validator("board_thickness_mm", "default_component_height_mm", mode="before")
    @classmethod
    def _validate_positive_dims(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator("default_component_standoff_mm", mode="before")
    @classmethod
    def _validate_non_negative_standoff(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "default_component_standoff_mm")


class StepExportReport(JlcBaseModel):
    """Summary metrics produced by `export_board_step`."""

    board_name: str
    entity_count: int
    solid_count: int
    component_solids: int
    board_thickness_mm: float
    output_path: str | None = None
    detail_level: str = "standard"
    component_count: int = 0
    cutout_count: int = 0
    hole_count: int = 0
    styled_solids: int = 0


class StepValidationReport(JlcBaseModel):
    """Structural and referential integrity report from `validate_step_text`."""

    valid: bool
    schema_name: str
    entity_count: int
    solid_count: int
    errors: list[str] = Field(default_factory=list)


def _escape_step_str(text: str) -> str:
    """Encode arbitrary Unicode text into ISO-10303-21 single-quoted ASCII string content."""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if ch == "'":
            out.append("''")
        elif ch == "\\":
            out.append("\\\\")
        elif 32 <= code <= 126:
            out.append(ch)
        elif code <= 0xFFFF:
            out.append(f"\\X2\\{code:04X}\\X0\\")
        else:
            out.append(f"\\X4\\{code:08X}\\X0\\")
    return "".join(out)


def _fmt_float(val: float) -> str:
    cleaned = 0.0 if abs(val) < 1e-12 else float(val)
    text = f"{cleaned:.6f}".rstrip("0")
    if text.endswith("."):
        return text
    return text


def _signed_area(ring: list[Point2D]) -> float:
    n = len(ring)
    acc = 0.0
    for i in range(n):
        a = ring[i]
        b = ring[(i + 1) % n]
        acc += a.x * b.y - b.x * a.y
    return 0.5 * acc


def _clean_ccw_ring(points: list[Point2D]) -> list[Point2D]:
    """Deduplicate consecutive vertices and enforce CCW winding in the XY plane."""
    cleaned: list[Point2D] = []
    for pt in points:
        if not cleaned or distance_point_to_point(cleaned[-1], pt) > 1e-7:
            cleaned.append(Point2D(x=pt.x, y=pt.y))
    if len(cleaned) >= 2 and distance_point_to_point(cleaned[0], cleaned[-1]) <= 1e-7:
        cleaned.pop()
    if len(cleaned) < 3:
        raise ExportError("Cannot extrude polygon with fewer than 3 distinct vertices")
    if _signed_area(cleaned) < 0.0:
        cleaned.reverse()
    return cleaned


def _min_edge_distance_between_polygons(poly_a: list[Point2D], poly_b: list[Point2D]) -> float:
    na = len(poly_a)
    nb = len(poly_b)
    best = math.inf
    for i in range(na):
        a1 = poly_a[i]
        a2 = poly_a[(i + 1) % na]
        for j in range(nb):
            b1 = poly_b[j]
            b2 = poly_b[(j + 1) % nb]
            d = distance_segment_to_segment(a1, a2, b1, b2)
            if d < best:
                best = d
    return best


def _min_dist_point_to_polygon_edges(pt: Point2D, poly: list[Point2D]) -> float:
    n = len(poly)
    return min(
        distance_point_to_segment(pt, poly[i], poly[(i + 1) % n])
        for i in range(n)
    )


def _infer_component_height(comp: PCB_PrimitiveComponent, default_height_mm: float) -> float:
    explicit = comp.attributes.get("height_mm")
    if isinstance(explicit, (int, float)) and not isinstance(explicit, bool):
        val = float(explicit)
        if math.isfinite(val) and val > 0.0:
            return val

    tokens = " ".join(
        str(part)
        for part in (
            comp.name,
            comp.footprint_uuid,
            comp.value,
            comp.attributes.get("package", ""),
            comp.attributes.get("footprint", ""),
        )
        if part
    ).upper()

    for key, height in _PACKAGE_HEIGHT_RULES:
        if key in tokens:
            return height
    return default_height_mm


def _local_to_world_xy(comp: PCB_PrimitiveComponent, pt: Point2D) -> Point2D:
    mirrored = comp.layer == int(PCB_LayerId.BOTTOM_LAYER)
    rot = rotate_point(pt, Point2D(x=0.0, y=0.0), comp.rotation, mirrored=mirrored)
    return Point2D(x=comp.x + rot.x, y=comp.y + rot.y)


def _local_to_world_z(comp_layer: int, z_local: float, board_thickness_mm: float) -> float:
    if comp_layer == int(PCB_LayerId.BOTTOM_LAYER):
        return -z_local
    return board_thickness_mm + z_local


def _component_world_footprint_polygon(comp: PCB_PrimitiveComponent) -> list[Point2D]:
    """Compute a 4-vertex rotated world-space footprint rectangle from pad extents + margin."""
    if comp.pads:
        min_lx = math.inf
        min_ly = math.inf
        max_lx = -math.inf
        max_ly = -math.inf
        for pad in comp.pads:
            corners = _rot_rect_vertices(pad.x, pad.y, pad.width, pad.height, pad.rotation)
            for corner in corners:
                if corner.x < min_lx:
                    min_lx = corner.x
                if corner.x > max_lx:
                    max_lx = corner.x
                if corner.y < min_ly:
                    min_ly = corner.y
                if corner.y > max_ly:
                    max_ly = corner.y
        margin = 0.20
        local_corners = [
            Point2D(x=min_lx - margin, y=min_ly - margin),
            Point2D(x=max_lx + margin, y=min_ly - margin),
            Point2D(x=max_lx + margin, y=max_ly + margin),
            Point2D(x=min_lx - margin, y=max_ly + margin),
        ]
    else:
        half = 1.0
        local_corners = [
            Point2D(x=-half, y=-half),
            Point2D(x=half, y=-half),
            Point2D(x=half, y=half),
            Point2D(x=-half, y=half),
        ]

    world_pts = [_local_to_world_xy(comp, pt) for pt in local_corners]
    return _clean_ccw_ring(world_pts)


def _component_standard_polygon(
    comp: PCB_PrimitiveComponent,
    default_height_mm: float = 1.2,
    default_standoff_mm: float = 0.0,
) -> tuple[list[Point2D], bool, Point2D | None, float | None, float]:
    """Refine standard-mode silhouette (Pin-1 chamfer for multi-pad ICs or cylinder)."""
    model = resolve_component_3d_model(
        comp,
        default_height_mm=default_height_mm,
        default_standoff_mm=default_standoff_mm,
    )
    if model.standard_is_cylinder and model.standard_center_xy is not None and model.standard_radius is not None:
        w_center = _local_to_world_xy(comp, model.standard_center_xy)
        return (
            _clean_ccw_ring([_local_to_world_xy(comp, pt) for pt in model.standard_polygon_2d]),
            True,
            w_center,
            model.standard_radius,
            model.total_height_mm,
        )

    if len(model.standard_polygon_2d) >= 5:
        world_pts = [_local_to_world_xy(comp, pt) for pt in model.standard_polygon_2d]
        return (_clean_ccw_ring(world_pts), False, None, None, model.total_height_mm)

    return (_component_world_footprint_polygon(comp), False, None, None, model.total_height_mm)


def _newell_normal_3d(pts: list[tuple[float, float, float]]) -> tuple[float, float, float]:
    nx = 0.0
    ny = 0.0
    nz = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1, z1 = pts[i]
        x2, y2, z2 = pts[(i + 1) % n]
        nx += (y1 - y2) * (z1 + z2)
        ny += (z1 - z2) * (x1 + x2)
        nz += (x1 - x2) * (y1 + y2)
    norm = math.sqrt(nx * nx + ny * ny + nz * nz)
    if norm <= 1e-12:
        raise ExportError("Degenerate 3D planar face with zero normal")
    return (nx / norm, ny / norm, nz / norm)


def _sub3(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross3(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _dot3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _gull_wing_local_caps(
    comp: PCB_PrimitiveComponent,
    spec: GullWingLeadSpec,
    board_thickness_mm: float,
) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    """Compute world 3D end-cap polygons for a bent gull-wing lead."""
    dx = spec.foot_xy.x - spec.shoulder_xy.x
    dy = spec.foot_xy.y - spec.shoulder_xy.y
    span = math.hypot(dx, dy)
    if span <= 1e-6:
        raise ExportError("Degenerate gull-wing lead with zero horizontal span")
    ux, uy = dx / span, dy / span
    vx, vy = -uy, ux

    t = spec.lead_thickness_mm
    z_sh = max(spec.z_shoulder_top, spec.z_foot_bottom + 2.15 * t)
    z_fb = spec.z_foot_bottom
    u1 = 0.32 * span
    u2 = 0.58 * span
    k = min(0.10 * span, t * 0.65)
    if u1 - k <= 0.02 * span:
        k = max(0.01 * span, u1 * 0.5)

    profile_uz: list[tuple[float, float]] = [
        (0.0, z_sh),
        (0.0, z_sh - t),
        (u1 - k, z_sh - t),
        (u2 - k, z_fb),
        (span, z_fb),
        (span, z_fb + t),
        (u2, z_fb + t),
        (u1, z_sh),
    ]

    half_w = spec.width_mm * 0.5
    cap_a: list[tuple[float, float, float]] = []
    cap_b: list[tuple[float, float, float]] = []
    for u, z_loc in profile_uz:
        la = Point2D(
            x=spec.shoulder_xy.x + u * ux - half_w * vx,
            y=spec.shoulder_xy.y + u * uy - half_w * vy,
        )
        lb = Point2D(
            x=spec.shoulder_xy.x + u * ux + half_w * vx,
            y=spec.shoulder_xy.y + u * uy + half_w * vy,
        )
        wa = _local_to_world_xy(comp, la)
        wb = _local_to_world_xy(comp, lb)
        wz = _local_to_world_z(comp.layer, z_loc, board_thickness_mm)
        cap_a.append((wa.x, wa.y, wz))
        cap_b.append((wb.x, wb.y, wz))
    return cap_a, cap_b


class _StepBuilder:
    """Sequential ISO-10303-21 entity allocator, B-Rep builder, and AP214 style manager."""

    def __init__(self) -> None:
        self._next_id = 1
        self.entities: list[tuple[int, str]] = []
        self.solid_ids: list[int] = []
        self._style_assignments: dict[tuple[float, float, float], int] = {}
        self._styled_item_ids: list[int] = []

    def add(self, body: str) -> int:
        eid = self._next_id
        self._next_id += 1
        self.entities.append((eid, body))
        return eid

    def point(self, x: float, y: float, z: float, label: str = "") -> int:
        return self.add(
            f"CARTESIAN_POINT('{_escape_step_str(label)}',"
            f"({_fmt_float(x)},{_fmt_float(y)},{_fmt_float(z)}))"
        )

    def direction(self, dx: float, dy: float, dz: float, label: str = "") -> int:
        norm = math.sqrt(dx * dx + dy * dy + dz * dz)
        if norm <= 1e-12:
            raise ExportError("Zero-length direction vector in STEP B-Rep geometry")
        ux, uy, uz = dx / norm, dy / norm, dz / norm
        return self.add(
            f"DIRECTION('{_escape_step_str(label)}',"
            f"({_fmt_float(ux)},{_fmt_float(uy)},{_fmt_float(uz)}))"
        )

    def axis2_placement(
        self,
        origin_xyz: tuple[float, float, float],
        z_dir: tuple[float, float, float],
        x_dir: tuple[float, float, float],
        label: str = "",
    ) -> int:
        p_id = self.point(*origin_xyz)
        z_id = self.direction(*z_dir)
        x_id = self.direction(*x_dir)
        return self.add(
            f"AXIS2_PLACEMENT_3D('{_escape_step_str(label)}',#{p_id},#{z_id},#{x_id})"
        )

    def attach_style(self, solid_id: int, color_rgb: tuple[float, float, float]) -> int:
        key = (round(color_rgb[0], 4), round(color_rgb[1], 4), round(color_rgb[2], 4))
        psa_id = self._style_assignments.get(key)
        if psa_id is None:
            col_id = self.add(
                f"COLOUR_RGB('',{_fmt_float(key[0])},{_fmt_float(key[1])},{_fmt_float(key[2])})"
            )
            ssfa_id = self.add(f"SURFACE_STYLE_FILL_AREA(#{col_id})")
            sss_id = self.add(f"SURFACE_SIDE_STYLE('',(#{ssfa_id}))")
            ssu_id = self.add(f"SURFACE_STYLE_USAGE(.BOTH.,#{sss_id})")
            psa_id = self.add(f"PRESENTATION_STYLE_ASSIGNMENT((#{ssu_id}))")
            self._style_assignments[key] = psa_id
        styled_id = self.add(f"STYLED_ITEM('color',(#{psa_id}),#{solid_id})")
        self._styled_item_ids.append(styled_id)
        return styled_id

    def finalize_styles(self, geom_ctx: int) -> int | None:
        if not self._styled_item_ids:
            return None
        refs = ",".join(f"#{sid}" for sid in self._styled_item_ids)
        return self.add(
            f"MECHANICAL_DESIGN_GEOMETRIC_PRESENTATION_REPRESENTATION('',({refs}),#{geom_ctx})"
        )

    @property
    def styled_solid_count(self) -> int:
        return len(self._styled_item_ids)

    def _edge_curve(
        self,
        v_start: int,
        p_start: tuple[float, float, float],
        v_end: int,
        p_end: tuple[float, float, float],
    ) -> int:
        dx = p_end[0] - p_start[0]
        dy = p_end[1] - p_start[1]
        dz = p_end[2] - p_start[2]
        line_pt = self.point(*p_start)
        line_dir = self.direction(dx, dy, dz)
        vec_id = self.add(f"VECTOR('',#{line_dir},1.)")
        line_id = self.add(f"LINE('',#{line_pt},#{vec_id})")
        return self.add(f"EDGE_CURVE('',#{v_start},#{v_end},#{line_id},.T.)")

    def _make_bound(
        self,
        oriented_edges: list[tuple[int, bool]],
        *,
        is_outer: bool,
    ) -> int:
        oe_ids: list[int] = []
        for edge_id, same_sense in oriented_edges:
            flag = ".T." if same_sense else ".F."
            oe_ids.append(self.add(f"ORIENTED_EDGE('',*,*,#{edge_id},{flag})"))
        oe_list = ",".join(f"#{oid}" for oid in oe_ids)
        loop_id = self.add(f"EDGE_LOOP('',({oe_list}))")
        bound_type = "FACE_OUTER_BOUND" if is_outer else "FACE_BOUND"
        return self.add(f"{bound_type}('',#{loop_id},.T.)")

    def _planar_face(
        self,
        oriented_edges: list[tuple[int, bool]],
        plane_origin: tuple[float, float, float],
        plane_normal: tuple[float, float, float],
        plane_x_axis: tuple[float, float, float],
        inner_loops: list[list[tuple[int, bool]]] | None = None,
    ) -> int:
        bound_ids = [self._make_bound(oriented_edges, is_outer=True)]
        if inner_loops:
            for hole_edges in inner_loops:
                bound_ids.append(self._make_bound(hole_edges, is_outer=False))
        bound_list = ",".join(f"#{bid}" for bid in bound_ids)
        axis_id = self.axis2_placement(plane_origin, plane_normal, plane_x_axis)
        plane_id = self.add(f"PLANE('',#{axis_id})")
        return self.add(f"ADVANCED_FACE('',({bound_list}),#{plane_id},.T.)")

    def add_extruded_prism(
        self,
        name: str,
        polygon_2d: list[Point2D],
        z_bottom: float,
        z_top: float,
        color_rgb: tuple[float, float, float] | None = None,
    ) -> int:
        """Build a watertight 2-manifold extruded prism MANIFOLD_SOLID_BREP."""
        ring = _clean_ccw_ring(polygon_2d)
        if z_top <= z_bottom:
            raise ExportError(
                f"Extrusion z_top ({z_top}) must exceed z_bottom ({z_bottom}) for {name!r}"
            )

        n = len(ring)
        bot_coords = [(pt.x, pt.y, z_bottom) for pt in ring]
        top_coords = [(pt.x, pt.y, z_top) for pt in ring]

        v_bot: list[int] = []
        v_top: list[int] = []
        for idx in range(n):
            pb = self.point(*bot_coords[idx])
            v_bot.append(self.add(f"VERTEX_POINT('',#{pb})"))
            pt_id = self.point(*top_coords[idx])
            v_top.append(self.add(f"VERTEX_POINT('',#{pt_id})"))

        e_bot: list[int] = []
        e_top: list[int] = []
        e_vert: list[int] = []
        for idx in range(n):
            nxt = (idx + 1) % n
            e_bot.append(
                self._edge_curve(v_bot[idx], bot_coords[idx], v_bot[nxt], bot_coords[nxt])
            )
            e_top.append(
                self._edge_curve(v_top[idx], top_coords[idx], v_top[nxt], top_coords[nxt])
            )
            e_vert.append(
                self._edge_curve(v_bot[idx], bot_coords[idx], v_top[idx], top_coords[idx])
            )

        faces: list[int] = []
        bot_loop = [(e_bot[idx], False) for idx in range(n - 1, -1, -1)]
        faces.append(
            self._planar_face(bot_loop, bot_coords[0], (0.0, 0.0, -1.0), (1.0, 0.0, 0.0))
        )
        top_loop = [(e_top[idx], True) for idx in range(n)]
        faces.append(
            self._planar_face(top_loop, top_coords[0], (0.0, 0.0, 1.0), (1.0, 0.0, 0.0))
        )

        for idx in range(n):
            nxt = (idx + 1) % n
            dx = ring[nxt].x - ring[idx].x
            dy = ring[nxt].y - ring[idx].y
            side_loop = [
                (e_bot[idx], True),
                (e_vert[nxt], True),
                (e_top[idx], False),
                (e_vert[idx], False),
            ]
            faces.append(
                self._planar_face(side_loop, bot_coords[idx], (dy, -dx, 0.0), (dx, dy, 0.0))
            )

        face_refs = ",".join(f"#{fid}" for fid in faces)
        shell_id = self.add(f"CLOSED_SHELL('',({face_refs}))")
        solid_id = self.add(
            f"MANIFOLD_SOLID_BREP('{_escape_step_str(name)}',#{shell_id})"
        )
        self.solid_ids.append(solid_id)
        if color_rgb is not None:
            self.attach_style(solid_id, color_rgb)
        return solid_id

    def add_extruded_prism_with_holes(
        self,
        name: str,
        outer_ring: list[Point2D],
        hole_rings: list[list[Point2D]],
        cyl_holes: list[tuple[float, float, float]],
        z_bottom: float,
        z_top: float,
        color_rgb: tuple[float, float, float] | None = None,
    ) -> tuple[int, int, int]:
        """Build a watertight 2-manifold prism with interior polygon cutouts and cylindrical holes."""
        ring = _clean_ccw_ring(outer_ring)
        if z_top <= z_bottom:
            raise ExportError(
                f"Extrusion z_top ({z_top}) must exceed z_bottom ({z_bottom}) for {name!r}"
            )

        # Deterministic filtering of cutout polygons
        kept_cutouts: list[list[Point2D]] = []
        for raw_hole in hole_rings:
            try:
                cand = _clean_ccw_ring(raw_hole)
            except ExportError:
                continue
            if not polygon_is_simple(cand) or polygon_area(cand) <= 1e-6:
                continue
            if not all(point_in_polygon(pt, ring) for pt in cand):
                continue
            if _min_edge_distance_between_polygons(cand, ring) <= 1e-3:
                continue
            if any(distance_polygon_to_polygon(cand, prev) <= 1e-3 for prev in kept_cutouts):
                continue
            kept_cutouts.append(cand)

        # Deterministic filtering & deduplication of circular drill holes (largest diam wins on overlap)
        sorted_cyl = sorted(
            cyl_holes,
            key=lambda item: (-float(item[2]), float(item[0]), float(item[1])),
        )
        kept_holes: list[tuple[float, float, float]] = []
        for cx, cy, diam in sorted_cyl:
            if not (math.isfinite(cx) and math.isfinite(cy) and math.isfinite(diam)):
                continue
            radius = float(diam) * 0.5
            if radius <= 5e-4:
                continue
            center = Point2D(x=float(cx), y=float(cy))
            if not point_in_polygon(center, ring):
                continue
            if _min_dist_point_to_polygon_edges(center, ring) - radius <= 1e-3:
                continue
            inside_cutout = False
            for h_ring in kept_cutouts:
                if point_in_polygon(center, h_ring) or (
                    _min_dist_point_to_polygon_edges(center, h_ring) - radius <= 1e-3
                ):
                    inside_cutout = True
                    break
            if inside_cutout:
                continue
            if any(
                math.hypot(cx - ox, cy - oy) - (radius + orad) <= 1e-3
                for ox, oy, orad in kept_holes
            ):
                continue
            kept_holes.append((float(cx), float(cy), radius))

        if not kept_cutouts and not kept_holes:
            solid_id = self.add_extruded_prism(name, ring, z_bottom, z_top, color_rgb=color_rgb)
            return solid_id, 0, 0

        # Outer shell vertices and edges
        n = len(ring)
        bot_coords = [(pt.x, pt.y, z_bottom) for pt in ring]
        top_coords = [(pt.x, pt.y, z_top) for pt in ring]
        v_bot = [self.add(f"VERTEX_POINT('',#{self.point(*c)})") for c in bot_coords]
        v_top = [self.add(f"VERTEX_POINT('',#{self.point(*c)})") for c in top_coords]

        e_bot: list[int] = []
        e_top: list[int] = []
        e_vert: list[int] = []
        for idx in range(n):
            nxt = (idx + 1) % n
            e_bot.append(self._edge_curve(v_bot[idx], bot_coords[idx], v_bot[nxt], bot_coords[nxt]))
            e_top.append(self._edge_curve(v_top[idx], top_coords[idx], v_top[nxt], top_coords[nxt]))
            e_vert.append(self._edge_curve(v_bot[idx], bot_coords[idx], v_top[idx], top_coords[idx]))

        faces: list[int] = []
        bot_inner_loops: list[list[tuple[int, bool]]] = []
        top_inner_loops: list[list[tuple[int, bool]]] = []

        # Polygonal cutout holes
        for h_ring in kept_cutouts:
            m = len(h_ring)
            h_bot_coords = [(pt.x, pt.y, z_bottom) for pt in h_ring]
            h_top_coords = [(pt.x, pt.y, z_top) for pt in h_ring]
            hv_bot = [self.add(f"VERTEX_POINT('',#{self.point(*c)})") for c in h_bot_coords]
            hv_top = [self.add(f"VERTEX_POINT('',#{self.point(*c)})") for c in h_top_coords]
            he_bot: list[int] = []
            he_top: list[int] = []
            he_vert: list[int] = []
            for j in range(m):
                nxt = (j + 1) % m
                he_bot.append(self._edge_curve(hv_bot[j], h_bot_coords[j], hv_bot[nxt], h_bot_coords[nxt]))
                he_top.append(self._edge_curve(hv_top[j], h_top_coords[j], hv_top[nxt], h_top_coords[nxt]))
                he_vert.append(self._edge_curve(hv_bot[j], h_bot_coords[j], hv_top[j], h_top_coords[j]))

            bot_inner_loops.append([(he_bot[j], True) for j in range(m)])
            top_inner_loops.append([(he_top[j], False) for j in range(m - 1, -1, -1)])
            for j in range(m):
                nxt = (j + 1) % m
                dx = h_ring[nxt].x - h_ring[j].x
                dy = h_ring[nxt].y - h_ring[j].y
                wall_loop = [
                    (he_bot[j], False),
                    (he_vert[j], True),
                    (he_top[j], True),
                    (he_vert[nxt], False),
                ]
                faces.append(
                    self._planar_face(wall_loop, h_bot_coords[j], (-dy, dx, 0.0), (-dx, -dy, 0.0))
                )

        # Circular drill holes via CYLINDRICAL_SURFACE (.F. inward sense) + two 180 deg CIRCLE arcs
        for cx, cy, radius in kept_holes:
            p_b0 = (cx + radius, cy, z_bottom)
            p_b1 = (cx - radius, cy, z_bottom)
            p_t0 = (cx + radius, cy, z_top)
            p_t1 = (cx - radius, cy, z_top)

            vb0 = self.add(f"VERTEX_POINT('',#{self.point(*p_b0)})")
            vb1 = self.add(f"VERTEX_POINT('',#{self.point(*p_b1)})")
            vt0 = self.add(f"VERTEX_POINT('',#{self.point(*p_t0)})")
            vt1 = self.add(f"VERTEX_POINT('',#{self.point(*p_t1)})")

            ax_bot = self.axis2_placement((cx, cy, z_bottom), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0))
            ax_top = self.axis2_placement((cx, cy, z_top), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0))
            c_bot = self.add(f"CIRCLE('',#{ax_bot},{_fmt_float(radius)})")
            c_top = self.add(f"CIRCLE('',#{ax_top},{_fmt_float(radius)})")

            eb0 = self.add(f"EDGE_CURVE('',#{vb0},#{vb1},#{c_bot},.T.)")
            eb1 = self.add(f"EDGE_CURVE('',#{vb1},#{vb0},#{c_bot},.T.)")
            et0 = self.add(f"EDGE_CURVE('',#{vt0},#{vt1},#{c_top},.T.)")
            et1 = self.add(f"EDGE_CURVE('',#{vt1},#{vt0},#{c_top},.T.)")
            ev0 = self._edge_curve(vb0, p_b0, vt0, p_t0)
            ev1 = self._edge_curve(vb1, p_b1, vt1, p_t1)

            bot_inner_loops.append([(eb0, True), (eb1, True)])
            top_inner_loops.append([(et1, False), (et0, False)])

            cyl_surf = self.add(f"CYLINDRICAL_SURFACE('',#{ax_bot},{_fmt_float(radius)})")
            b_half0 = self._make_bound(
                [(eb0, False), (ev0, True), (et0, True), (ev1, False)],
                is_outer=True,
            )
            b_half1 = self._make_bound(
                [(eb1, False), (ev1, True), (et1, True), (ev0, False)],
                is_outer=True,
            )
            faces.append(self.add(f"ADVANCED_FACE('',(#{b_half0}),#{cyl_surf},.F.)"))
            faces.append(self.add(f"ADVANCED_FACE('',(#{b_half1}),#{cyl_surf},.F.)"))

        # Bottom & Top outer faces with FACE_BOUND inner loops
        bot_outer = [(e_bot[idx], False) for idx in range(n - 1, -1, -1)]
        faces.append(
            self._planar_face(
                bot_outer,
                bot_coords[0],
                (0.0, 0.0, -1.0),
                (1.0, 0.0, 0.0),
                inner_loops=bot_inner_loops,
            )
        )
        top_outer = [(e_top[idx], True) for idx in range(n)]
        faces.append(
            self._planar_face(
                top_outer,
                top_coords[0],
                (0.0, 0.0, 1.0),
                (1.0, 0.0, 0.0),
                inner_loops=top_inner_loops,
            )
        )

        # Outer side faces
        for idx in range(n):
            nxt = (idx + 1) % n
            dx = ring[nxt].x - ring[idx].x
            dy = ring[nxt].y - ring[idx].y
            side_loop = [
                (e_bot[idx], True),
                (e_vert[nxt], True),
                (e_top[idx], False),
                (e_vert[idx], False),
            ]
            faces.append(
                self._planar_face(side_loop, bot_coords[idx], (dy, -dx, 0.0), (dx, dy, 0.0))
            )

        face_refs = ",".join(f"#{fid}" for fid in faces)
        shell_id = self.add(f"CLOSED_SHELL('',({face_refs}))")
        solid_id = self.add(
            f"MANIFOLD_SOLID_BREP('{_escape_step_str(name)}',#{shell_id})"
        )
        self.solid_ids.append(solid_id)
        if color_rgb is not None:
            self.attach_style(solid_id, color_rgb)
        return solid_id, len(kept_cutouts), len(kept_holes)

    def add_cylinder(
        self,
        name: str,
        center_xy: Point2D,
        radius: float,
        z_bottom: float,
        z_top: float,
        color_rgb: tuple[float, float, float] | None = None,
    ) -> int:
        """Build a watertight 2-manifold solid cylinder MANIFOLD_SOLID_BREP (.T. outward sense)."""
        if radius <= 0.0:
            raise ExportError(f"Cylinder radius must be > 0 for {name!r}")
        if z_top <= z_bottom:
            raise ExportError(f"Cylinder z_top ({z_top}) must exceed z_bottom ({z_bottom}) for {name!r}")

        cx, cy = float(center_xy.x), float(center_xy.y)
        r = float(radius)
        p_b0 = (cx + r, cy, z_bottom)
        p_b1 = (cx - r, cy, z_bottom)
        p_t0 = (cx + r, cy, z_top)
        p_t1 = (cx - r, cy, z_top)

        vb0 = self.add(f"VERTEX_POINT('',#{self.point(*p_b0)})")
        vb1 = self.add(f"VERTEX_POINT('',#{self.point(*p_b1)})")
        vt0 = self.add(f"VERTEX_POINT('',#{self.point(*p_t0)})")
        vt1 = self.add(f"VERTEX_POINT('',#{self.point(*p_t1)})")

        ax_bot = self.axis2_placement((cx, cy, z_bottom), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0))
        ax_top = self.axis2_placement((cx, cy, z_top), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0))
        c_bot = self.add(f"CIRCLE('',#{ax_bot},{_fmt_float(r)})")
        c_top = self.add(f"CIRCLE('',#{ax_top},{_fmt_float(r)})")

        eb0 = self.add(f"EDGE_CURVE('',#{vb0},#{vb1},#{c_bot},.T.)")
        eb1 = self.add(f"EDGE_CURVE('',#{vb1},#{vb0},#{c_bot},.T.)")
        et0 = self.add(f"EDGE_CURVE('',#{vt0},#{vt1},#{c_top},.T.)")
        et1 = self.add(f"EDGE_CURVE('',#{vt1},#{vt0},#{c_top},.T.)")
        ev0 = self._edge_curve(vb0, p_b0, vt0, p_t0)
        ev1 = self._edge_curve(vb1, p_b1, vt1, p_t1)

        f_bot = self._planar_face(
            [(eb1, False), (eb0, False)],
            (cx, cy, z_bottom),
            (0.0, 0.0, -1.0),
            (1.0, 0.0, 0.0),
        )
        f_top = self._planar_face(
            [(et0, True), (et1, True)],
            (cx, cy, z_top),
            (0.0, 0.0, 1.0),
            (1.0, 0.0, 0.0),
        )

        cyl_surf = self.add(f"CYLINDRICAL_SURFACE('',#{ax_bot},{_fmt_float(r)})")
        b_half0 = self._make_bound(
            [(eb0, True), (ev1, True), (et0, False), (ev0, False)],
            is_outer=True,
        )
        b_half1 = self._make_bound(
            [(eb1, True), (ev0, True), (et1, False), (ev1, False)],
            is_outer=True,
        )
        f_cyl0 = self.add(f"ADVANCED_FACE('',(#{b_half0}),#{cyl_surf},.T.)")
        f_cyl1 = self.add(f"ADVANCED_FACE('',(#{b_half1}),#{cyl_surf},.T.)")

        shell_id = self.add(f"CLOSED_SHELL('',(#{f_bot},#{f_top},#{f_cyl0},#{f_cyl1}))")
        solid_id = self.add(
            f"MANIFOLD_SOLID_BREP('{_escape_step_str(name)}',#{shell_id})"
        )
        self.solid_ids.append(solid_id)
        if color_rgb is not None:
            self.attach_style(solid_id, color_rgb)
        return solid_id

    def add_extruded_profile_3d(
        self,
        name: str,
        cap_a_3d: list[tuple[float, float, float]],
        cap_b_3d: list[tuple[float, float, float]],
        color_rgb: tuple[float, float, float] | None = None,
    ) -> int:
        """Build a watertight 2-manifold prism between two parallel offset 3D profile caps."""
        n = len(cap_a_3d)
        if n < 3 or len(cap_b_3d) != n:
            raise ExportError(f"Profile caps for {name!r} must have matching >= 3 vertices")

        n_a = _newell_normal_3d(cap_a_3d)
        span_vec = _sub3(cap_b_3d[0], cap_a_3d[0])
        # Ensure cap_a points OUTWARD (away from cap_b)
        if _dot3(n_a, span_vec) > 0.0:
            cap_a_3d = list(reversed(cap_a_3d))
            cap_b_3d = list(reversed(cap_b_3d))
            n_a = (-n_a[0], -n_a[1], -n_a[2])
        n_b = (-n_a[0], -n_a[1], -n_a[2])

        v_a = [self.add(f"VERTEX_POINT('',#{self.point(*pt)})") for pt in cap_a_3d]
        v_b = [self.add(f"VERTEX_POINT('',#{self.point(*pt)})") for pt in cap_b_3d]

        e_a: list[int] = []
        e_b: list[int] = []
        e_span: list[int] = []
        for i in range(n):
            nxt = (i + 1) % n
            e_a.append(self._edge_curve(v_a[i], cap_a_3d[i], v_a[nxt], cap_a_3d[nxt]))
            e_b.append(self._edge_curve(v_b[i], cap_b_3d[i], v_b[nxt], cap_b_3d[nxt]))
            e_span.append(self._edge_curve(v_a[i], cap_a_3d[i], v_b[i], cap_b_3d[i]))

        x_a = _sub3(cap_a_3d[1], cap_a_3d[0])
        faces: list[int] = [
            self._planar_face([(e_a[i], True) for i in range(n)], cap_a_3d[0], n_a, x_a),
            self._planar_face([(e_b[i], False) for i in range(n - 1, -1, -1)], cap_b_3d[0], n_b, x_a),
        ]

        # Side faces: cap_a_3d is CCW viewed from outside along n_a -> solid lies along -n_a (== span_vec),
        # so cap_a[i] -> cap_a[nxt] -> cap_b[nxt] -> cap_b[i] has outward normal edge_vec x span_vec?
        # Wait: let's compute exact outward normal = cross(cap_b[i]-cap_a[i], cap_a[nxt]-cap_a[i])
        # and verify against n_a/cap ordering!
        for i in range(n):
            nxt = (i + 1) % n
            edge_dir = _sub3(cap_a_3d[nxt], cap_a_3d[i])
            side_n = _cross3(span_vec, edge_dir)
            # In right-hand rule, cap_a[i]->cap_a[nxt] is forward along e_a[i];
            # loop (e_a[i], F), (e_span[i], T), (e_b[i], T), (e_span[nxt], F)
            # traverses: cap_a[nxt] -> cap_a[i] -> cap_b[i] -> cap_b[nxt] -> cap_a[nxt]
            # First two vectors: (-edge_dir) x (span_vec) = span_vec x edge_dir.
            # Check side_n vs outward: since cap_a is CCW when viewed from n_a,
            # cross(n_a, edge_dir) points INWARD into the polygon, so cross(edge_dir, n_a) points OUTWARD!
            # And span_vec has positive component along -n_a, so cross(span_vec, edge_dir) = cross(-n_a, edge_dir) = cross(edge_dir, n_a) = OUTWARD!
            side_loop = [
                (e_a[i], False),
                (e_span[i], True),
                (e_b[i], True),
                (e_span[nxt], False),
            ]
            faces.append(self._planar_face(side_loop, cap_a_3d[i], side_n, edge_dir))

        face_refs = ",".join(f"#{fid}" for fid in faces)
        shell_id = self.add(f"CLOSED_SHELL('',({face_refs}))")
        solid_id = self.add(
            f"MANIFOLD_SOLID_BREP('{_escape_step_str(name)}',#{shell_id})"
        )
        self.solid_ids.append(solid_id)
        if color_rgb is not None:
            self.attach_style(solid_id, color_rgb)
        return solid_id

    @property
    def entity_count(self) -> int:
        return len(self.entities)


def _collect_board_cutouts_and_holes(
    board: PCB_Document,
) -> tuple[list[list[Point2D]], list[tuple[float, float, float]]]:
    cutouts: list[list[Point2D]] = []
    holes: list[tuple[float, float, float]] = []

    for prim in board.list_primitives():
        if isinstance(prim, PCB_PrimitiveRegion) and prim.region_type == "CUTOUT":
            cutouts.append([Point2D(x=p.x, y=p.y) for p in prim.points])
        elif isinstance(prim, PCB_PrimitiveHole):
            holes.append((prim.x, prim.y, prim.diameter))
        elif isinstance(prim, PCB_PrimitivePad):
            if prim.pad_type in (PadType.THT, PadType.NPTH) and prim.drill_diameter > 0.0:
                holes.append((prim.x, prim.y, prim.drill_diameter))
        elif isinstance(prim, PCB_PrimitiveComponent):
            for pad in prim.pads:
                if pad.pad_type in (PadType.THT, PadType.NPTH) and pad.drill_diameter > 0.0:
                    wpos = prim.world_pad_position(pad.pad_number)
                    holes.append((wpos.x, wpos.y, pad.drill_diameter))
    return cutouts, holes


def _part_world_z_bounds(
    comp_layer: int,
    part: Component3DPart,
    board_thickness_mm: float,
) -> tuple[float, float]:
    if part.protrudes_through_board:
        if comp_layer == int(PCB_LayerId.BOTTOM_LAYER):
            return (-part.z_max, board_thickness_mm + part.protrusion_mm)
        return (-part.protrusion_mm, board_thickness_mm + part.z_max)
    if comp_layer == int(PCB_LayerId.BOTTOM_LAYER):
        return (-part.z_max, -part.z_min)
    return (board_thickness_mm + part.z_min, board_thickness_mm + part.z_max)


def export_board_step(
    board: PCB_Document,
    options: StepExportOptions | None = None,
) -> tuple[str, StepExportReport]:
    """Export PCB substrate and placed components to ISO-10303-21 STEP AP214 ASCII text."""
    if not isinstance(board, PCB_Document):
        raise ValidationError("board must be a PCB_Document instance")

    outline = board.get_board_outline()
    if (
        len(outline) < 4
        or not is_closed_polygon(outline, tol=1e-4)
        or not polygon_is_simple(outline[:-1])
        or polygon_area(outline[:-1]) <= 0.0
    ):
        raise ExportError(
            f"Cannot export STEP for PCB {board.name!r}: board outline is missing or invalid",
            details={"board": board.name, "outline_points": len(outline)},
        )

    opts = options if options is not None else StepExportOptions()
    builder = _StepBuilder()
    esc_board = _escape_step_str(board.name)
    detailed = opts.detail_level == "detailed"
    use_colors = detailed and opts.include_colors

    # AP214 product and geometric context scaffolding
    app_ctx = builder.add("APPLICATION_CONTEXT('automotive design')")
    builder.add(
        f"APPLICATION_PROTOCOL_DEFINITION('international standard','automotive_design',2000,#{app_ctx})"
    )
    prod_ctx = builder.add(f"PRODUCT_CONTEXT('',#{app_ctx},'mechanical')")
    product = builder.add(f"PRODUCT('{esc_board}','{esc_board}','',(#{prod_ctx}))")
    pdf = builder.add(f"PRODUCT_DEFINITION_FORMATION('','',#{product})")
    pdc = builder.add(f"PRODUCT_DEFINITION_CONTEXT('part definition',#{app_ctx},'design')")
    pd = builder.add(f"PRODUCT_DEFINITION('design','',#{pdf},#{pdc})")
    pds = builder.add(f"PRODUCT_DEFINITION_SHAPE('','',#{pd})")

    len_unit = builder.add("( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) )")
    ang_unit = builder.add("( NAMED_UNIT(*) PLANE_ANGLE_UNIT() SI_UNIT($,.RADIAN.) )")
    sa_unit = builder.add("( NAMED_UNIT(*) SI_UNIT($,.STERADIAN.) SOLID_ANGLE_UNIT() )")
    uncertainty = builder.add(
        f"UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(1.E-06),#{len_unit},"
        "'distance_accuracy_value','confusion accuracy')"
    )
    geom_ctx = builder.add(
        f"( GEOMETRIC_REPRESENTATION_CONTEXT(3) "
        f"GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#{uncertainty})) "
        f"GLOBAL_UNIT_ASSIGNED_CONTEXT((#{len_unit},#{ang_unit},#{sa_unit})) "
        f"REPRESENTATION_CONTEXT('Context #1','3D Context with UNIT and UNCERTAINTY') )"
    )
    origin_axis = builder.axis2_placement(
        (0.0, 0.0, 0.0),
        (0.0, 0.0, 1.0),
        (1.0, 0.0, 0.0),
        label="Origin",
    )

    # 1. PCB Substrate solid extruded [0, board_thickness_mm]
    board_ring = _clean_ccw_ring(outline[:-1])
    pcb_color = STEP_COLOR_PALETTE["pcb_green"] if use_colors else None
    cutout_count = 0
    hole_count = 0
    if detailed and opts.include_holes:
        raw_cutouts, raw_holes = _collect_board_cutouts_and_holes(board)
        _, cutout_count, hole_count = builder.add_extruded_prism_with_holes(
            f"{board.name}_Substrate",
            board_ring,
            raw_cutouts,
            raw_holes,
            0.0,
            opts.board_thickness_mm,
            color_rgb=pcb_color,
        )
    else:
        builder.add_extruded_prism(
            f"{board.name}_Substrate",
            board_ring,
            0.0,
            opts.board_thickness_mm,
            color_rgb=pcb_color,
        )

    # 2. Placed component solids
    component_solids = 0
    component_count = 0
    if opts.include_components:
        components = [
            prim
            for prim in board.list_primitives("component")
            if isinstance(prim, PCB_PrimitiveComponent)
        ]
        components.sort(key=lambda c: c.designator)
        component_count = len(components)

        for comp in components:
            solid_prefix = f"{comp.designator}_{comp.name}" if comp.name else comp.designator
            if not detailed:
                comp_ring, is_cyl, cyl_c, cyl_r, _ = _component_standard_polygon(
                    comp,
                    default_height_mm=opts.default_component_height_mm,
                    default_standoff_mm=opts.default_component_standoff_mm,
                )
                comp_h = _infer_component_height(comp, opts.default_component_height_mm)
                if comp.layer == int(PCB_LayerId.BOTTOM_LAYER):
                    z_lo = -comp_h - opts.default_component_standoff_mm
                    z_hi = -opts.default_component_standoff_mm
                else:
                    z_lo = opts.board_thickness_mm + opts.default_component_standoff_mm
                    z_hi = opts.board_thickness_mm + opts.default_component_standoff_mm + comp_h
                if is_cyl and cyl_c is not None and cyl_r is not None:
                    builder.add_cylinder(solid_prefix, cyl_c, cyl_r, z_lo, z_hi)
                else:
                    builder.add_extruded_prism(solid_prefix, comp_ring, z_lo, z_hi)
                component_solids += 1
                continue

            model = resolve_component_3d_model(
                comp,
                default_height_mm=opts.default_component_height_mm,
                default_standoff_mm=opts.default_component_standoff_mm,
            )
            for part in model.parts:
                part_label = f"{solid_prefix}_{part.part_role}"
                part_color = (
                    STEP_COLOR_PALETTE.get(part.color_key, STEP_COLOR_PALETTE["ic_epoxy"])
                    if use_colors
                    else None
                )
                if part.geometry_kind == "cylinder":
                    if part.center_xy is None or part.radius is None or part.radius <= 0.0:
                        continue
                    w_center = _local_to_world_xy(comp, part.center_xy)
                    z_lo, z_hi = _part_world_z_bounds(comp.layer, part, opts.board_thickness_mm)
                    if z_hi <= z_lo:
                        continue
                    builder.add_cylinder(
                        part_label,
                        w_center,
                        part.radius,
                        z_lo,
                        z_hi,
                        color_rgb=part_color,
                    )
                    component_solids += 1
                elif part.geometry_kind == "gull_wing":
                    if part.gull_wing is None:
                        continue
                    cap_a, cap_b = _gull_wing_local_caps(
                        comp, part.gull_wing, opts.board_thickness_mm
                    )
                    builder.add_extruded_profile_3d(
                        part_label, cap_a, cap_b, color_rgb=part_color
                    )
                    component_solids += 1
                else:
                    if len(part.polygon_2d) < 3:
                        continue
                    w_poly = [_local_to_world_xy(comp, pt) for pt in part.polygon_2d]
                    z_lo, z_hi = _part_world_z_bounds(comp.layer, part, opts.board_thickness_mm)
                    if z_hi <= z_lo:
                        continue
                    builder.add_extruded_prism(
                        part_label,
                        w_poly,
                        z_lo,
                        z_hi,
                        color_rgb=part_color,
                    )
                    component_solids += 1

    rep_items = ",".join(f"#{rid}" for rid in [origin_axis, *builder.solid_ids])
    absr = builder.add(
        f"ADVANCED_BREP_SHAPE_REPRESENTATION('{esc_board}',({rep_items}),#{geom_ctx})"
    )
    builder.add(f"SHAPE_DEFINITION_REPRESENTATION(#{pds},#{absr})")
    if use_colors:
        builder.finalize_styles(geom_ctx)

    header_lines = [
        "ISO-10303-21;",
        "HEADER;",
        "FILE_DESCRIPTION(('jlceda PCB 3D STEP AP214 Export'),'2;1');",
        (
            f"FILE_NAME('{esc_board}.step','2026-01-01T00:00:00',"
            "('jlceda'),('jlceda'),'jlceda STEP AP214 Exporter','jlceda','');"
        ),
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 1 1 1 1 }'));",
        "ENDSEC;",
        "DATA;",
    ]
    data_lines = [f"#{eid}={body};" for eid, body in builder.entities]
    footer_lines = [
        "ENDSEC;",
        "END-ISO-10303-21;",
    ]
    step_text = "\n".join(header_lines + data_lines + footer_lines) + "\n"

    saved_path: str | None = None
    if opts.output_path is not None:
        target = Path(opts.output_path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(step_text, encoding="utf-8")
        except OSError as exc:
            raise ExportError(f"Failed to write STEP file to {opts.output_path}: {exc}") from exc
        saved_path = str(target.resolve())

    report = StepExportReport(
        board_name=board.name,
        entity_count=builder.entity_count,
        solid_count=len(builder.solid_ids),
        component_solids=component_solids,
        board_thickness_mm=opts.board_thickness_mm,
        output_path=saved_path,
        detail_level=opts.detail_level,
        component_count=component_count,
        cutout_count=cutout_count,
        hole_count=hole_count,
        styled_solids=builder.styled_solid_count,
    )
    return step_text, report


def _strip_step_string_literals(expr: str) -> str:
    """Remove single-quoted STEP string literals so '#' inside text is not treated as a ref."""
    out: list[str] = []
    in_str = False
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch == "'":
            if in_str and i + 1 < n and expr[i + 1] == "'":
                i += 2
                continue
            in_str = not in_str
            i += 1
            continue
        if not in_str:
            out.append(ch)
        i += 1
    return "".join(out)


def _split_step_statements(section_text: str) -> list[str]:
    """Split a STEP section into ';'-terminated statements respecting single-quoted strings."""
    stmts: list[str] = []
    buf: list[str] = []
    in_str = False
    i = 0
    n = len(section_text)
    while i < n:
        ch = section_text[i]
        if ch == "'":
            buf.append(ch)
            if in_str and i + 1 < n and section_text[i + 1] == "'":
                buf.append(section_text[i + 1])
                i += 2
                continue
            in_str = not in_str
            i += 1
            continue
        if ch == ";" and not in_str:
            stmt = "".join(buf).strip()
            if stmt:
                stmts.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    trailing = "".join(buf).strip()
    if trailing:
        stmts.append(trailing)
    return stmts


def validate_step_text(step_text: str) -> StepValidationReport:
    """Validate ISO-10303-21 STEP ASCII framing, FILE_SCHEMA, entity IDs, references, and solids."""
    if not isinstance(step_text, str):
        raise ValidationError("step_text must be a string")

    errors: list[str] = []
    stripped = step_text.strip()
    if not stripped:
        return StepValidationReport(
            valid=False,
            schema_name="",
            entity_count=0,
            solid_count=0,
            errors=["STEP text is empty"],
        )

    if not stripped.startswith("ISO-10303-21;"):
        errors.append("Missing leading 'ISO-10303-21;' marker")
    if not stripped.endswith("END-ISO-10303-21;"):
        errors.append("Missing trailing 'END-ISO-10303-21;' marker")

    header_idx = stripped.find("HEADER;")
    data_idx = stripped.find("DATA;")
    if header_idx == -1:
        errors.append("Missing 'HEADER;' section")
    if data_idx == -1:
        errors.append("Missing 'DATA;' section")

    header_end_idx = stripped.find("ENDSEC;", header_idx) if header_idx != -1 else -1
    if header_idx != -1 and header_end_idx == -1:
        errors.append("HEADER section missing closing 'ENDSEC;'")
    if header_end_idx != -1 and data_idx != -1 and header_end_idx > data_idx:
        errors.append("HEADER 'ENDSEC;' appears after 'DATA;'")

    data_end_idx = stripped.find("ENDSEC;", data_idx) if data_idx != -1 else -1
    if data_idx != -1 and data_end_idx == -1:
        errors.append("DATA section missing closing 'ENDSEC;'")

    schema_name = ""
    if header_idx != -1 and header_end_idx != -1:
        header_body = stripped[header_idx + len("HEADER;") : header_end_idx]
        m_schema = _FILE_SCHEMA_RE.search(header_body)
        if m_schema is None or not m_schema.group(1).strip():
            errors.append("Missing or malformed FILE_SCHEMA in HEADER section")
        else:
            schema_name = m_schema.group(1).strip()
    else:
        m_schema = _FILE_SCHEMA_RE.search(stripped)
        if m_schema is None:
            errors.append("Missing FILE_SCHEMA declaration")
        else:
            schema_name = m_schema.group(1).strip()

    defined_ids: set[int] = set()
    entity_types: dict[int, str] = {}
    entity_refs: dict[int, list[int]] = {}
    referenced_ids: list[tuple[int, int]] = []
    solid_count = 0

    if data_idx != -1 and data_end_idx != -1 and data_end_idx > data_idx:
        data_body = stripped[data_idx + len("DATA;") : data_end_idx]
        statements = _split_step_statements(data_body)
        for stmt in statements:
            m_def = _ENTITY_DEF_RE.match(stmt)
            if m_def is None:
                errors.append(f"Malformed STEP DATA statement: {stmt[:80]!r}")
                continue
            eid = int(m_def.group(1))
            rhs = m_def.group(2).strip()
            if eid <= 0:
                errors.append(f"Entity ID must be positive, got #{eid}")
            elif eid in defined_ids:
                errors.append(f"Duplicate entity definition #{eid}")
            else:
                defined_ids.add(eid)

            rhs_no_str = _strip_step_string_literals(rhs)
            m_type = _ENTITY_TYPE_RE.match(rhs_no_str)
            etype = m_type.group(1) if m_type is not None else ""
            if eid > 0 and eid not in entity_types:
                entity_types[eid] = etype

            refs_in_stmt = [int(m_ref.group(1)) for m_ref in _ENTITY_REF_RE.finditer(rhs_no_str)]
            if eid > 0 and eid not in entity_refs:
                entity_refs[eid] = refs_in_stmt

            if etype == "MANIFOLD_SOLID_BREP":
                solid_count += 1
            for ref_id in refs_in_stmt:
                referenced_ids.append((eid, ref_id))

    dangling = sorted({ref_id for _, ref_id in referenced_ids if ref_id not in defined_ids})
    for ref_id in dangling:
        errors.append(f"Dangling entity reference #{ref_id}")

    # B-Rep & AP214 style structural hierarchy verification
    for eid, etype in entity_types.items():
        refs = entity_refs.get(eid, [])
        if etype == "MANIFOLD_SOLID_BREP":
            if len(refs) != 1 or entity_types.get(refs[0]) != "CLOSED_SHELL":
                errors.append(f"MANIFOLD_SOLID_BREP #{eid} must reference a CLOSED_SHELL")
        elif etype == "CLOSED_SHELL":
            if not refs or any(entity_types.get(rid) != "ADVANCED_FACE" for rid in refs if rid in entity_types):
                errors.append(f"CLOSED_SHELL #{eid} must reference one or more ADVANCED_FACE entities")
        elif etype == "ADVANCED_FACE":
            if len(refs) < 2:
                errors.append(f"ADVANCED_FACE #{eid} must reference bound(s) and a surface")
        elif etype == "STYLED_ITEM":
            if len(refs) < 2:
                errors.append(f"STYLED_ITEM #{eid} must reference style assignment and target item")

    if solid_count < 1:
        errors.append("STEP model contains zero MANIFOLD_SOLID_BREP solids")

    return StepValidationReport(
        valid=len(errors) == 0,
        schema_name=schema_name,
        entity_count=len(defined_ids),
        solid_count=solid_count,
        errors=errors,
    )


def inspect_step_summary(step_text: str) -> dict[str, Any]:
    """Inspect structural entity counts and global Z bounds of a STEP ASCII model."""
    if not isinstance(step_text, str):
        raise ValidationError("step_text must be a string")

    stripped = step_text.strip()
    data_idx = stripped.find("DATA;")
    data_end_idx = stripped.find("ENDSEC;", data_idx) if data_idx != -1 else -1

    counts: dict[str, int] = {
        "MANIFOLD_SOLID_BREP": 0,
        "CLOSED_SHELL": 0,
        "ADVANCED_FACE": 0,
        "FACE_OUTER_BOUND": 0,
        "FACE_BOUND": 0,
        "CYLINDRICAL_SURFACE": 0,
        "CIRCLE": 0,
        "STYLED_ITEM": 0,
        "COLOUR_RGB": 0,
    }
    entity_count = 0
    z_min = math.inf
    z_max = -math.inf

    if data_idx != -1 and data_end_idx != -1 and data_end_idx > data_idx:
        data_body = stripped[data_idx + len("DATA;") : data_end_idx]
        for stmt in _split_step_statements(data_body):
            m_def = _ENTITY_DEF_RE.match(stmt)
            if m_def is None:
                continue
            entity_count += 1
            rhs = m_def.group(2).strip()
            rhs_no_str = _strip_step_string_literals(rhs)
            m_type = _ENTITY_TYPE_RE.match(rhs_no_str)
            if m_type is not None:
                etype = m_type.group(1)
                if etype in counts:
                    counts[etype] += 1
                if etype == "CARTESIAN_POINT":
                    m_pt = _CARTESIAN_POINT_RE.match(rhs)
                    if m_pt is not None:
                        z_val = float(m_pt.group(3))
                        if z_val < z_min:
                            z_min = z_val
                        if z_val > z_max:
                            z_max = z_val

    return {
        "entity_count": entity_count,
        "manifold_solid_brep_count": counts["MANIFOLD_SOLID_BREP"],
        "closed_shell_count": counts["CLOSED_SHELL"],
        "advanced_face_count": counts["ADVANCED_FACE"],
        "face_outer_bound_count": counts["FACE_OUTER_BOUND"],
        "face_bound_count": counts["FACE_BOUND"],
        "cylindrical_surface_count": counts["CYLINDRICAL_SURFACE"],
        "circle_count": counts["CIRCLE"],
        "styled_item_count": counts["STYLED_ITEM"],
        "colour_rgb_count": counts["COLOUR_RGB"],
        "z_min": None if math.isinf(z_min) else z_min,
        "z_max": None if math.isinf(z_max) else z_max,
    }


__all__ = [
    "StepExportOptions",
    "StepExportReport",
    "StepValidationReport",
    "export_board_step",
    "inspect_step_summary",
    "validate_step_text",
]
