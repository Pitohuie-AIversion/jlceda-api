"""ISO-10303-21 STEP AP214 (`AUTOMOTIVE_DESIGN`) 3D PCB B-Rep exporter and validator."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.errors import ExportError, ValidationError
from jlceda.core.geometry import (
    Point2D,
    distance_point_to_point,
    is_closed_polygon,
    polygon_area,
    polygon_is_simple,
    rotate_point,
)
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import require_positive
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.primitives import PCB_PrimitiveComponent, _rot_rect_vertices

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
    ("1206", 0.95),
    ("0805", 0.80),
    ("0603", 0.55),
    ("0402", 0.40),
)

_ENTITY_DEF_RE = re.compile(r"^#(\d+)\s*=\s*(.+)$", re.DOTALL)
_ENTITY_REF_RE = re.compile(r"#(\d+)")
_FILE_SCHEMA_RE = re.compile(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']*)'\s*\)\s*\)\s*;")


class StepExportOptions(JlcBaseModel):
    """Options controlling ISO-10303-21 STEP AP214 3D PCB export."""

    board_thickness_mm: float = 1.6
    default_component_height_mm: float = 1.2
    include_components: bool = True
    output_path: str | Path | None = None

    @field_validator("board_thickness_mm", "default_component_height_mm", mode="before")
    @classmethod
    def _validate_positive_dims(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")


class StepExportReport(JlcBaseModel):
    """Summary metrics produced by `export_board_step`."""

    board_name: str
    entity_count: int
    solid_count: int
    component_solids: int
    board_thickness_mm: float
    output_path: str | None = None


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


def _component_world_footprint_polygon(comp: PCB_PrimitiveComponent) -> list[Point2D]:
    """Compute a 4-vertex rotated world-space footprint rectangle from pad extents + margin."""
    origin = Point2D(x=0.0, y=0.0)
    mirrored = comp.layer == int(PCB_LayerId.BOTTOM_LAYER)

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

    world_pts: list[Point2D] = []
    for pt in local_corners:
        rot = rotate_point(pt, origin, comp.rotation, mirrored=mirrored)
        world_pts.append(Point2D(x=comp.x + rot.x, y=comp.y + rot.y))
    return _clean_ccw_ring(world_pts)


class _StepBuilder:
    """Sequential ISO-10303-21 entity allocator and B-Rep prism builder."""

    def __init__(self) -> None:
        self._next_id = 1
        self.entities: list[tuple[int, str]] = []
        self.solid_ids: list[int] = []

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

    def _planar_face(
        self,
        oriented_edges: list[tuple[int, bool]],
        plane_origin: tuple[float, float, float],
        plane_normal: tuple[float, float, float],
        plane_x_axis: tuple[float, float, float],
    ) -> int:
        oe_ids: list[int] = []
        for edge_id, same_sense in oriented_edges:
            flag = ".T." if same_sense else ".F."
            oe_ids.append(self.add(f"ORIENTED_EDGE('',*,*,#{edge_id},{flag})"))
        oe_list = ",".join(f"#{oid}" for oid in oe_ids)
        loop_id = self.add(f"EDGE_LOOP('',({oe_list}))")
        bound_id = self.add(f"FACE_OUTER_BOUND('',#{loop_id},.T.)")
        axis_id = self.axis2_placement(plane_origin, plane_normal, plane_x_axis)
        plane_id = self.add(f"PLANE('',#{axis_id})")
        return self.add(f"ADVANCED_FACE('',(#{bound_id}),#{plane_id},.T.)")

    def add_extruded_prism(
        self,
        name: str,
        polygon_2d: list[Point2D],
        z_bottom: float,
        z_top: float,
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

        # Bottom face: outward normal (0, 0, -1), traversed CW in XY (reverse order, .F.)
        bot_loop = [(e_bot[idx], False) for idx in range(n - 1, -1, -1)]
        faces.append(
            self._planar_face(
                bot_loop,
                bot_coords[0],
                (0.0, 0.0, -1.0),
                (1.0, 0.0, 0.0),
            )
        )

        # Top face: outward normal (0, 0, +1), traversed CCW in XY (forward order, .T.)
        top_loop = [(e_top[idx], True) for idx in range(n)]
        faces.append(
            self._planar_face(
                top_loop,
                top_coords[0],
                (0.0, 0.0, 1.0),
                (1.0, 0.0, 0.0),
            )
        )

        # Side faces: outward normal = (dy, -dx, 0) for CCW polygon edge i -> nxt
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
                self._planar_face(
                    side_loop,
                    bot_coords[idx],
                    (dy, -dx, 0.0),
                    (dx, dy, 0.0),
                )
            )

        face_refs = ",".join(f"#{fid}" for fid in faces)
        shell_id = self.add(f"CLOSED_SHELL('',({face_refs}))")
        solid_id = self.add(
            f"MANIFOLD_SOLID_BREP('{_escape_step_str(name)}',#{shell_id})"
        )
        self.solid_ids.append(solid_id)
        return solid_id

    @property
    def entity_count(self) -> int:
        return len(self.entities)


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
    builder.add_extruded_prism(
        f"{board.name}_Substrate",
        board_ring,
        0.0,
        opts.board_thickness_mm,
    )

    # 2. Placed component solids
    component_solids = 0
    if opts.include_components:
        components = [
            prim
            for prim in board.list_primitives("component")
            if isinstance(prim, PCB_PrimitiveComponent)
        ]
        components.sort(key=lambda c: c.designator)
        for comp in components:
            comp_ring = _component_world_footprint_polygon(comp)
            comp_h = _infer_component_height(comp, opts.default_component_height_mm)
            if comp.layer == int(PCB_LayerId.BOTTOM_LAYER):
                z_lo, z_hi = -comp_h, 0.0
            else:
                z_lo, z_hi = opts.board_thickness_mm, opts.board_thickness_mm + comp_h
            solid_label = f"{comp.designator}_{comp.name}" if comp.name else comp.designator
            builder.add_extruded_prism(solid_label, comp_ring, z_lo, z_hi)
            component_solids += 1

    rep_items = ",".join(f"#{rid}" for rid in [origin_axis, *builder.solid_ids])
    absr = builder.add(
        f"ADVANCED_BREP_SHAPE_REPRESENTATION('{esc_board}',({rep_items}),#{geom_ctx})"
    )
    builder.add(f"SHAPE_DEFINITION_REPRESENTATION(#{pds},#{absr})")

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
            if re.match(r"^MANIFOLD_SOLID_BREP\s*\(", rhs_no_str):
                solid_count += 1
            for m_ref in _ENTITY_REF_RE.finditer(rhs_no_str):
                referenced_ids.append((eid, int(m_ref.group(1))))

    dangling = sorted({ref_id for _, ref_id in referenced_ids if ref_id not in defined_ids})
    for ref_id in dangling:
        errors.append(f"Dangling entity reference #{ref_id}")

    if solid_count < 1:
        errors.append("STEP model contains zero MANIFOLD_SOLID_BREP solids")

    return StepValidationReport(
        valid=len(errors) == 0,
        schema_name=schema_name,
        entity_count=len(defined_ids),
        solid_count=solid_count,
        errors=errors,
    )
