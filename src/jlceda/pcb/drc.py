"""PCB Design Rule Check (DRC) engine implementing DRC001-DRC009."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.errors import RuleCheckError, ValidationError
from jlceda.core.geometry import (
    Point2D,
    arc_to_polyline,
    distance_point_to_point,
    distance_point_to_segment,
    distance_segment_to_segment,
    is_closed_polygon,
    point_in_polygon,
    polygon_area,
    polygon_is_simple,
    segments_intersect,
)
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import require_non_negative, require_positive
from jlceda.lib.models import PadType
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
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
    _bboxes_within,
    _rot_rect_vertices,
    _shape_bbox,
    distance_between_shapes,
    pad_to_shape,
)

_EPS = 1e-9


class DrcSeverity(str, Enum):
    """Severity levels for PCB DRC violations."""

    ERROR = "ERROR"
    WARNING = "WARNING"
    INFO = "INFO"


class DrcRules(JlcBaseModel):
    """Configurable PCB design rule check thresholds."""

    min_clearance_mm: float = 0.15
    min_track_width_mm: float = 0.15
    min_via_diameter_mm: float = 0.40
    min_via_drill_mm: float = 0.20
    min_annular_ring_mm: float = 0.10
    min_hole_to_hole_mm: float = 0.25
    min_board_edge_clearance_mm: float = 0.30
    check_silkscreen_over_pad: bool = True
    check_unrouted: bool = True
    check_keepout: bool = True

    @field_validator(
        "min_track_width_mm",
        "min_via_diameter_mm",
        "min_via_drill_mm",
        mode="before",
    )
    @classmethod
    def _validate_positive_rules(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator(
        "min_clearance_mm",
        "min_annular_ring_mm",
        "min_hole_to_hole_mm",
        "min_board_edge_clearance_mm",
        mode="before",
    )
    @classmethod
    def _validate_non_negative_rules(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")


class DrcViolation(JlcBaseModel):
    """Individual PCB DRC rule violation."""

    rule_id: str
    severity: DrcSeverity
    message: str
    layer: int | None = None
    net_name: str | None = None
    primitive_uuids: list[str] = Field(default_factory=list)
    location: Point2D | None = None


class DrcReport(JlcBaseModel):
    """Aggregated PCB DRC check report."""

    passed: bool
    error_count: int
    warning_count: int
    info_count: int = 0
    violations: list[DrcViolation] = Field(default_factory=list)


def _shape_edge_clearance_to_outline(
    shape: tuple[Any, ...],
    outline_ring: list[Point2D],
) -> tuple[bool, float]:
    """Return (is_fully_inside, min_clearance_to_outline_mm)."""
    n = len(outline_ring)
    edges = [(outline_ring[i], outline_ring[(i + 1) % n]) for i in range(n)]
    kind = shape[0]

    if kind == "circle":
        _, center, radius = shape
        if not point_in_polygon(center, outline_ring):
            return False, -1.0
        min_d = min(distance_point_to_segment(center, e1, e2) for e1, e2 in edges) - radius
        return (min_d >= -_EPS), min_d

    if kind == "capsule":
        _, a, b, radius = shape
        if not point_in_polygon(a, outline_ring) or not point_in_polygon(b, outline_ring):
            return False, -1.0
        for e1, e2 in edges:
            if segments_intersect(a, b, e1, e2):
                return False, -1.0
        min_d = min(distance_segment_to_segment(a, b, e1, e2) for e1, e2 in edges) - radius
        return (min_d >= -_EPS), min_d

    if kind == "polyline":
        _, pts, radius = shape
        for pt in pts:
            if not point_in_polygon(pt, outline_ring):
                return False, -1.0
        min_d = float("inf")
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            for e1, e2 in edges:
                if segments_intersect(a, b, e1, e2):
                    return False, -1.0
                d = distance_segment_to_segment(a, b, e1, e2) - radius
                if d < min_d:
                    min_d = d
        return (min_d >= -_EPS), min_d

    if kind == "polygon":
        _, verts = shape
        for v in verts:
            if not point_in_polygon(v, outline_ring):
                return False, -1.0
        m = len(verts)
        min_d = float("inf")
        for i in range(m):
            v1 = verts[i]
            v2 = verts[(i + 1) % m]
            for e1, e2 in edges:
                if segments_intersect(v1, v2, e1, e2):
                    return False, -1.0
                d = distance_segment_to_segment(v1, v2, e1, e2)
                if d < min_d:
                    min_d = d
        return (min_d >= -_EPS), min_d

    raise ValidationError(f"Unsupported shape kind for outline check: {kind!r}")


class PCB_DRC:
    """PCB Design Rule Check runner implementing DRC001-DRC009."""

    def check(
        self,
        board: PCB_Document,
        rules: DrcRules | None = None,
        raise_on_error: bool = False,
    ) -> DrcReport:
        """Execute DRC001-DRC009 on board and return DrcReport."""
        if not isinstance(board, PCB_Document):
            raise ValidationError("board must be a PCB_Document instance")
        active_rules = rules if rules is not None else DrcRules()
        if not isinstance(active_rules, DrcRules):
            raise ValidationError("rules must be a DrcRules instance")

        violations: list[DrcViolation] = []

        # DRC001: Board outline missing, unclosed, self-intersecting, or zero-area
        outline = board.get_board_outline()
        outline_ring: list[Point2D] | None = None
        if (
            len(outline) < 4
            or not is_closed_polygon(outline, tol=1e-4)
            or not polygon_is_simple(outline[:-1])
            or polygon_area(outline[:-1]) <= 0.0
        ):
            violations.append(
                DrcViolation(
                    rule_id="DRC001",
                    severity=DrcSeverity.ERROR,
                    message="Board outline is missing, unclosed, self-intersecting, or has zero area",
                    layer=int(PCB_LayerId.BOARD_OUTLINE),
                )
            )
        else:
            outline_ring = outline[:-1]

        copper_items: list[dict[str, Any]] = []
        pours: list[PCB_PrimitivePour] = []
        holes: list[dict[str, Any]] = []
        restricted_regions: list[PCB_PrimitiveRegion] = []
        silk_items: list[dict[str, Any]] = []
        all_copper_layers = set(board.layer_stack.active_copper_layer_ids())

        for prim in board.list_primitives():
            if isinstance(prim, PCB_PrimitiveComponent):
                for pad in prim.pads:
                    w_pos = prim.world_pad_position(pad.pad_number)
                    w_rot = prim.world_pad_rotation(pad)
                    pad_shape = pad_to_shape(pad, center=w_pos, rotation_deg=w_rot)
                    if pad.drill_diameter > 0.0:
                        holes.append(
                            {
                                "uuid": pad.uuid,
                                "center": w_pos,
                                "diameter": pad.drill_diameter,
                                "label": f"{prim.designator}.{pad.pad_number}",
                            }
                        )
                    if pad.pad_type == PadType.NPTH:
                        # NPTH has drill hole edge clearance check (DRC005) & hole-to-hole (DRC008), no copper
                        if outline_ring is not None:
                            drilled_shape = ("circle", w_pos, pad.drill_diameter * 0.5)
                            inside, edge_d = _shape_edge_clearance_to_outline(
                                drilled_shape, outline_ring
                            )
                            if (not inside) or (
                                edge_d < active_rules.min_board_edge_clearance_mm - _EPS
                            ):
                                violations.append(
                                    DrcViolation(
                                        rule_id="DRC005",
                                        severity=DrcSeverity.ERROR,
                                        message=(
                                            f"NPTH pad {prim.designator}.{pad.pad_number} violates "
                                            f"board edge clearance ({edge_d:.3f} mm < "
                                            f"{active_rules.min_board_edge_clearance_mm:.3f} mm)"
                                        ),
                                        layer=pad.layer,
                                        primitive_uuids=[pad.uuid],
                                        location=w_pos,
                                    )
                                )
                        continue

                    layers = board._pad_copper_layers(pad)
                    if layers:
                        copper_items.append(
                            {
                                "uuid": pad.uuid,
                                "kind": "pad",
                                "label": f"{prim.designator}.{pad.pad_number}",
                                "layers": layers,
                                "net_name": pad.net_name,
                                "shape": pad_shape,
                                "location": w_pos,
                                "side_layer": pad.layer,
                            }
                        )

            elif isinstance(prim, PCB_PrimitivePad):
                pos = Point2D(x=prim.x, y=prim.y)
                pad_shape = pad_to_shape(prim, center=pos, rotation_deg=prim.rotation)
                if prim.drill_diameter > 0.0:
                    holes.append(
                        {
                            "uuid": prim.uuid,
                            "center": pos,
                            "diameter": prim.drill_diameter,
                            "label": f"PAD.{prim.pad_number}",
                        }
                    )
                if prim.pad_type == PadType.NPTH:
                    if outline_ring is not None:
                        drilled_shape = ("circle", pos, prim.drill_diameter * 0.5)
                        inside, edge_d = _shape_edge_clearance_to_outline(
                            drilled_shape, outline_ring
                        )
                        if (not inside) or (
                            edge_d < active_rules.min_board_edge_clearance_mm - _EPS
                        ):
                            violations.append(
                                DrcViolation(
                                    rule_id="DRC005",
                                    severity=DrcSeverity.ERROR,
                                    message=(
                                        f"NPTH pad {prim.pad_number} violates board edge clearance "
                                        f"({edge_d:.3f} mm < {active_rules.min_board_edge_clearance_mm:.3f} mm)"
                                    ),
                                    layer=prim.layer,
                                    primitive_uuids=[prim.uuid],
                                    location=pos,
                                )
                            )
                    continue

                layers = board._pad_copper_layers(prim)
                if layers:
                    copper_items.append(
                        {
                            "uuid": prim.uuid,
                            "kind": "pad",
                            "label": f"PAD.{prim.pad_number}",
                            "layers": layers,
                            "net_name": prim.net_name,
                            "shape": pad_shape,
                            "location": pos,
                            "side_layer": prim.layer,
                        }
                    )

            elif isinstance(prim, PCB_PrimitiveLine):
                if board.layer_stack.is_copper_layer(prim.layer):
                    # DRC002: minimum track width
                    if prim.width < active_rules.min_track_width_mm - _EPS:
                        violations.append(
                            DrcViolation(
                                rule_id="DRC002",
                                severity=DrcSeverity.ERROR,
                                message=(
                                    f"Track width {prim.width:.3f} mm is below minimum "
                                    f"{active_rules.min_track_width_mm:.3f} mm"
                                ),
                                layer=prim.layer,
                                net_name=prim.net_name,
                                primitive_uuids=[prim.uuid],
                                location=prim.start,
                            )
                        )
                    copper_items.append(
                        {
                            "uuid": prim.uuid,
                            "kind": "track",
                            "label": f"Track({prim.uuid[:8]})",
                            "layers": {prim.layer},
                            "net_name": prim.net_name,
                            "shape": ("capsule", prim.start, prim.end, prim.width * 0.5),
                            "location": prim.start,
                        }
                    )
                elif prim.layer in (int(PCB_LayerId.TOP_SILK), int(PCB_LayerId.BOTTOM_SILK)):
                    silk_items.append(
                        {
                            "uuid": prim.uuid,
                            "layer": prim.layer,
                            "shape": ("capsule", prim.start, prim.end, prim.width * 0.5),
                            "location": prim.start,
                            "label": f"SilkLine({prim.uuid[:8]})",
                        }
                    )

            elif isinstance(prim, PCB_PrimitiveArc):
                pts = arc_to_polyline(
                    prim.center, prim.radius, prim.start_angle, prim.end_angle, segments=16
                )
                if board.layer_stack.is_copper_layer(prim.layer):
                    # DRC002: minimum arc track width
                    if prim.width < active_rules.min_track_width_mm - _EPS:
                        violations.append(
                            DrcViolation(
                                rule_id="DRC002",
                                severity=DrcSeverity.ERROR,
                                message=(
                                    f"Arc width {prim.width:.3f} mm is below minimum "
                                    f"{active_rules.min_track_width_mm:.3f} mm"
                                ),
                                layer=prim.layer,
                                net_name=prim.net_name,
                                primitive_uuids=[prim.uuid],
                                location=prim.center,
                            )
                        )
                    copper_items.append(
                        {
                            "uuid": prim.uuid,
                            "kind": "arc",
                            "label": f"Arc({prim.uuid[:8]})",
                            "layers": {prim.layer},
                            "net_name": prim.net_name,
                            "shape": ("polyline", pts, prim.width * 0.5),
                            "location": prim.center,
                        }
                    )
                elif prim.layer in (int(PCB_LayerId.TOP_SILK), int(PCB_LayerId.BOTTOM_SILK)):
                    silk_items.append(
                        {
                            "uuid": prim.uuid,
                            "layer": prim.layer,
                            "shape": ("polyline", pts, prim.width * 0.5),
                            "location": prim.center,
                            "label": f"SilkArc({prim.uuid[:8]})",
                        }
                    )

            elif isinstance(prim, PCB_PrimitiveVia):
                pos = Point2D(x=prim.x, y=prim.y)
                annular_ring = (prim.diameter - prim.drill_diameter) * 0.5
                # DRC003: via diameter, drill, annular ring
                if (
                    prim.diameter < active_rules.min_via_diameter_mm - _EPS
                    or prim.drill_diameter < active_rules.min_via_drill_mm - _EPS
                    or annular_ring < active_rules.min_annular_ring_mm - _EPS
                ):
                    violations.append(
                        DrcViolation(
                            rule_id="DRC003",
                            severity=DrcSeverity.ERROR,
                            message=(
                                f"Via ({prim.diameter:.3f}/{prim.drill_diameter:.3f} mm, "
                                f"ring {annular_ring:.3f} mm) violates via design rules"
                            ),
                            layer=prim.start_layer,
                            net_name=prim.net_name,
                            primitive_uuids=[prim.uuid],
                            location=pos,
                        )
                    )
                via_layers = board.layer_stack.copper_layers_between(
                    prim.start_layer, prim.end_layer
                )
                copper_items.append(
                    {
                        "uuid": prim.uuid,
                        "kind": "via",
                        "label": f"Via({prim.uuid[:8]})",
                        "layers": via_layers,
                        "net_name": prim.net_name,
                        "shape": ("circle", pos, prim.diameter * 0.5),
                        "location": pos,
                    }
                )
                holes.append(
                    {
                        "uuid": prim.uuid,
                        "center": pos,
                        "diameter": prim.drill_diameter,
                        "label": f"Via({prim.uuid[:8]})",
                    }
                )

            elif isinstance(prim, PCB_PrimitivePour):
                pours.append(prim)

            elif isinstance(prim, PCB_PrimitiveHole):
                pos = Point2D(x=prim.x, y=prim.y)
                holes.append(
                    {
                        "uuid": prim.uuid,
                        "center": pos,
                        "diameter": prim.diameter,
                        "label": f"Hole({prim.uuid[:8]})",
                    }
                )
                if outline_ring is not None:
                    hole_shape = ("circle", pos, prim.diameter * 0.5)
                    inside, edge_d = _shape_edge_clearance_to_outline(hole_shape, outline_ring)
                    if (not inside) or (edge_d < active_rules.min_board_edge_clearance_mm - _EPS):
                        violations.append(
                            DrcViolation(
                                rule_id="DRC005",
                                severity=DrcSeverity.ERROR,
                                message=(
                                    f"Mounting hole violates board edge clearance "
                                    f"({edge_d:.3f} mm < {active_rules.min_board_edge_clearance_mm:.3f} mm)"
                                ),
                                primitive_uuids=[prim.uuid],
                                location=pos,
                            )
                        )

            elif isinstance(prim, PCB_PrimitiveRegion):
                if prim.region_type in ("KEEPOUT", "CUTOUT"):
                    restricted_regions.append(prim)

            elif isinstance(prim, PCB_PrimitiveText):
                if prim.layer in (int(PCB_LayerId.TOP_SILK), int(PCB_LayerId.BOTTOM_SILK)):
                    text_w = max(prim.height * 0.6, len(prim.text) * prim.height * 0.6)
                    verts = _rot_rect_vertices(
                        prim.x, prim.y, text_w, prim.height, prim.rotation
                    )
                    silk_items.append(
                        {
                            "uuid": prim.uuid,
                            "layer": prim.layer,
                            "shape": ("polygon", verts),
                            "location": Point2D(x=prim.x, y=prim.y),
                            "label": f"SilkText({prim.text!r})",
                        }
                    )

        # DRC004: Copper-to-copper clearance between different-net or unassigned copper primitives
        n_copper = len(copper_items)
        # Reject distant pairs before expensive polygon and arc comparisons.
        # Keep the original traversal order and exact checks for all candidates.
        clearance = active_rules.min_clearance_mm + _EPS
        for item in copper_items:
            item["bbox"] = _shape_bbox(item["shape"])
        for i in range(n_copper):
            a = copper_items[i]
            for j in range(i + 1, n_copper):
                b = copper_items[j]
                if a["net_name"] and b["net_name"] and a["net_name"] == b["net_name"]:
                    continue
                if not _bboxes_within(a["bbox"], b["bbox"], clearance):
                    continue
                shared_layers = a["layers"] & b["layers"]
                if not shared_layers:
                    continue
                dist = distance_between_shapes(a["shape"], b["shape"])
                if dist < active_rules.min_clearance_mm - _EPS:
                    violations.append(
                        DrcViolation(
                            rule_id="DRC004",
                            severity=DrcSeverity.ERROR,
                            message=(
                                f"Copper clearance violation ({dist:.3f} mm < "
                                f"{active_rules.min_clearance_mm:.3f} mm) between "
                                f"{a['label']} ({a['net_name'] or 'unassigned'}) and "
                                f"{b['label']} ({b['net_name'] or 'unassigned'})"
                            ),
                            layer=min(shared_layers),
                            primitive_uuids=[a["uuid"], b["uuid"]],
                            location=a["location"],
                        )
                    )

        # DRC004 for pours: flag insufficient clearance rule OR direct unclipped polygon overlap
        for pour in pours:
            pour_shape = ("polygon", pour.points)
            pour_bbox = _shape_bbox(pour_shape)
            low_clearance = pour.clearance_mm < active_rules.min_clearance_mm - _EPS
            for item in copper_items:
                if pour.layer not in item["layers"]:
                    continue
                if item["net_name"] == pour.net_name:
                    continue
                if not _bboxes_within(pour_bbox, item["bbox"], clearance):
                    continue
                dist = distance_between_shapes(pour_shape, item["shape"])
                if low_clearance and dist < active_rules.min_clearance_mm - _EPS:
                    violations.append(
                        DrcViolation(
                            rule_id="DRC004",
                            severity=DrcSeverity.ERROR,
                            message=(
                                f"Copper pour clearance {pour.clearance_mm:.3f} mm is below "
                                f"minimum {active_rules.min_clearance_mm:.3f} mm near {item['label']}"
                            ),
                            layer=pour.layer,
                            net_name=pour.net_name,
                            primitive_uuids=[pour.uuid, item["uuid"]],
                            location=item["location"],
                        )
                    )
                elif dist <= _EPS:
                    violations.append(
                        DrcViolation(
                            rule_id="DRC004",
                            severity=DrcSeverity.ERROR,
                            message=(
                                f"Unclipped copper pour ({pour.net_name}) overlaps foreign copper "
                                f"{item['label']} ({item['net_name'] or 'unassigned'})"
                            ),
                            layer=pour.layer,
                            net_name=pour.net_name,
                            primitive_uuids=[pour.uuid, item["uuid"]],
                            location=item["location"],
                        )
                    )

        # DRC005: Copper outside board outline or edge clearance < min_board_edge_clearance_mm
        if outline_ring is not None:
            for item in copper_items:
                inside, edge_d = _shape_edge_clearance_to_outline(item["shape"], outline_ring)
                if (not inside) or (edge_d < active_rules.min_board_edge_clearance_mm - _EPS):
                    violations.append(
                        DrcViolation(
                            rule_id="DRC005",
                            severity=DrcSeverity.ERROR,
                            message=(
                                f"{item['label']} violates board outline / edge clearance "
                                f"({edge_d:.3f} mm < {active_rules.min_board_edge_clearance_mm:.3f} mm)"
                            ),
                            layer=min(item["layers"]),
                            net_name=item["net_name"],
                            primitive_uuids=[item["uuid"]],
                            location=item["location"],
                        )
                    )
            for pour in pours:
                inside, edge_d = _shape_edge_clearance_to_outline(
                    ("polygon", pour.points), outline_ring
                )
                if (not inside) or (edge_d < active_rules.min_board_edge_clearance_mm - _EPS):
                    violations.append(
                        DrcViolation(
                            rule_id="DRC005",
                            severity=DrcSeverity.ERROR,
                            message=(
                                f"Copper pour ({pour.net_name}) violates board outline / edge clearance "
                                f"({edge_d:.3f} mm < {active_rules.min_board_edge_clearance_mm:.3f} mm)"
                            ),
                            layer=pour.layer,
                            net_name=pour.net_name,
                            primitive_uuids=[pour.uuid],
                            location=pour.points[0],
                        )
                    )

        # DRC006: Copper or component pad intersecting a KEEPOUT or CUTOUT region
        if active_rules.check_keepout:
            for region in restricted_regions:
                # A physical cutout crosses the entire stack, regardless of its drawing layer.
                if region.region_type == "CUTOUT" or region.layer in (
                    int(PCB_LayerId.KEEPOUT),
                    int(PCB_LayerId.MULTI_LAYER),
                ):
                    region_layers = all_copper_layers
                elif board.layer_stack.is_copper_layer(region.layer):
                    region_layers = {region.layer}
                else:
                    region_layers = set()

                region_shape = ("polygon", region.points)
                for item in copper_items:
                    shared = item["layers"] & region_layers
                    if not shared:
                        continue
                    if distance_between_shapes(item["shape"], region_shape) <= _EPS:
                        violations.append(
                            DrcViolation(
                                rule_id="DRC006",
                                severity=DrcSeverity.ERROR,
                                message=(
                                    f"{item['label']} intersects {region.region_type} region ({region.uuid[:8]})"
                                ),
                                layer=min(shared),
                                net_name=item["net_name"],
                                primitive_uuids=[item["uuid"], region.uuid],
                                location=item["location"],
                            )
                        )
                for pour in pours:
                    if pour.layer not in region_layers:
                        continue
                    if distance_between_shapes(("polygon", pour.points), region_shape) <= _EPS:
                        violations.append(
                            DrcViolation(
                                rule_id="DRC006",
                                severity=DrcSeverity.ERROR,
                                message=(
                                    f"Copper pour ({pour.net_name}) intersects {region.region_type} region "
                                    f"({region.uuid[:8]})"
                                ),
                                layer=pour.layer,
                                net_name=pour.net_name,
                                primitive_uuids=[pour.uuid, region.uuid],
                                location=pour.points[0],
                            )
                        )

        # DRC007: Unrouted net / remaining airwires
        if active_rules.check_unrouted:
            airwires = board.compute_ratsnest()
            for airwire in airwires:
                fx, fy = airwire["from_pos"]
                violations.append(
                    DrcViolation(
                        rule_id="DRC007",
                        severity=DrcSeverity.ERROR,
                        message=(
                            f"Unrouted net {airwire['net_name']!r}: airwire from "
                            f"{airwire['from_designator']}.{airwire['from_pad']} to "
                            f"{airwire['to_designator']}.{airwire['to_pad']} "
                            f"({airwire['length_mm']:.3f} mm)"
                        ),
                        net_name=airwire["net_name"],
                        location=Point2D(x=fx, y=fy),
                    )
                )

        # DRC008: Hole-to-hole edge clearance
        n_holes = len(holes)
        for i in range(n_holes):
            h1 = holes[i]
            for j in range(i + 1, n_holes):
                h2 = holes[j]
                edge_dist = distance_point_to_point(h1["center"], h2["center"]) - 0.5 * (
                    h1["diameter"] + h2["diameter"]
                )
                if edge_dist < active_rules.min_hole_to_hole_mm - _EPS:
                    violations.append(
                        DrcViolation(
                            rule_id="DRC008",
                            severity=DrcSeverity.ERROR,
                            message=(
                                f"Hole-to-hole clearance {edge_dist:.3f} mm < "
                                f"{active_rules.min_hole_to_hole_mm:.3f} mm between "
                                f"{h1['label']} and {h2['label']}"
                            ),
                            primitive_uuids=[h1["uuid"], h2["uuid"]],
                            location=h1["center"],
                        )
                    )

        # DRC009: Silkscreen overlapping exposed pads on matching side (WARNING)
        if active_rules.check_silkscreen_over_pad and silk_items:
            pads_only = [item for item in copper_items if item["kind"] == "pad"]
            for silk in silk_items:
                silk_bbox = _shape_bbox(silk["shape"])
                expected_copper = (
                    int(PCB_LayerId.TOP_LAYER)
                    if silk["layer"] == int(PCB_LayerId.TOP_SILK)
                    else int(PCB_LayerId.BOTTOM_LAYER)
                )
                for pad_item in pads_only:
                    pad_side = pad_item.get("side_layer")
                    if pad_side not in (expected_copper, int(PCB_LayerId.MULTI_LAYER)):
                        continue
                    if not _bboxes_within(silk_bbox, pad_item["bbox"], _EPS):
                        continue
                    if distance_between_shapes(silk["shape"], pad_item["shape"]) <= _EPS:
                        violations.append(
                            DrcViolation(
                                rule_id="DRC009",
                                severity=DrcSeverity.WARNING,
                                message=(
                                    f"Silkscreen {silk['label']} overlaps exposed pad "
                                    f"{pad_item['label']} on matching side"
                                ),
                                layer=silk["layer"],
                                primitive_uuids=[silk["uuid"], pad_item["uuid"]],
                                location=silk["location"],
                            )
                        )

        error_count = sum(1 for v in violations if v.severity == DrcSeverity.ERROR)
        warning_count = sum(1 for v in violations if v.severity == DrcSeverity.WARNING)
        info_count = sum(1 for v in violations if v.severity == DrcSeverity.INFO)
        report = DrcReport(
            passed=(error_count == 0),
            error_count=error_count,
            warning_count=warning_count,
            info_count=info_count,
            violations=violations,
        )
        if raise_on_error and error_count > 0:
            raise RuleCheckError(
                f"PCB DRC failed with {error_count} error(s)",
                details={"report": report.model_dump(mode="json")},
            )
        return report
