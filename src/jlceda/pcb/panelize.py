"""PCB panelization engine supporting V-Cut and Mousebites (tab-routing) layouts."""

from __future__ import annotations

import copy
from enum import Enum
from typing import Any

from pydantic import Field, ValidationInfo, field_validator, model_validator

from jlceda.core.errors import ValidationError
from jlceda.core.geometry import (
    Point2D,
    is_closed_polygon,
    polygon_area,
    polygon_is_simple,
)
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import require_non_negative, require_positive, require_uuid
from jlceda.lib.models import PadShape, PadType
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

_DEFAULT_MOUSEBITE_SPACING_MM = 2.0
_MIN_SLOT_DIM_MM = 0.25


def _require_int_at_least(value: Any, name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"{name} must be an integer, got {type(value).__name__}",
            details={"field": name},
        )
    if value < minimum:
        raise ValidationError(
            f"{name} must be >= {minimum}, got {value}",
            details={"field": name, "value": value, "minimum": minimum},
        )
    return int(value)


class PanelSeparationMode(str, Enum):
    """Panel depanelization separation method."""

    VCUT = "vcut"
    MOUSEBITES = "mousebites"


class PanelConfig(JlcBaseModel):
    """Configuration for multi-board PCB panelization."""

    rows: int = 2
    cols: int = 2
    spacing_x_mm: float = 0.0
    spacing_y_mm: float = 0.0
    rail_width_mm: float = 5.0
    separation_mode: PanelSeparationMode = PanelSeparationMode.VCUT
    tooling_hole_diameter_mm: float = 2.0
    fiducial_diameter_mm: float = 1.0
    mousebite_hole_diameter_mm: float = 0.5
    mousebite_pitch_mm: float = 0.8
    mousebite_holes_per_tab: int = 5
    tab_width_mm: float = 4.0

    @field_validator("rows", "cols", "mousebite_holes_per_tab", mode="before")
    @classmethod
    def _validate_positive_ints(cls, value: Any, info: ValidationInfo) -> int:
        return _require_int_at_least(value, info.field_name or "value", 1)

    @field_validator("spacing_x_mm", "spacing_y_mm", "rail_width_mm", mode="before")
    @classmethod
    def _validate_non_negative_dims(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")

    @field_validator(
        "tooling_hole_diameter_mm",
        "fiducial_diameter_mm",
        "mousebite_hole_diameter_mm",
        "mousebite_pitch_mm",
        "tab_width_mm",
        mode="before",
    )
    @classmethod
    def _validate_positive_dims(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @model_validator(mode="after")
    def _validate_panel_semantics(self) -> PanelConfig:
        if self.mousebite_pitch_mm <= self.mousebite_hole_diameter_mm:
            raise ValidationError(
                f"mousebite_pitch_mm ({self.mousebite_pitch_mm}) must exceed "
                f"mousebite_hole_diameter_mm ({self.mousebite_hole_diameter_mm})",
                details={
                    "mousebite_pitch_mm": self.mousebite_pitch_mm,
                    "mousebite_hole_diameter_mm": self.mousebite_hole_diameter_mm,
                },
            )
        if self.separation_mode == PanelSeparationMode.MOUSEBITES:
            if self.spacing_x_mm == 0.0:
                object.__setattr__(self, "spacing_x_mm", _DEFAULT_MOUSEBITE_SPACING_MM)
            if self.spacing_y_mm == 0.0:
                object.__setattr__(self, "spacing_y_mm", _DEFAULT_MOUSEBITE_SPACING_MM)
        return self


class PanelReport(JlcBaseModel):
    """Summary report emitted by `panelize_board`."""

    rows: int
    cols: int
    board_count: int
    separation_mode: PanelSeparationMode
    panel_width_mm: float
    panel_height_mm: float
    vcut_lines: int
    mousebite_holes: int
    tooling_holes: int
    fiducials: int
    warnings: list[str] = Field(default_factory=list)


def _validate_source_outline(board: PCB_Document) -> list[Point2D]:
    outline = board.get_board_outline()
    if (
        len(outline) < 4
        or not is_closed_polygon(outline, tol=1e-4)
        or not polygon_is_simple(outline[:-1])
        or polygon_area(outline[:-1]) <= 0.0
    ):
        raise ValidationError(
            f"Cannot panelize PCB {board.name!r}: board outline is missing or invalid",
            details={"board": board.name, "outline_points": len(outline)},
        )
    return outline


def _scope_net_name(net_name: str | None, tag: str) -> str | None:
    if net_name is None:
        return None
    return f"{net_name}_{tag}"


def _clone_board_instance(
    source: PCB_Document,
    target: PCB_Document,
    dx: float,
    dy: float,
    tag: str,
) -> None:
    """Clone all nets and primitives from `source` into `target` shifted by (dx, dy)."""
    for net in source.list_nets():
        scoped_name = f"{net.name}_{tag}"
        scoped_nodes = [(f"{des}_{tag}", pad_num) for des, pad_num in net.nodes]
        target._nets[scoped_name] = PCB_Net(
            name=scoped_name,
            net_class=net.net_class,
            min_trace_width_mm=net.min_trace_width_mm,
            clearance_mm=net.clearance_mm,
            via_diameter_mm=net.via_diameter_mm,
            via_drill_mm=net.via_drill_mm,
            nodes=scoped_nodes,
        )

    for prim in source.list_primitives():
        if isinstance(prim, PCB_PrimitiveComponent):
            comp_uuid = require_uuid(None)
            cloned_pads: list[PCB_PrimitivePad] = []
            for pad in prim.pads:
                scoped_net = _scope_net_name(pad.net_name, tag)
                target._ensure_net(scoped_net)
                cloned_pads.append(
                    PCB_PrimitivePad(
                        uuid=require_uuid(None),
                        pad_number=pad.pad_number,
                        shape=pad.shape,
                        pad_type=pad.pad_type,
                        layer=pad.layer,
                        x=pad.x,
                        y=pad.y,
                        width=pad.width,
                        height=pad.height,
                        drill_diameter=pad.drill_diameter,
                        rotation=pad.rotation,
                        net_name=scoped_net,
                        component_uuid=comp_uuid,
                    )
                )
            cloned_comp = PCB_PrimitiveComponent(
                uuid=comp_uuid,
                designator=f"{prim.designator}_{tag}",
                footprint_uuid=prim.footprint_uuid,
                name=prim.name,
                value=prim.value,
                lcsc_part=prim.lcsc_part,
                layer=prim.layer,
                x=prim.x + dx,
                y=prim.y + dy,
                rotation=prim.rotation,
                locked=prim.locked,
                pads=cloned_pads,
                attributes=copy.deepcopy(prim.attributes),
            )
            target._register_primitive(cloned_comp)
        elif isinstance(prim, PCB_PrimitiveLine):
            target.create_track(
                Point2D(x=prim.start.x + dx, y=prim.start.y + dy),
                Point2D(x=prim.end.x + dx, y=prim.end.y + dy),
                width=prim.width,
                layer=prim.layer,
                net_name=_scope_net_name(prim.net_name, tag),
            )
        elif isinstance(prim, PCB_PrimitiveArc):
            target.create_arc(
                Point2D(x=prim.center.x + dx, y=prim.center.y + dy),
                radius=prim.radius,
                start_angle=prim.start_angle,
                end_angle=prim.end_angle,
                width=prim.width,
                layer=prim.layer,
                net_name=_scope_net_name(prim.net_name, tag),
            )
        elif isinstance(prim, PCB_PrimitiveVia):
            target.create_via(
                x=prim.x + dx,
                y=prim.y + dy,
                diameter=prim.diameter,
                drill_diameter=prim.drill_diameter,
                net_name=_scope_net_name(prim.net_name, tag),
                start_layer=prim.start_layer,
                end_layer=prim.end_layer,
            )
        elif isinstance(prim, PCB_PrimitivePad):
            cloned_pad = PCB_PrimitivePad(
                uuid=require_uuid(None),
                pad_number=prim.pad_number,
                shape=prim.shape,
                pad_type=prim.pad_type,
                layer=prim.layer,
                x=prim.x + dx,
                y=prim.y + dy,
                width=prim.width,
                height=prim.height,
                drill_diameter=prim.drill_diameter,
                rotation=prim.rotation,
                net_name=_scope_net_name(prim.net_name, tag),
                component_uuid=None,
            )
            target.create_pad(cloned_pad)
        elif isinstance(prim, PCB_PrimitivePour):
            scoped_pour_net = _scope_net_name(prim.net_name, tag) or prim.net_name
            target.create_pour(
                [Point2D(x=pt.x + dx, y=pt.y + dy) for pt in prim.points],
                net_name=scoped_pour_net,
                layer=prim.layer,
                clearance_mm=prim.clearance_mm,
                thermal_relief=prim.thermal_relief,
                priority=prim.priority,
            )
        elif isinstance(prim, PCB_PrimitiveRegion):
            target.create_region(
                [Point2D(x=pt.x + dx, y=pt.y + dy) for pt in prim.points],
                region_type=prim.region_type,
                layer=prim.layer,
            )
        elif isinstance(prim, PCB_PrimitiveText):
            target.create_text(
                text=prim.text,
                x=prim.x + dx,
                y=prim.y + dy,
                layer=prim.layer,
                height=prim.height,
                stroke_width=prim.stroke_width,
                rotation=prim.rotation,
                mirrored=prim.mirrored,
            )
        elif isinstance(prim, PCB_PrimitiveHole):
            target.create_hole(
                x=prim.x + dx,
                y=prim.y + dy,
                diameter=prim.diameter,
                plated=prim.plated,
            )


def _add_rect_cutout(
    panel: PCB_Document,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
) -> bool:
    if (x1 - x0) < _MIN_SLOT_DIM_MM or (y1 - y0) < _MIN_SLOT_DIM_MM:
        return False
    panel.create_region(
        [
            Point2D(x=x0, y=y0),
            Point2D(x=x1, y=y0),
            Point2D(x=x1, y=y1),
            Point2D(x=x0, y=y1),
        ],
        region_type="CUTOUT",
        layer=int(PCB_LayerId.BOARD_OUTLINE),
    )
    return True


def _add_mousebite_hole_line(
    panel: PCB_Document,
    *,
    horizontal: bool,
    fixed_coord: float,
    center_coord: float,
    span_lo: float,
    span_hi: float,
    count: int,
    pitch: float,
    diameter: float,
) -> int:
    """Place a linear cluster of NPTH stamp holes along a tab edge."""
    radius = diameter * 0.5
    usable_lo = span_lo + radius
    usable_hi = span_hi - radius
    if usable_hi < usable_lo:
        return 0

    max_count = int((usable_hi - usable_lo) // pitch) + 1
    actual_count = max(1, min(count, max_count))
    total_span = (actual_count - 1) * pitch
    start = center_coord - total_span * 0.5
    if start < usable_lo:
        start = usable_lo
    elif start + total_span > usable_hi:
        start = usable_hi - total_span

    placed = 0
    for idx in range(actual_count):
        coord = start + idx * pitch
        if horizontal:
            panel.create_hole(x=coord, y=fixed_coord, diameter=diameter, plated=False)
        else:
            panel.create_hole(x=fixed_coord, y=coord, diameter=diameter, plated=False)
        placed += 1
    return placed


def _add_rails_tooling_and_fiducials(
    panel: PCB_Document,
    panel_w: float,
    panel_h: float,
    cfg: PanelConfig,
    warnings: list[str],
) -> tuple[int, int]:
    """Place 4 corner NPTH tooling holes and 3 asymmetric top SMD fiducials on breakaway rails."""
    rail_h = cfg.rail_width_mm
    if rail_h <= 0.0:
        return 0, 0

    if rail_h < cfg.tooling_hole_diameter_mm + 0.6:
        warnings.append(
            f"Rail width {rail_h:.2f} mm is tight for {cfg.tooling_hole_diameter_mm:.2f} mm tooling holes"
        )

    rail_bot_y = rail_h * 0.5
    rail_top_y = panel_h - rail_h * 0.5

    min_edge_x = max(cfg.tooling_hole_diameter_mm * 0.5 + 0.5, min(3.5, panel_w * 0.12))
    inset_x = min(min_edge_x, panel_w * 0.25)

    tooling_coords = [
        (inset_x, rail_bot_y),
        (panel_w - inset_x, rail_bot_y),
        (inset_x, rail_top_y),
        (panel_w - inset_x, rail_top_y),
    ]
    tooling_count = 0
    if panel_w > 2.0 * inset_x + cfg.tooling_hole_diameter_mm + 0.5:
        for hx, hy in tooling_coords:
            panel.create_hole(
                x=hx,
                y=hy,
                diameter=cfg.tooling_hole_diameter_mm,
                plated=False,
            )
            tooling_count += 1
    else:
        warnings.append(
            f"Panel width {panel_w:.2f} mm too narrow for 4 corner tooling holes; skipped"
        )

    fid_offset = max(
        cfg.tooling_hole_diameter_mm * 0.5 + cfg.fiducial_diameter_mm * 0.5 + 1.5,
        3.5,
    )
    left_fid_x = inset_x + fid_offset
    right_fid_x = panel_w - inset_x - fid_offset
    asym_top_fid_x = min(right_fid_x - cfg.fiducial_diameter_mm - 0.5, left_fid_x + 2.0)

    fid_count = 0
    if right_fid_x > left_fid_x + cfg.fiducial_diameter_mm + 0.5:
        fid_specs = [
            ("FID1", left_fid_x, rail_bot_y),
            ("FID2", right_fid_x, rail_bot_y),
            ("FID3", max(left_fid_x + 0.5, asym_top_fid_x), rail_top_y),
        ]
        for pad_num, fx, fy in fid_specs:
            panel.create_pad(
                PCB_PrimitivePad(
                    pad_number=pad_num,
                    shape=PadShape.ROUND,
                    pad_type=PadType.SMD,
                    layer=int(PCB_LayerId.TOP_LAYER),
                    x=fx,
                    y=fy,
                    width=cfg.fiducial_diameter_mm,
                    height=cfg.fiducial_diameter_mm,
                    drill_diameter=0.0,
                    rotation=0.0,
                    net_name=None,
                    component_uuid=None,
                )
            )
            fid_count += 1
    else:
        warnings.append(
            f"Panel width {panel_w:.2f} mm too narrow for 3 asymmetric rail fiducials; skipped"
        )

    return tooling_count, fid_count


def panelize_board(
    board: PCB_Document,
    config: PanelConfig | None = None,
) -> tuple[PCB_Document, PanelReport]:
    """Tile a PCB into a rows x cols production panel with V-Cut or Mousebites separation."""
    if not isinstance(board, PCB_Document):
        raise ValidationError("board must be a PCB_Document instance")

    outline = _validate_source_outline(board)
    cfg = config if config is not None else PanelConfig()
    warnings: list[str] = []

    ring = outline[:-1]
    xs = [pt.x for pt in ring]
    ys = [pt.y for pt in ring]
    src_min_x, src_max_x = min(xs), max(xs)
    src_min_y, src_max_y = min(ys), max(ys)
    bw = src_max_x - src_min_x
    bh = src_max_y - src_min_y

    if len(ring) != 4:
        warnings.append(
            f"Non-rectangular board outline ({len(ring)} vertices); tiling uses outer bounding box"
        )

    rail_h = cfg.rail_width_mm
    is_mousebites = cfg.separation_mode == PanelSeparationMode.MOUSEBITES
    rail_gap = cfg.spacing_y_mm if (is_mousebites and rail_h > 0.0) else 0.0

    pitch_x = bw + cfg.spacing_x_mm
    pitch_y = bh + cfg.spacing_y_mm
    array_w = cfg.cols * bw + (cfg.cols - 1) * cfg.spacing_x_mm
    array_h = cfg.rows * bh + (cfg.rows - 1) * cfg.spacing_y_mm
    panel_w = array_w
    panel_h = array_h + 2.0 * rail_h + 2.0 * rail_gap

    panel = PCB_Document(
        name=f"{board.name}_Panel_{cfg.rows}x{cfg.cols}",
        copper_layers=board.copper_layers,
    )
    panel.set_board_outline(
        [
            Point2D(x=0.0, y=0.0),
            Point2D(x=panel_w, y=0.0),
            Point2D(x=panel_w, y=panel_h),
            Point2D(x=0.0, y=panel_h),
        ],
        auto_close=True,
    )

    for r in range(cfg.rows):
        for c in range(cfg.cols):
            ox = c * pitch_x
            oy = rail_h + rail_gap + r * pitch_y
            dx = ox - src_min_x
            dy = oy - src_min_y
            tag = f"R{r + 1}C{c + 1}"
            _clone_board_instance(board, panel, dx, dy, tag)

    tooling_holes, fiducials = _add_rails_tooling_and_fiducials(
        panel, panel_w, panel_h, cfg, warnings
    )

    vcut_lines = 0
    mousebite_holes = 0

    if cfg.separation_mode == PanelSeparationMode.VCUT:
        if cfg.spacing_x_mm > 0.0 or cfg.spacing_y_mm > 0.0:
            warnings.append(
                "V-Cut panels typically use 0 mm spacing; dual score lines emitted on spaced gaps"
            )

        horiz_ys: list[float] = []
        if rail_h > 0.0:
            horiz_ys.append(rail_h)
            horiz_ys.append(panel_h - rail_h)
        for r in range(1, cfg.rows):
            if cfg.spacing_y_mm == 0.0:
                horiz_ys.append(rail_h + r * bh)
            else:
                horiz_ys.append(rail_h + r * pitch_y - cfg.spacing_y_mm)
                horiz_ys.append(rail_h + r * pitch_y)

        for y_cut in sorted(set(round(y, 6) for y in horiz_ys)):
            panel.create_track(
                Point2D(x=0.0, y=y_cut),
                Point2D(x=panel_w, y=y_cut),
                width=0.20,
                layer=int(PCB_LayerId.DOCUMENT),
                net_name=None,
            )
            panel.create_text(
                text="VCUT",
                x=min(panel_w * 0.5, max(3.0, panel_w * 0.1)),
                y=y_cut,
                layer=int(PCB_LayerId.DOCUMENT),
                height=1.0,
                stroke_width=0.15,
            )
            vcut_lines += 1

        vert_xs: list[float] = []
        for c in range(1, cfg.cols):
            if cfg.spacing_x_mm == 0.0:
                vert_xs.append(c * bw)
            else:
                vert_xs.append(c * pitch_x - cfg.spacing_x_mm)
                vert_xs.append(c * pitch_x)

        for x_cut in sorted(set(round(x, 6) for x in vert_xs)):
            panel.create_track(
                Point2D(x=x_cut, y=0.0),
                Point2D(x=x_cut, y=panel_h),
                width=0.20,
                layer=int(PCB_LayerId.DOCUMENT),
                net_name=None,
            )
            panel.create_text(
                text="VCUT",
                x=x_cut,
                y=min(panel_h * 0.5, max(3.0, panel_h * 0.1)),
                layer=int(PCB_LayerId.DOCUMENT),
                height=1.0,
                stroke_width=0.15,
                rotation=90.0,
            )
            vcut_lines += 1
    else:
        # MOUSEBITES: routing slot CUTOUT regions on BOARD_OUTLINE + stamp-hole clusters
        outer_margin = 0.2
        hole_d = cfg.mousebite_hole_diameter_mm
        hole_pitch = cfg.mousebite_pitch_mm
        min_dual_gap = hole_d + 0.35

        # 1. Horizontal routing gaps (rail seams + inter-row gaps)
        horiz_gaps: list[tuple[float, float, bool, bool]] = []
        if rail_h > 0.0 and rail_gap > 0.0:
            horiz_gaps.append((rail_h, rail_h + rail_gap, False, True))
            top_board_top = rail_h + rail_gap + array_h
            horiz_gaps.append((top_board_top, top_board_top + rail_gap, True, False))
        for r in range(1, cfg.rows):
            y_lo = rail_h + rail_gap + (r - 1) * pitch_y + bh
            y_hi = y_lo + cfg.spacing_y_mm
            horiz_gaps.append((y_lo, y_hi, True, True))

        for y_lo, y_hi, board_below, board_above in horiz_gaps:
            gap_h = y_hi - y_lo
            for c in range(cfg.cols):
                col_x0 = c * pitch_x
                col_x1 = col_x0 + bw
                tab_cx = (col_x0 + col_x1) * 0.5
                eff_tab = min(cfg.tab_width_mm, bw * 0.45)
                tab_x0 = tab_cx - eff_tab * 0.5
                tab_x1 = tab_cx + eff_tab * 0.5

                slot_left_x0 = max(outer_margin, col_x0)
                slot_right_x1 = min(panel_w - outer_margin, col_x1)
                _add_rect_cutout(panel, slot_left_x0, y_lo, tab_x0, y_hi)
                _add_rect_cutout(panel, tab_x1, y_lo, slot_right_x1, y_hi)

                if board_below and board_above and gap_h >= min_dual_gap:
                    mousebite_holes += _add_mousebite_hole_line(
                        panel,
                        horizontal=True,
                        fixed_coord=y_lo,
                        center_coord=tab_cx,
                        span_lo=tab_x0,
                        span_hi=tab_x1,
                        count=cfg.mousebite_holes_per_tab,
                        pitch=hole_pitch,
                        diameter=hole_d,
                    )
                    mousebite_holes += _add_mousebite_hole_line(
                        panel,
                        horizontal=True,
                        fixed_coord=y_hi,
                        center_coord=tab_cx,
                        span_lo=tab_x0,
                        span_hi=tab_x1,
                        count=cfg.mousebite_holes_per_tab,
                        pitch=hole_pitch,
                        diameter=hole_d,
                    )
                else:
                    if board_above and not board_below:
                        hole_y = y_hi
                    elif board_below and not board_above:
                        hole_y = y_lo
                    else:
                        hole_y = (y_lo + y_hi) * 0.5
                    mousebite_holes += _add_mousebite_hole_line(
                        panel,
                        horizontal=True,
                        fixed_coord=hole_y,
                        center_coord=tab_cx,
                        span_lo=tab_x0,
                        span_hi=tab_x1,
                        count=cfg.mousebite_holes_per_tab,
                        pitch=hole_pitch,
                        diameter=hole_d,
                    )

        # 2. Vertical routing gaps (between adjacent columns)
        for c in range(1, cfg.cols):
            x_lo = (c - 1) * pitch_x + bw
            x_hi = x_lo + cfg.spacing_x_mm
            gap_w = x_hi - x_lo
            for r in range(cfg.rows):
                row_y0 = rail_h + rail_gap + r * pitch_y
                row_y1 = row_y0 + bh
                tab_cy = (row_y0 + row_y1) * 0.5
                eff_tab = min(cfg.tab_width_mm, bh * 0.45)
                tab_y0 = tab_cy - eff_tab * 0.5
                tab_y1 = tab_cy + eff_tab * 0.5

                slot_bot_y0 = max(outer_margin, row_y0)
                slot_top_y1 = min(panel_h - outer_margin, row_y1)
                _add_rect_cutout(panel, x_lo, slot_bot_y0, x_hi, tab_y0)
                _add_rect_cutout(panel, x_lo, tab_y1, x_hi, slot_top_y1)

                if gap_w >= min_dual_gap:
                    mousebite_holes += _add_mousebite_hole_line(
                        panel,
                        horizontal=False,
                        fixed_coord=x_lo,
                        center_coord=tab_cy,
                        span_lo=tab_y0,
                        span_hi=tab_y1,
                        count=cfg.mousebite_holes_per_tab,
                        pitch=hole_pitch,
                        diameter=hole_d,
                    )
                    mousebite_holes += _add_mousebite_hole_line(
                        panel,
                        horizontal=False,
                        fixed_coord=x_hi,
                        center_coord=tab_cy,
                        span_lo=tab_y0,
                        span_hi=tab_y1,
                        count=cfg.mousebite_holes_per_tab,
                        pitch=hole_pitch,
                        diameter=hole_d,
                    )
                else:
                    mousebite_holes += _add_mousebite_hole_line(
                        panel,
                        horizontal=False,
                        fixed_coord=(x_lo + x_hi) * 0.5,
                        center_coord=tab_cy,
                        span_lo=tab_y0,
                        span_hi=tab_y1,
                        count=cfg.mousebite_holes_per_tab,
                        pitch=hole_pitch,
                        diameter=hole_d,
                    )

    if vcut_lines == 0 and mousebite_holes == 0:
        warnings.append(
            "Single 1x1 board with rail_width_mm=0 has no inter-board or rail separation cuts"
        )

    report = PanelReport(
        rows=cfg.rows,
        cols=cfg.cols,
        board_count=cfg.rows * cfg.cols,
        separation_mode=cfg.separation_mode,
        panel_width_mm=round(panel_w, 6),
        panel_height_mm=round(panel_h, 6),
        vcut_lines=vcut_lines,
        mousebite_holes=mousebite_holes,
        tooling_holes=tooling_holes,
        fiducials=fiducials,
        warnings=warnings,
    )
    return panel, report
