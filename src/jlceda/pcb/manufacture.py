"""PCB manufacturing outputs: RS-274X Gerber, Excellon drill, CPL, BOM, and netlist report."""

from __future__ import annotations

import csv
import io
import json
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jlceda.core.errors import ExportError, ValidationError
from jlceda.core.geometry import (
    Point2D,
    arc_to_polyline,
    is_closed_polygon,
    polygon_area,
    polygon_is_simple,
    rotate_point,
)
from jlceda.core.validation import require_non_negative
from jlceda.lib.models import PadShape, PadType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId, _coerce_layer_id
from jlceda.pcb.pour_engine import CopperFace, PourClipResult, clip_pour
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
    pad_to_shape,
)
from jlceda.pcb.step_export import StepExportOptions, StepExportReport, export_board_step
from jlceda.pcb.vector_font import (
    ASCII_STROKE_GLYPHS as _STROKE_GLYPHS,
    FALLBACK_GLYPH as _FALLBACK_GLYPH,
    render_text_polylines,
)

if TYPE_CHECKING:
    from jlceda.pcb.dfm_deep import DeepDfmRules, FabCapabilityProfile, PrototypeReviewReport
    from jlceda.pcb.viewer import BoardViewerOptions, BoardViewerSummary

_GERBER_FILENAMES: dict[int, str] = {
    int(PCB_LayerId.TOP_LAYER): "Gerber_TopLayer.GTL",
    int(PCB_LayerId.BOTTOM_LAYER): "Gerber_BottomLayer.GBL",
    int(PCB_LayerId.INNER_1): "Gerber_InnerLayer1.G1",
    int(PCB_LayerId.INNER_2): "Gerber_InnerLayer2.G2",
    int(PCB_LayerId.INNER_3): "Gerber_InnerLayer3.G3",
    int(PCB_LayerId.INNER_4): "Gerber_InnerLayer4.G4",
    int(PCB_LayerId.TOP_SILK): "Gerber_TopSilkscreenLayer.GTO",
    int(PCB_LayerId.BOTTOM_SILK): "Gerber_BottomSilkscreenLayer.GBO",
    int(PCB_LayerId.TOP_SOLDER_MASK): "Gerber_TopSolderMaskLayer.GTS",
    int(PCB_LayerId.BOTTOM_SOLDER_MASK): "Gerber_BottomSolderMaskLayer.GBS",
    int(PCB_LayerId.TOP_PASTE): "Gerber_TopPasteMaskLayer.GTP",
    int(PCB_LayerId.BOTTOM_PASTE): "Gerber_BottomPasteMaskLayer.GBP",
    int(PCB_LayerId.BOARD_OUTLINE): "Gerber_BoardOutlineLayer.GKO",
}


def _gerber_coord(value_mm: float) -> int:
    return int(round(value_mm * 1_000_000.0))


def _gerber_xy(x_mm: float, y_mm: float) -> str:
    return f"X{_gerber_coord(x_mm)}Y{_gerber_coord(y_mm)}"


class _ApertureTable:
    """Tracks RS-274X D-code aperture definitions for a single Gerber layer."""

    def __init__(self) -> None:
        self._next_code = 10
        self._map: dict[tuple[Any, ...], int] = {}
        self.definitions: list[str] = []

    def circle(self, diameter: float) -> int:
        key = ("C", round(diameter, 4))
        if key not in self._map:
            code = self._next_code
            self._next_code += 1
            self._map[key] = code
            self.definitions.append(f"%ADD{code}C,{key[1]:.4f}*%")
        return self._map[key]

    def rect(self, width: float, height: float) -> int:
        key = ("R", round(width, 4), round(height, 4))
        if key not in self._map:
            code = self._next_code
            self._next_code += 1
            self._map[key] = code
            self.definitions.append(f"%ADD{code}R,{key[1]:.4f}X{key[2]:.4f}*%")
        return self._map[key]

    def oval(self, width: float, height: float) -> int:
        key = ("O", round(width, 4), round(height, 4))
        if key not in self._map:
            code = self._next_code
            self._next_code += 1
            self._map[key] = code
            self.definitions.append(f"%ADD{code}O,{key[1]:.4f}X{key[2]:.4f}*%")
        return self._map[key]


def _gerber_comment(text: str) -> str:
    return text.replace("*", "").replace("\r", " ").replace("\n", " ")


def _emit_vector_text(
    apertures: _ApertureTable,
    body_lines: list[str],
    text: str,
    cx: float,
    cy: float,
    height: float,
    stroke_width: float,
    rotation_deg: float,
    mirrored: bool,
    current_dcode: int | None,
) -> int | None:
    """Emit centered ASCII/CJK vector glyph polylines matching DRC009 bbox."""
    polylines = render_text_polylines(
        text,
        cx,
        cy,
        height,
        rotation_deg=rotation_deg,
        mirrored=mirrored,
    )
    if not polylines:
        return current_dcode
    dcode = apertures.circle(max(0.05, stroke_width))
    if current_dcode != dcode:
        body_lines.append(f"D{dcode}*")
        current_dcode = dcode
    for pts in polylines:
        if len(pts) < 2:
            continue
        body_lines.append(f"{_gerber_xy(pts[0].x, pts[0].y)}D02*")
        for pt in pts[1:]:
            body_lines.append(f"{_gerber_xy(pt.x, pt.y)}D01*")
    return current_dcode


def _emit_bloated_pad_clearance(
    apertures: _ApertureTable,
    body_lines: list[str],
    pad: PCB_PrimitivePad,
    center: Point2D,
    rotation_deg: float,
    clearance: float,
    current_dcode: int | None,
) -> int | None:
    """Emit a pad shape expanded by clearance on both sides (for %LPC*% antipads)."""
    expand = 2.0 * clearance
    base_w = max(pad.width, pad.drill_diameter) if pad.pad_type == PadType.NPTH else pad.width
    base_h = max(pad.height, pad.drill_diameter) if pad.pad_type == PadType.NPTH else pad.height
    bloated = pad.model_copy(
        update={
            "width": base_w + expand,
            "height": base_h + expand,
            "shape": PadShape.ROUND if pad.pad_type == PadType.NPTH else pad.shape,
        }
    )
    return _emit_pad_to_gerber(apertures, body_lines, bloated, center, rotation_deg, current_dcode)


def _emit_pour_clearances_and_thermals(
    board: PCB_Document,
    pour: PCB_PrimitivePour,
    lid: int,
    apertures: _ApertureTable,
    body_lines: list[str],
    current_dcode: int | None,
    *,
    clip_result: PourClipResult | None = None,
) -> int | None:
    """Subtract foreign copper/holes/keepouts via %LPC*% and restore collision-checked thermal spokes in %LPD*%."""
    pour_shape = ("polygon", pour.points)
    clr = pour.clearance_mm
    tol = clr + 1e-3

    clear_ops: list[tuple[str, Any]] = []
    thermal_pads: list[tuple[PCB_PrimitivePad, Point2D, float]] = []

    def _consider_pad(pad: PCB_PrimitivePad, w_pos: Point2D, w_rot: float) -> None:
        is_multi_tht = (
            pad.pad_type == PadType.THT and pad.layer == int(PCB_LayerId.MULTI_LAYER)
        )
        if pad.pad_type == PadType.NPTH:
            shape = pad_to_shape(pad, w_pos, w_rot)
            if distance_between_shapes(pour_shape, shape) <= tol:
                clear_ops.append(("pad", (pad, w_pos, w_rot)))
            return
        if not (is_multi_tht or pad.layer == lid):
            return
        shape = pad_to_shape(pad, w_pos, w_rot)
        if distance_between_shapes(pour_shape, shape) > tol:
            return
        if pad.net_name != pour.net_name:
            clear_ops.append(("pad", (pad, w_pos, w_rot)))
        elif pour.thermal_relief:
            clear_ops.append(("pad", (pad, w_pos, w_rot)))
            thermal_pads.append((pad, w_pos, w_rot))

    for other in board.list_primitives():
        if isinstance(other, PCB_PrimitiveComponent):
            for pad in other.pads:
                _consider_pad(pad, other.world_pad_position(pad.pad_number), other.world_pad_rotation(pad))
        elif isinstance(other, PCB_PrimitivePad):
            _consider_pad(other, Point2D(x=other.x, y=other.y), other.rotation)
        elif isinstance(other, PCB_PrimitiveVia):
            via_layers = board.layer_stack.copper_layers_between(other.start_layer, other.end_layer)
            if lid not in via_layers or other.net_name == pour.net_name:
                continue
            if distance_between_shapes(pour_shape, ("circle", Point2D(x=other.x, y=other.y), other.diameter * 0.5)) <= tol:
                clear_ops.append(("circle", (other.x, other.y, other.diameter + 2.0 * clr)))
        elif isinstance(other, PCB_PrimitiveHole):
            if distance_between_shapes(pour_shape, ("circle", Point2D(x=other.x, y=other.y), other.diameter * 0.5)) <= tol:
                clear_ops.append(("circle", (other.x, other.y, other.diameter + 2.0 * clr)))
        elif isinstance(other, PCB_PrimitiveLine):
            if other.layer != lid or other.net_name == pour.net_name:
                continue
            if distance_between_shapes(pour_shape, ("capsule", other.start, other.end, other.width * 0.5)) <= tol:
                clear_ops.append(("line", (other.start, other.end, other.width + 2.0 * clr)))
        elif isinstance(other, PCB_PrimitiveArc):
            if other.layer != lid or other.net_name == pour.net_name:
                continue
            pts = arc_to_polyline(other.center, other.radius, other.start_angle, other.end_angle, segments=24)
            if distance_between_shapes(pour_shape, ("polyline", pts, other.width * 0.5)) <= tol:
                clear_ops.append(("polyline", (pts, other.width + 2.0 * clr)))
        elif isinstance(other, PCB_PrimitiveRegion):
            if other.region_type not in ("KEEPOUT", "CUTOUT"):
                continue
            applies = other.layer in (
                lid,
                int(PCB_LayerId.KEEPOUT),
                int(PCB_LayerId.MULTI_LAYER),
            ) or (
                other.region_type == "CUTOUT"
                and other.layer == int(PCB_LayerId.BOARD_OUTLINE)
            )
            if not applies:
                continue
            if distance_between_shapes(pour_shape, ("polygon", other.points)) <= 1e-3:
                clear_ops.append(("region", other.points))

    if not clear_ops:
        return current_dcode

    body_lines.append("%LPC*%")
    current_dcode = None
    for op_kind, payload in clear_ops:
        if op_kind == "pad":
            pad, w_pos, w_rot = payload
            current_dcode = _emit_bloated_pad_clearance(
                apertures, body_lines, pad, w_pos, w_rot, clr, current_dcode
            )
        elif op_kind == "circle":
            cx, cy, diam = payload
            dcode = apertures.circle(diam)
            if current_dcode != dcode:
                body_lines.append(f"D{dcode}*")
                current_dcode = dcode
            body_lines.append(f"{_gerber_xy(cx, cy)}D03*")
        elif op_kind == "line":
            start, end, width = payload
            dcode = apertures.circle(width)
            if current_dcode != dcode:
                body_lines.append(f"D{dcode}*")
                current_dcode = dcode
            body_lines.append(f"{_gerber_xy(start.x, start.y)}D02*")
            body_lines.append(f"{_gerber_xy(end.x, end.y)}D01*")
        elif op_kind == "polyline":
            pts, width = payload
            dcode = apertures.circle(width)
            if current_dcode != dcode:
                body_lines.append(f"D{dcode}*")
                current_dcode = dcode
            body_lines.append(f"{_gerber_xy(pts[0].x, pts[0].y)}D02*")
            for pt in pts[1:]:
                body_lines.append(f"{_gerber_xy(pt.x, pt.y)}D01*")
        elif op_kind == "region":
            _emit_polygon_region(body_lines, payload)

    body_lines.append("%LPD*%")
    current_dcode = None

    if clip_result is not None:
        kept_spokes = [sp for sp in clip_result.thermal_spokes if sp.kept]
        if kept_spokes:
            body_lines.append("G04 THERMAL_RELIEFS*")
            for spoke in kept_spokes:
                dcode = apertures.circle(spoke.width_mm)
                if current_dcode != dcode:
                    body_lines.append(f"D{dcode}*")
                    current_dcode = dcode
                body_lines.append(f"{_gerber_xy(spoke.start.x, spoke.start.y)}D02*")
                body_lines.append(f"{_gerber_xy(spoke.end.x, spoke.end.y)}D01*")
    elif thermal_pads:
        body_lines.append("G04 THERMAL_RELIEFS*")
        origin = Point2D(x=0.0, y=0.0)
        for pad, w_pos, w_rot in thermal_pads:
            spoke_w = max(0.15, min(0.4, min(pad.width, pad.height) * 0.25))
            dcode = apertures.circle(spoke_w)
            if current_dcode != dcode:
                body_lines.append(f"D{dcode}*")
                current_dcode = dcode
            rx = pad.width * 0.5 + clr + 0.05
            ry = pad.height * 0.5 + clr + 0.05
            for dx, dy in ((rx, 0.0), (-rx, 0.0), (0.0, ry), (0.0, -ry)):
                tip = rotate_point(Point2D(x=dx, y=dy), origin, w_rot, mirrored=False)
                body_lines.append(f"{_gerber_xy(w_pos.x, w_pos.y)}D02*")
                body_lines.append(f"{_gerber_xy(w_pos.x + tip.x, w_pos.y + tip.y)}D01*")
    return current_dcode


def _emit_faces_outer_and_holes(
    faces: list[CopperFace],
    body_lines: list[str],
    current_dcode: int | None,
) -> int | None:
    """Emit CopperFace outer contours and %LPC*% holes in outermost-first order.

    Sorting by descending ``polygon_area(face.outer)`` guarantees any enclosing face
    and its ``%LPC*%`` holes are painted before any kept face nested inside those holes.
    """
    ordered_faces = sorted(
        faces,
        key=lambda face: polygon_area(face.outer),
        reverse=True,
    )
    for face in ordered_faces:
        _emit_polygon_region(body_lines, face.outer)
        if face.holes:
            body_lines.append("%LPC*%")
            current_dcode = None
            for hole in face.holes:
                _emit_polygon_region(body_lines, hole)
            body_lines.append("%LPD*%")
            current_dcode = None
    return current_dcode


def _emit_clipped_pour_faces_and_spokes(
    clip_res: PourClipResult,
    apertures: _ApertureTable,
    body_lines: list[str],
    current_dcode: int | None,
) -> int | None:
    """Emit exact boolean-clipped CopperFace outer contours, %LPC*% holes, and kept thermal spokes."""
    if clip_res.removed_islands:
        body_lines.append(f"G04 REMOVED_ISLANDS {len(clip_res.removed_islands)}*")

    current_dcode = _emit_faces_outer_and_holes(
        clip_res.kept_faces, body_lines, current_dcode
    )

    kept_spokes = [sp for sp in clip_res.thermal_spokes if sp.kept]
    if kept_spokes:
        body_lines.append("G04 THERMAL_RELIEFS*")
        for spoke in kept_spokes:
            dcode = apertures.circle(spoke.width_mm)
            if current_dcode != dcode:
                body_lines.append(f"D{dcode}*")
                current_dcode = dcode
            body_lines.append(f"{_gerber_xy(spoke.start.x, spoke.start.y)}D02*")
            body_lines.append(f"{_gerber_xy(spoke.end.x, spoke.end.y)}D01*")

    return current_dcode


def _emit_polygon_region(body_lines: list[str], vertices: list[Point2D]) -> None:
    if len(vertices) < 3:
        return
    body_lines.append("G36*")
    body_lines.append(f"{_gerber_xy(vertices[0].x, vertices[0].y)}D02*")
    for pt in vertices[1:]:
        body_lines.append(f"{_gerber_xy(pt.x, pt.y)}D01*")
    body_lines.append(f"{_gerber_xy(vertices[0].x, vertices[0].y)}D01*")
    body_lines.append("G37*")


def _oval_capsule_vertices(
    cx: float,
    cy: float,
    width: float,
    height: float,
    rotation_deg: float,
    arc_segments: int = 12,
) -> list[Point2D]:
    """Approximate a rotated oval/stadium pad as a smooth rounded polygon."""
    r = min(width, height) * 0.5
    half_span = abs(width - height) * 0.5
    origin = Point2D(x=0.0, y=0.0)
    local_pts: list[Point2D] = []
    if width >= height:
        # Right semicircle (+half_span, 0) from -90 deg to +90 deg
        for i in range(arc_segments + 1):
            ang = -math.pi * 0.5 + math.pi * i / arc_segments
            local_pts.append(Point2D(x=half_span + r * math.cos(ang), y=r * math.sin(ang)))
        # Left semicircle (-half_span, 0) from +90 deg to +270 deg
        for i in range(arc_segments + 1):
            ang = math.pi * 0.5 + math.pi * i / arc_segments
            local_pts.append(Point2D(x=-half_span + r * math.cos(ang), y=r * math.sin(ang)))
    else:
        # Top semicircle (0, +half_span) from 0 deg to +180 deg
        for i in range(arc_segments + 1):
            ang = math.pi * i / arc_segments
            local_pts.append(Point2D(x=r * math.cos(ang), y=half_span + r * math.sin(ang)))
        # Bottom semicircle (0, -half_span) from +180 deg to +360 deg
        for i in range(arc_segments + 1):
            ang = math.pi + math.pi * i / arc_segments
            local_pts.append(Point2D(x=r * math.cos(ang), y=-half_span + r * math.sin(ang)))

    result: list[Point2D] = []
    for pt in local_pts:
        rot = rotate_point(pt, origin, rotation_deg, mirrored=False)
        result.append(Point2D(x=cx + rot.x, y=cy + rot.y))
    return result


def _emit_pad_to_gerber(
    apertures: _ApertureTable,
    body_lines: list[str],
    pad: PCB_PrimitivePad,
    center: Point2D,
    rotation_deg: float,
    current_dcode: int | None,
) -> int | None:
    norm_rot = rotation_deg % 360.0
    if pad.shape == PadShape.ROUND and abs(pad.width - pad.height) <= 1e-6:
        dcode = apertures.circle(pad.width)
        if current_dcode != dcode:
            body_lines.append(f"D{dcode}*")
            current_dcode = dcode
        body_lines.append(f"{_gerber_xy(center.x, center.y)}D03*")
        return current_dcode

    if abs(norm_rot) <= 1e-6 or abs(norm_rot - 180.0) <= 1e-6:
        w, h = pad.width, pad.height
        if pad.shape == PadShape.OVAL:
            dcode = apertures.oval(w, h)
        else:
            dcode = apertures.rect(w, h)
        if current_dcode != dcode:
            body_lines.append(f"D{dcode}*")
            current_dcode = dcode
        body_lines.append(f"{_gerber_xy(center.x, center.y)}D03*")
        return current_dcode

    if abs(norm_rot - 90.0) <= 1e-6 or abs(norm_rot - 270.0) <= 1e-6:
        w, h = pad.height, pad.width
        if pad.shape == PadShape.OVAL:
            dcode = apertures.oval(w, h)
        else:
            dcode = apertures.rect(w, h)
        if current_dcode != dcode:
            body_lines.append(f"D{dcode}*")
            current_dcode = dcode
        body_lines.append(f"{_gerber_xy(center.x, center.y)}D03*")
        return current_dcode

    if pad.shape == PadShape.OVAL:
        verts = _oval_capsule_vertices(center.x, center.y, pad.width, pad.height, rotation_deg)
    else:
        verts = _rot_rect_vertices(center.x, center.y, pad.width, pad.height, rotation_deg)
    _emit_polygon_region(body_lines, verts)
    return current_dcode


def _validate_outline_for_export(board: PCB_Document) -> list[Point2D]:
    outline = board.get_board_outline()
    if (
        len(outline) < 4
        or not is_closed_polygon(outline, tol=1e-4)
        or not polygon_is_simple(outline[:-1])
        or polygon_area(outline[:-1]) <= 0.0
    ):
        raise ExportError(
            f"Cannot export manufacturing files for PCB {board.name!r}: board outline is missing or invalid",
            details={"board": board.name, "outline_points": len(outline)},
        )
    return outline


class PCB_ManufactureData:
    """Generates RS-274X Gerber, Excellon drill, CPL CSV, BOM CSV, and IPC netlist reports."""

    def _render_gerber_layer(
        self,
        board: PCB_Document,
        layer: int | PCB_LayerId,
        *,
        clipped_pours: bool,
        remove_islands: bool = True,
        clip_to_outline: bool = True,
        solder_mask_expansion_mm: float = 0.0,
    ) -> str:
        """Internal renderer for both standard and boolean-clipped Gerber layers."""
        if not isinstance(board, PCB_Document):
            raise ValidationError("board must be a PCB_Document instance")
        expansion = require_non_negative(
            solder_mask_expansion_mm, "solder_mask_expansion_mm"
        )
        lid = _coerce_layer_id(layer)
        layer_def = board.layer_stack.get_layer(lid)

        apertures = _ApertureTable()
        body_lines: list[str] = []
        current_dcode: int | None = None

        is_copper = board.layer_stack.is_copper_layer(lid)
        is_top_mask = lid == int(PCB_LayerId.TOP_SOLDER_MASK)
        is_bottom_mask = lid == int(PCB_LayerId.BOTTOM_SOLDER_MASK)
        is_top_paste = lid == int(PCB_LayerId.TOP_PASTE)
        is_bottom_paste = lid == int(PCB_LayerId.BOTTOM_PASTE)
        is_top_silk = lid == int(PCB_LayerId.TOP_SILK)
        is_bottom_silk = lid == int(PCB_LayerId.BOTTOM_SILK)
        is_outline = lid == int(PCB_LayerId.BOARD_OUTLINE)

        if is_outline:
            outline = _validate_outline_for_export(board)
            dcode = apertures.circle(0.10)
            body_lines.append(f"D{dcode}*")
            current_dcode = dcode
            body_lines.append(f"{_gerber_xy(outline[0].x, outline[0].y)}D02*")
            for pt in outline[1:]:
                body_lines.append(f"{_gerber_xy(pt.x, pt.y)}D01*")

        primitives = board.list_primitives()
        if is_copper:
            # Emit copper pours first (outermost first) so %LPC*% cutouts/antipads never erase
            # nested inner pours or pads, vias, and tracks
            pours = sorted(
                (p for p in primitives if isinstance(p, PCB_PrimitivePour)),
                key=lambda p: polygon_area(p.points),
                reverse=True,
            )
            others = [p for p in primitives if not isinstance(p, PCB_PrimitivePour)]
            ordered_primitives = pours + others
        else:
            ordered_primitives = primitives

        for prim in ordered_primitives:
            if isinstance(prim, PCB_PrimitiveComponent):
                for pad in prim.pads:
                    if pad.pad_type == PadType.NPTH:
                        continue
                    w_pos = prim.world_pad_position(pad.pad_number)
                    w_rot = prim.world_pad_rotation(pad)
                    is_multi_tht = (
                        pad.pad_type == PadType.THT
                        and pad.layer == int(PCB_LayerId.MULTI_LAYER)
                    )

                    emit_pad = False
                    if is_copper and (is_multi_tht or pad.layer == lid):
                        emit_pad = True
                    elif is_top_mask and (is_multi_tht or pad.layer == int(PCB_LayerId.TOP_LAYER)):
                        emit_pad = True
                    elif is_bottom_mask and (is_multi_tht or pad.layer == int(PCB_LayerId.BOTTOM_LAYER)):
                        emit_pad = True
                    elif is_top_paste and pad.pad_type == PadType.SMD and pad.layer == int(PCB_LayerId.TOP_LAYER):
                        emit_pad = True
                    elif is_bottom_paste and pad.pad_type == PadType.SMD and pad.layer == int(PCB_LayerId.BOTTOM_LAYER):
                        emit_pad = True

                    if emit_pad:
                        pad_to_emit = pad
                        if expansion > 0.0 and (is_top_mask or is_bottom_mask):
                            pad_to_emit = pad.model_copy(
                                update={
                                    "width": pad.width + 2.0 * expansion,
                                    "height": pad.height + 2.0 * expansion,
                                }
                            )
                        current_dcode = _emit_pad_to_gerber(
                            apertures, body_lines, pad_to_emit, w_pos, w_rot, current_dcode
                        )

                # Component designator on matching silkscreen layer
                if (is_top_silk and prim.layer == int(PCB_LayerId.TOP_LAYER)) or (
                    is_bottom_silk and prim.layer == int(PCB_LayerId.BOTTOM_LAYER)
                ):
                    body_lines.append(
                        f"G04 SILK_DESIGNATOR {_gerber_comment(prim.designator)}*"
                    )
                    current_dcode = _emit_vector_text(
                        apertures,
                        body_lines,
                        prim.designator,
                        prim.x,
                        prim.y,
                        height=0.8,
                        stroke_width=0.12,
                        rotation_deg=prim.rotation,
                        mirrored=is_bottom_silk,
                        current_dcode=current_dcode,
                    )

            elif isinstance(prim, PCB_PrimitivePad):
                if prim.pad_type == PadType.NPTH:
                    continue
                is_multi_tht = (
                    prim.pad_type == PadType.THT
                    and prim.layer == int(PCB_LayerId.MULTI_LAYER)
                )
                pos = Point2D(x=prim.x, y=prim.y)
                emit_pad = False
                if is_copper and (is_multi_tht or prim.layer == lid):
                    emit_pad = True
                elif is_top_mask and (is_multi_tht or prim.layer == int(PCB_LayerId.TOP_LAYER)):
                    emit_pad = True
                elif is_bottom_mask and (is_multi_tht or prim.layer == int(PCB_LayerId.BOTTOM_LAYER)):
                    emit_pad = True
                elif is_top_paste and prim.pad_type == PadType.SMD and prim.layer == int(PCB_LayerId.TOP_LAYER):
                    emit_pad = True
                elif is_bottom_paste and prim.pad_type == PadType.SMD and prim.layer == int(PCB_LayerId.BOTTOM_LAYER):
                    emit_pad = True
                if emit_pad:
                    pad_to_emit = prim
                    if expansion > 0.0 and (is_top_mask or is_bottom_mask):
                        pad_to_emit = prim.model_copy(
                            update={
                                "width": prim.width + 2.0 * expansion,
                                "height": prim.height + 2.0 * expansion,
                            }
                        )
                    current_dcode = _emit_pad_to_gerber(
                        apertures, body_lines, pad_to_emit, pos, prim.rotation, current_dcode
                    )

            elif isinstance(prim, PCB_PrimitiveLine):
                if prim.layer == lid:
                    dcode = apertures.circle(prim.width)
                    if current_dcode != dcode:
                        body_lines.append(f"D{dcode}*")
                        current_dcode = dcode
                    body_lines.append(f"{_gerber_xy(prim.start.x, prim.start.y)}D02*")
                    body_lines.append(f"{_gerber_xy(prim.end.x, prim.end.y)}D01*")

            elif isinstance(prim, PCB_PrimitiveArc):
                if prim.layer == lid:
                    dcode = apertures.circle(prim.width)
                    if current_dcode != dcode:
                        body_lines.append(f"D{dcode}*")
                        current_dcode = dcode
                    pts = arc_to_polyline(
                        prim.center, prim.radius, prim.start_angle, prim.end_angle, segments=24
                    )
                    body_lines.append(f"{_gerber_xy(pts[0].x, pts[0].y)}D02*")
                    for pt in pts[1:]:
                        body_lines.append(f"{_gerber_xy(pt.x, pt.y)}D01*")

            elif isinstance(prim, PCB_PrimitiveVia):
                if is_copper:
                    via_layers = board.layer_stack.copper_layers_between(
                        prim.start_layer, prim.end_layer
                    )
                    if lid in via_layers:
                        dcode = apertures.circle(prim.diameter)
                        if current_dcode != dcode:
                            body_lines.append(f"D{dcode}*")
                            current_dcode = dcode
                        body_lines.append(f"{_gerber_xy(prim.x, prim.y)}D03*")

            elif isinstance(prim, PCB_PrimitivePour):
                if prim.layer == lid:
                    body_lines.append(
                        f"G04 POUR {_gerber_comment(prim.net_name)}*"
                    )
                    if is_copper and clipped_pours:
                        clip_res = clip_pour(
                            board,
                            prim,
                            remove_islands=remove_islands,
                            clip_to_outline=clip_to_outline,
                        )
                        current_dcode = _emit_clipped_pour_faces_and_spokes(
                            clip_res, apertures, body_lines, current_dcode
                        )
                    elif is_copper:
                        clip_res = clip_pour(
                            board,
                            prim,
                            remove_islands=True,
                            clip_to_outline=True,
                        )
                        if clip_res.kept_faces:
                            current_dcode = _emit_faces_outer_and_holes(
                                clip_res.kept_faces, body_lines, current_dcode
                            )
                            current_dcode = _emit_pour_clearances_and_thermals(
                                board,
                                prim,
                                lid,
                                apertures,
                                body_lines,
                                current_dcode,
                                clip_result=clip_res,
                            )
                        elif clip_res.removed_islands:
                            # Unanchored standalone pour: preserve outline-clipped region + %LPC*% antipads
                            for face in sorted(
                                clip_res.removed_islands,
                                key=lambda f: polygon_area(f.outer),
                                reverse=True,
                            ):
                                _emit_polygon_region(body_lines, face.outer)
                            current_dcode = _emit_pour_clearances_and_thermals(
                                board,
                                prim,
                                lid,
                                apertures,
                                body_lines,
                                current_dcode,
                                clip_result=clip_res,
                            )
                    else:
                        _emit_polygon_region(body_lines, prim.points)
                    body_lines.append("G04 END_POUR*")

            elif isinstance(prim, PCB_PrimitiveRegion):
                if prim.layer == lid and prim.region_type == "SOLID":
                    _emit_polygon_region(body_lines, prim.points)
                elif (
                    is_outline
                    and prim.layer == int(PCB_LayerId.BOARD_OUTLINE)
                    and prim.region_type == "CUTOUT"
                    and len(prim.points) >= 3
                ):
                    body_lines.append("G04 BOARD_CUTOUT*")
                    dcode = apertures.circle(0.10)
                    if current_dcode != dcode:
                        body_lines.append(f"D{dcode}*")
                        current_dcode = dcode
                    body_lines.append(f"{_gerber_xy(prim.points[0].x, prim.points[0].y)}D02*")
                    for pt in prim.points[1:]:
                        body_lines.append(f"{_gerber_xy(pt.x, pt.y)}D01*")
                    body_lines.append(f"{_gerber_xy(prim.points[0].x, prim.points[0].y)}D01*")

            elif isinstance(prim, PCB_PrimitiveText):
                if prim.layer == lid:
                    body_lines.append(
                        f"G04 TEXT {_gerber_comment(prim.text)}*"
                    )
                    current_dcode = _emit_vector_text(
                        apertures,
                        body_lines,
                        prim.text,
                        prim.x,
                        prim.y,
                        height=prim.height,
                        stroke_width=prim.stroke_width,
                        rotation_deg=prim.rotation,
                        mirrored=prim.mirrored,
                        current_dcode=current_dcode,
                    )

        header = [
            f"G04 EasyEDA Pro / jlceda RS-274X Gerber ({board.name.replace('*', '').replace(chr(13), ' ').replace(chr(10), ' ')} - {layer_def.name.replace('*', '').replace(chr(13), ' ').replace(chr(10), ' ')})*",
            "%FSLAX46Y46*%",
            "%MOMM*%",
            "%LPD*%",
        ]
        lines = header + apertures.definitions + body_lines + ["M02*"]
        return "\n".join(lines) + "\n"

    def export_gerber_layer(
        self,
        board: PCB_Document,
        layer: int | PCB_LayerId,
        solder_mask_expansion_mm: float = 0.0,
    ) -> str:
        """Render a single PCB layer into an RS-274X Gerber string."""
        return self._render_gerber_layer(
            board,
            layer,
            clipped_pours=False,
            solder_mask_expansion_mm=solder_mask_expansion_mm,
        )

    def export_gerber_layer_clipped(
        self,
        board: PCB_Document,
        layer: int | PCB_LayerId,
        *,
        remove_islands: bool = True,
        clip_to_outline: bool = True,
    ) -> str:
        """Render a PCB layer using exact boolean-clipped pour faces, %LPC*% holes, and safe spokes."""
        return self._render_gerber_layer(
            board,
            layer,
            clipped_pours=True,
            remove_islands=remove_islands,
            clip_to_outline=clip_to_outline,
        )

    def export_gerber_bundle(
        self,
        board: PCB_Document,
        output_dir: Path | str | None = None,
        solder_mask_expansion_mm: float = 0.0,
    ) -> dict[str, str]:
        """Export all active Gerber layers into a filename->RS-274X mapping (and optional dir)."""
        if not isinstance(board, PCB_Document):
            raise ValidationError("board must be a PCB_Document instance")
        expansion = require_non_negative(
            solder_mask_expansion_mm, "solder_mask_expansion_mm"
        )

        bundle: dict[str, str] = {}
        for layer_def in board.layer_stack.list_layers(copper_only=False):
            fname = _GERBER_FILENAMES.get(layer_def.layer_id)
            if fname is None:
                continue
            bundle[fname] = self.export_gerber_layer(
                board,
                layer_def.layer_id,
                solder_mask_expansion_mm=expansion,
            )

        if output_dir is not None:
            target_dir = Path(output_dir)
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
                for fname, content in bundle.items():
                    (target_dir / fname).write_text(content, encoding="utf-8")
            except OSError as exc:
                raise ExportError(
                    f"Failed to write Gerber bundle to {output_dir}: {exc}"
                ) from exc

        return bundle

    def _canonical_via_span(self, board: PCB_Document, start_layer: int, end_layer: int) -> tuple[int, int]:
        order = board.layer_stack.active_copper_layer_ids()
        if start_layer in order and end_layer in order:
            if order.index(start_layer) <= order.index(end_layer):
                return (start_layer, end_layer)
            return (end_layer, start_layer)
        return (min(start_layer, end_layer), max(start_layer, end_layer))

    def _format_excellon_drill(
        self,
        board: PCB_Document,
        plated_hits: list[tuple[float, float, float]],
        non_plated_hits: list[tuple[float, float, float]],
        output_path: Path | str | None = None,
        title_suffix: str = "",
    ) -> str:
        # Group by (diameter, is_plated) so tools remain distinct between PTH and NPTH
        tool_keys: list[tuple[float, bool]] = []
        hits_by_key: dict[tuple[float, bool], list[tuple[float, float]]] = {}
        for diam, hx, hy in plated_hits:
            k = (diam, True)
            if k not in hits_by_key:
                tool_keys.append(k)
                hits_by_key[k] = []
            hits_by_key[k].append((hx, hy))
        for diam, hx, hy in non_plated_hits:
            k = (diam, False)
            if k not in hits_by_key:
                tool_keys.append(k)
                hits_by_key[k] = []
            hits_by_key[k].append((hx, hy))

        tool_keys.sort(key=lambda item: (not item[1], item[0]))

        lines: list[str] = [
            "M48",
            f"; EasyEDA Pro / jlceda Excellon Drill ({board.name}{title_suffix})",
            "METRIC,TZ",
            "FMAT,2",
        ]
        tool_codes: dict[tuple[float, bool], str] = {}
        for idx, k in enumerate(tool_keys, start=1):
            tcode = f"T{idx:02d}"
            tool_codes[k] = tcode
            lines.append(f"{tcode}C{k[0]:.4f}")
        lines.append("%")
        lines.append("G90")
        lines.append("G05")

        for k in tool_keys:
            kind_comment = "PLATED" if k[1] else "NON_PLATED"
            lines.append(f"; {kind_comment} D={k[0]:.4f}mm")
            lines.append(tool_codes[k])
            for hx, hy in hits_by_key[k]:
                lines.append(f"X{hx:.4f}Y{hy:.4f}")

        lines.append("M30")
        drill_text = "\n".join(lines) + "\n"

        if output_path is not None:
            try:
                target = Path(output_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(drill_text, encoding="utf-8")
            except OSError as exc:
                raise ExportError(
                    f"Failed to write Excellon drill file to {output_path}: {exc}"
                ) from exc

        return drill_text

    def _collect_drill_hits(
        self,
        board: PCB_Document,
    ) -> tuple[
        list[tuple[float, float, float]],
        list[tuple[float, float, float]],
        dict[tuple[int, int], list[tuple[float, float, float]]],
    ]:
        active = board.layer_stack.active_copper_layer_ids()
        through_span = self._canonical_via_span(board, active[0], active[-1])
        through_plated: list[tuple[float, float, float]] = []
        non_plated: list[tuple[float, float, float]] = []
        blind_buried: dict[tuple[int, int], list[tuple[float, float, float]]] = {}

        for prim in board.list_primitives():
            if isinstance(prim, PCB_PrimitiveVia):
                entry = (round(prim.drill_diameter, 4), prim.x, prim.y)
                span = self._canonical_via_span(board, prim.start_layer, prim.end_layer)
                if span == through_span:
                    through_plated.append(entry)
                else:
                    blind_buried.setdefault(span, []).append(entry)
            elif isinstance(prim, PCB_PrimitiveComponent):
                for pad in prim.pads:
                    if pad.drill_diameter <= 0.0:
                        continue
                    w_pos = prim.world_pad_position(pad.pad_number)
                    entry = (round(pad.drill_diameter, 4), w_pos.x, w_pos.y)
                    if pad.pad_type == PadType.NPTH:
                        non_plated.append(entry)
                    else:
                        through_plated.append(entry)
            elif isinstance(prim, PCB_PrimitivePad):
                if prim.drill_diameter <= 0.0:
                    continue
                entry = (round(prim.drill_diameter, 4), prim.x, prim.y)
                if prim.pad_type == PadType.NPTH:
                    non_plated.append(entry)
                else:
                    through_plated.append(entry)
            elif isinstance(prim, PCB_PrimitiveHole):
                entry = (round(prim.diameter, 4), prim.x, prim.y)
                if prim.plated:
                    through_plated.append(entry)
                else:
                    non_plated.append(entry)

        return through_plated, non_plated, blind_buried

    def export_excellon_drill(
        self,
        board: PCB_Document,
        output_path: Path | str | None = None,
    ) -> str:
        """Export Excellon M48 METRIC drill file covering vias, THT pads, NPTH pads, and holes."""
        if not isinstance(board, PCB_Document):
            raise ValidationError("board must be a PCB_Document instance")

        through_plated, non_plated, blind_buried = self._collect_drill_hits(board)
        all_plated = list(through_plated)
        for hits in blind_buried.values():
            all_plated.extend(hits)
        return self._format_excellon_drill(
            board, all_plated, non_plated, output_path=output_path
        )

    def export_cpl_csv(
        self,
        board: PCB_Document,
        output_path: Path | str | None = None,
    ) -> str:
        """Export Component Placement List (Pick & Place) CSV with UTF-8 encoding."""
        if not isinstance(board, PCB_Document):
            raise ValidationError("board must be a PCB_Document instance")

        components = [
            prim
            for prim in board.list_primitives("component")
            if isinstance(prim, PCB_PrimitiveComponent)
        ]
        components.sort(key=lambda c: c.designator)

        buf = io.StringIO()
        fieldnames = ["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"]
        writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for comp in components:
            layer_name = "Top" if comp.layer == int(PCB_LayerId.TOP_LAYER) else "Bottom"
            writer.writerow(
                {
                    "Designator": comp.designator,
                    "Val": comp.value,
                    "Package": comp.name or comp.footprint_uuid,
                    "Mid X": f"{comp.x:.4f}",
                    "Mid Y": f"{comp.y:.4f}",
                    "Rotation": f"{comp.rotation:.2f}",
                    "Layer": layer_name,
                }
            )
        csv_text = buf.getvalue()

        if output_path is not None:
            try:
                target = Path(output_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(csv_text, encoding="utf-8")
            except OSError as exc:
                raise ExportError(f"Failed to write CPL CSV to {output_path}: {exc}") from exc

        return csv_text

    def export_bom_csv(
        self,
        board: PCB_Document,
        output_path: Path | str | None = None,
    ) -> str:
        """Export grouped PCB Bill of Materials CSV with UTF-8 encoding."""
        if not isinstance(board, PCB_Document):
            raise ValidationError("board must be a PCB_Document instance")

        grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
        for prim in board.list_primitives("component"):
            assert isinstance(prim, PCB_PrimitiveComponent)
            if bool(prim.attributes.get("bom_exclude", False)):
                continue
            lcsc = prim.lcsc_part or str(prim.attributes.get("lcsc_part") or "")
            key = (prim.value, prim.footprint_uuid, lcsc)
            if key not in grouped:
                grouped[key] = {
                    "designators": [],
                    "name": prim.name,
                    "value": prim.value,
                    "footprint_uuid": prim.footprint_uuid,
                    "lcsc_part": lcsc,
                }
            grouped[key]["designators"].append(prim.designator)

        rows = list(grouped.values())
        for row in rows:
            row["designators"].sort()
            row["designator"] = ", ".join(row["designators"])
            row["quantity"] = len(row["designators"])
        rows.sort(key=lambda r: (r["designators"][0], r["value"], r["lcsc_part"]))

        buf = io.StringIO()
        fieldnames = ["Designator", "Quantity", "Name", "Value", "FootprintUUID", "LCSC Part"]
        writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "Designator": row["designator"],
                    "Quantity": row["quantity"],
                    "Name": row["name"],
                    "Value": row["value"],
                    "FootprintUUID": row["footprint_uuid"],
                    "LCSC Part": row["lcsc_part"],
                }
            )
        csv_text = buf.getvalue()

        if output_path is not None:
            try:
                target = Path(output_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(csv_text, encoding="utf-8")
            except OSError as exc:
                raise ExportError(f"Failed to write PCB BOM CSV to {output_path}: {exc}") from exc

        return csv_text

    def export_ipc_netlist_report(self, board: PCB_Document) -> dict[str, Any]:
        """Build structured IPC-style PCB net connectivity and ratsnest summary report."""
        if not isinstance(board, PCB_Document):
            raise ValidationError("board must be a PCB_Document instance")

        airwires = board.compute_ratsnest()
        airwires_by_net: dict[str, list[dict[str, Any]]] = {}
        for aw in airwires:
            airwires_by_net.setdefault(aw["net_name"], []).append(aw)

        all_net_names: set[str] = {n.name for n in board.list_nets()}
        for prim in board.list_primitives():
            if isinstance(prim, PCB_PrimitiveComponent):
                for pad in prim.pads:
                    if pad.net_name and pad.pad_type != PadType.NPTH:
                        all_net_names.add(pad.net_name)
            else:
                p_net = getattr(prim, "net_name", None)
                if p_net:
                    all_net_names.add(p_net)

        net_reports: list[dict[str, Any]] = []
        routed_count = 0
        unrouted_count = 0

        for n_name in sorted(all_net_names):
            tracks = board.list_primitives(kind="line", net_name=n_name)
            arcs = board.list_primitives(kind="arc", net_name=n_name)
            vias = board.list_primitives(kind="via", net_name=n_name)
            pours = board.list_primitives(kind="pour", net_name=n_name)
            pads = board.list_primitives(kind="pad", net_name=n_name)
            net_airwires = airwires_by_net.get(n_name, [])
            is_routed = len(net_airwires) == 0
            if is_routed:
                routed_count += 1
            else:
                unrouted_count += 1

            net_reports.append(
                {
                    "net_name": n_name,
                    "routed": is_routed,
                    "pad_count": len(pads),
                    "track_count": len(tracks) + len(arcs),
                    "via_count": len(vias),
                    "pour_count": len(pours),
                    "airwire_count": len(net_airwires),
                }
            )

        return {
            "board_name": board.name,
            "board_uuid": board.doc_uuid,
            "copper_layers": board.copper_layers,
            "net_count": len(net_reports),
            "routed_nets": routed_count,
            "unrouted_nets": unrouted_count,
            "airwire_count": len(airwires),
            "nets": net_reports,
            "ratsnest": airwires,
        }

    def export_all(
        self,
        board: PCB_Document,
        output_dir: Path | str,
        solder_mask_expansion_mm: float = 0.0,
    ) -> dict[str, Path]:
        """Export complete PCB manufacturing package (Gerbers, drill, BOM, CPL, netlist report)."""
        if not isinstance(board, PCB_Document):
            raise ValidationError("board must be a PCB_Document instance")
        expansion = require_non_negative(
            solder_mask_expansion_mm, "solder_mask_expansion_mm"
        )
        _validate_outline_for_export(board)

        target_dir = Path(output_dir)
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ExportError(f"Failed to create output directory {output_dir}: {exc}") from exc

        written: dict[str, Path] = {}
        gerbers = self.export_gerber_bundle(
            board,
            output_dir=target_dir,
            solder_mask_expansion_mm=expansion,
        )
        for fname in gerbers:
            written[fname] = target_dir / fname

        through_plated, non_plated, blind_buried = self._collect_drill_hits(board)
        drill_path = target_dir / "Drill_Through.drl"
        self._format_excellon_drill(
            board, through_plated, non_plated, output_path=drill_path
        )
        written["Drill_Through.drl"] = drill_path

        for (start_l, end_l), blind_hits in sorted(blind_buried.items()):
            blind_name = f"Drill_Blind_{start_l}_{end_l}.drl"
            blind_path = target_dir / blind_name
            self._format_excellon_drill(
                board,
                blind_hits,
                [],
                output_path=blind_path,
                title_suffix=f" BLIND_BURIED {start_l}-{end_l}",
            )
            written[blind_name] = blind_path

        bom_path = target_dir / "BOM.csv"
        self.export_bom_csv(board, output_path=bom_path)
        written["BOM.csv"] = bom_path

        cpl_path = target_dir / "CPL.csv"
        self.export_cpl_csv(board, output_path=cpl_path)
        written["CPL.csv"] = cpl_path

        net_report = self.export_ipc_netlist_report(board)
        net_report_path = target_dir / "netlist_report.json"
        try:
            net_report_path.write_text(
                json.dumps(net_report, ensure_ascii=False, indent=2, allow_nan=False),
                encoding="utf-8",
            )
        except OSError as exc:
            raise ExportError(
                f"Failed to write netlist report to {net_report_path}: {exc}"
            ) from exc
        written["netlist_report.json"] = net_report_path

        return written

    def export_step(
        self,
        board: PCB_Document,
        options: StepExportOptions | None = None,
    ) -> tuple[str, StepExportReport]:
        """Export a PCB document and placed components to ISO-10303-21 STEP AP214 geometry."""
        return export_board_step(board, options=options)

    def export_html_viewer(
        self,
        board: PCB_Document,
        options: BoardViewerOptions | None = None,
        lib_registry: LIB_LibrariesList | None = None,
    ) -> tuple[str, BoardViewerSummary]:
        """Export a PCB document to a self-contained interactive HTML5 2D viewer."""
        from jlceda.pcb.viewer import export_board_viewer

        return export_board_viewer(board, options=options, lib_registry=lib_registry)

    def review_prototype(
        self,
        board: PCB_Document,
        output_dir: Path | str | None = None,
        profile: FabCapabilityProfile | None = None,
        rules: DeepDfmRules | None = None,
        lib_registry: LIB_LibrariesList | None = None,
        solder_mask_expansion_mm: float = 0.0,
    ) -> PrototypeReviewReport:
        """Run unified board-level DFM and deep Gerber/Excellon prototype manufacturing review."""
        from jlceda.pcb.dfm_deep import PCB_DfmReviewer

        reviewer = PCB_DfmReviewer(profile=profile, rules=rules)
        return reviewer.review_prototype(
            board,
            output_dir=output_dir,
            lib_registry=lib_registry,
            solder_mask_expansion_mm=solder_mask_expansion_mm,
        )
