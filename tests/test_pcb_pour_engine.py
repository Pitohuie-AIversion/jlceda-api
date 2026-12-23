"""Comprehensive tests for 2D polygon boolean clipping, island removal, and thermal relief."""

from __future__ import annotations

import math

import pytest

from jlceda.core.errors import ValidationError
from jlceda.core.geometry import Point2D, polygon_area, polygon_is_simple
from jlceda.lib.models import LIB_Footprint, LIB_FootprintPad, PadShape, PadType
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.pour_engine import (
    CopperFace,
    PourClipResult,
    ThermalSpoke,
    clip_pour,
    expand_primitive_to_polygon,
    polygon_difference,
    polygon_intersection,
)
from jlceda.pcb.primitives import (
    PCB_PrimitiveArc,
    PCB_PrimitiveHole,
    PCB_PrimitiveLine,
    PCB_PrimitivePad,
    PCB_PrimitiveRegion,
    PCB_PrimitiveVia,
    distance_between_shapes,
    pad_to_shape,
)


def _pts(coords: list[tuple[float, float]]) -> list[Point2D]:
    return [Point2D(x=x, y=y) for x, y in coords]


def _signed_area_p2d(verts: list[Point2D]) -> float:
    total = 0.0
    n = len(verts)
    for i in range(n):
        a = verts[i]
        b = verts[(i + 1) % n]
        total += a.x * b.y - b.x * a.y
    return 0.5 * total


def _rect(x0: float, y0: float, x1: float, y1: float) -> list[Point2D]:
    return _pts([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])


# ---------------------------------------------------------------------------
# 1. DTO Strict Validation Tests
# ---------------------------------------------------------------------------


def test_dto_models_forbid_extra_and_validate_assignments() -> None:
    face = CopperFace(
        outer=_rect(0, 0, 10, 10),
        holes=[],
        area_mm2=100.0,
        connected_to_net=True,
        anchor_uuids=["anchor1"],
    )
    assert face.removed_as_island is False
    with pytest.raises(Exception):
        CopperFace(
            outer=_rect(0, 0, 10, 10),
            area_mm2=100.0,
            connected_to_net=True,
            unexpected_field=123,  # type: ignore[call-arg]
        )
    with pytest.raises(ValidationError):
        face.area_mm2 = -1.0

    spoke = ThermalSpoke(
        pad_uuid="pad1",
        start=Point2D(x=0.0, y=0.0),
        end=Point2D(x=1.0, y=0.0),
        width_mm=0.25,
        angle_deg=0.0,
        kept=True,
    )
    assert spoke.blocked_reason == ""
    with pytest.raises(ValidationError):
        spoke.width_mm = 0.0

    res = PourClipResult(pour_uuid="pour1", net_name="GND", layer=1)
    assert res.kept_faces == []
    assert res.removed_islands == []
    assert res.thermal_spokes == []
    assert res.warnings == []


# ---------------------------------------------------------------------------
# 2. Pure 2D Boolean Engine Tests (Difference & Intersection)
# ---------------------------------------------------------------------------


def test_polygon_difference_interior_hole_exact_orientation_and_collinear_clean() -> None:
    subject = _rect(0, 0, 10, 10)
    hole_clip = _rect(3, 3, 7, 7)

    faces = polygon_difference(subject, [hole_clip])
    assert len(faces) == 1
    outer, holes = faces[0]
    assert len(outer) == 4
    assert _signed_area_p2d(outer) == pytest.approx(100.0, abs=1e-6)
    assert polygon_is_simple(outer)
    assert len(holes) == 1
    assert len(holes[0]) == 4
    assert _signed_area_p2d(holes[0]) == pytest.approx(-16.0, abs=1e-6)
    assert polygon_is_simple(holes[0])


def test_polygon_difference_full_split_into_two_disjoint_pieces() -> None:
    subject = _rect(0, 0, 10, 10)
    cut_bar = _rect(4, -2, 6, 12)

    faces = polygon_difference(subject, [cut_bar])
    assert len(faces) == 2
    areas = sorted(_signed_area_p2d(outer) for outer, _ in faces)
    assert areas == pytest.approx([40.0, 40.0], abs=1e-6)
    for outer, holes in faces:
        assert holes == []
        assert len(outer) == 4
        assert polygon_is_simple(outer)


def test_polygon_difference_partial_boundary_notch_and_flush_edge() -> None:
    subject = _rect(0, 0, 10, 10)
    notch = _rect(4, 6, 6, 12)
    faces = polygon_difference(subject, [notch])
    assert len(faces) == 1
    outer, holes = faces[0]
    assert holes == []
    assert len(outer) == 8
    assert _signed_area_p2d(outer) == pytest.approx(92.0, abs=1e-6)
    assert polygon_is_simple(outer)

    # Flush boundary clip sharing exact left, top, and bottom edges
    flush = _rect(0, 0, 4, 10)
    faces_flush = polygon_difference(subject, [flush])
    assert len(faces_flush) == 1
    outer_f, holes_f = faces_flush[0]
    assert holes_f == []
    assert len(outer_f) == 4
    assert _signed_area_p2d(outer_f) == pytest.approx(60.0, abs=1e-6)


def test_polygon_difference_overlapping_clips_union_and_ring_island() -> None:
    subject = _rect(0, 0, 20, 20)
    # Two overlapping interior clips forming a single L-shaped cutout union
    clip_a = _rect(4, 4, 12, 8)
    clip_b = _rect(8, 6, 14, 14)
    # Union area: 8*4 + 6*8 - 4*2 = 32 + 48 - 8 = 72
    faces = polygon_difference(subject, [clip_a, clip_b])
    assert len(faces) == 1
    outer, holes = faces[0]
    assert len(holes) == 1
    assert polygon_is_simple(holes[0])
    assert _signed_area_p2d(holes[0]) == pytest.approx(-72.0, abs=1e-6)

    # Four overlapping bars forming a closed ring -> outer face with hole + interior island
    bars = [
        _rect(4, 4, 16, 6),    # bottom
        _rect(4, 14, 16, 16),  # top
        _rect(4, 4, 6, 16),    # left
        _rect(14, 4, 16, 16),  # right
    ]
    ring_faces = polygon_difference(subject, bars)
    assert len(ring_faces) == 2
    # Largest face is outer frame (400 - 144 = 256), second is inner island [6,14]^2 (64)
    net_areas = sorted(
        polygon_area(o) - sum(polygon_area(h) for h in hs) for o, hs in ring_faces
    )
    assert net_areas == pytest.approx([64.0, 256.0], abs=1e-6)
    outer_face = max(ring_faces, key=lambda f: polygon_area(f[0]))
    inner_face = min(ring_faces, key=lambda f: polygon_area(f[0]))
    assert len(outer_face[1]) == 1
    assert len(inner_face[1]) == 0
    assert polygon_area(inner_face[0]) == pytest.approx(64.0, abs=1e-6)


def test_polygon_difference_concave_l_shape_and_multi_obstacle_union() -> None:
    # Concave L-shape: [0, 20]x[0, 10] union [0, 10]x[10, 20] -> area = 300
    l_shape = _pts([(0, 0), (20, 0), (20, 10), (10, 10), (10, 20), (0, 20)])
    # Overlapping obstacles: one interior cross in lower arm + one notch at inner corner
    c1 = _rect(13, 2, 17, 8)   # 4x6 = 24 inside lower-right arm
    c2 = _rect(12, 4, 18, 6)   # 6x2 = 12 overlapping c1 (overlap 4x2 = 8 -> union = 28)
    c3 = _rect(8, 8, 12, 12)   # overlaps L-shape in [8,10]x[8,12] union [10,12]x[8,10] = 8+4 = 12
    # Expected net area: 300 - 28 - 12 = 260
    faces = polygon_difference(l_shape, [c1, c2, c3])
    assert len(faces) == 1
    outer, holes = faces[0]
    assert len(holes) == 1
    assert polygon_is_simple(outer)
    assert polygon_is_simple(holes[0])
    net_area = polygon_area(outer) - sum(polygon_area(h) for h in holes)
    assert net_area == pytest.approx(260.0, abs=1e-5)


def test_polygon_difference_pinch_touching_vertices_remain_simple() -> None:
    subject = _rect(0, 0, 10, 10)
    # Checkerboard pinch: two opposite corners cut -> 2 simple CCW squares
    faces_cb = polygon_difference(subject, [_rect(0, 0, 5, 5), _rect(5, 5, 10, 10)])
    assert len(faces_cb) == 2
    for outer, holes in faces_cb:
        assert holes == []
        assert polygon_is_simple(outer)
        assert _signed_area_p2d(outer) == pytest.approx(25.0, abs=1e-6)

    # Two interior holes touching at (5, 5) -> 1 outer + 2 simple CW holes
    faces_holes = polygon_difference(subject, [_rect(2, 2, 5, 5), _rect(5, 5, 8, 8)])
    assert len(faces_holes) == 1
    outer, holes = faces_holes[0]
    assert len(holes) == 2
    assert polygon_is_simple(outer)
    for h in holes:
        assert polygon_is_simple(h)
        assert _signed_area_p2d(h) == pytest.approx(-9.0, abs=1e-6)

    # Diamond hole touching left wall at single vertex (0, 5) -> simple outer + simple CW hole
    diamond = _pts([(0, 5), (2, 3), (4, 5), (2, 7)])
    faces_dia = polygon_difference(subject, [diamond])
    assert len(faces_dia) == 1
    outer_d, holes_d = faces_dia[0]
    assert polygon_is_simple(outer_d)
    assert len(holes_d) == 1
    assert polygon_is_simple(holes_d[0])
    assert polygon_area(outer_d) - polygon_area(holes_d[0]) == pytest.approx(92.0, abs=1e-6)


def test_polygon_intersection_convex_concave_and_disjoint() -> None:
    # Partial overlap
    res = polygon_intersection(_rect(0, 0, 10, 10), _rect(5, 5, 15, 15))
    assert len(res) == 1
    assert _signed_area_p2d(res[0][0]) == pytest.approx(25.0, abs=1e-6)

    # Disjoint
    assert polygon_intersection(_rect(0, 0, 5, 5), _rect(10, 10, 15, 15)) == []

    # Concave C-shape intersected with vertical bar splitting into 2 disjoint faces
    c_shape = _pts([(0, 0), (10, 0), (10, 3), (3, 3), (3, 7), (10, 7), (10, 10), (0, 10)])
    bar = _rect(5, -1, 8, 11)
    pieces = polygon_intersection(c_shape, bar)
    assert len(pieces) == 2
    areas = sorted(_signed_area_p2d(o) for o, _ in pieces)
    assert areas == pytest.approx([9.0, 9.0], abs=1e-6)

    # Complete coverage difference -> empty
    assert polygon_difference(_rect(2, 2, 8, 8), [_rect(0, 0, 10, 10)]) == []


# ---------------------------------------------------------------------------
# 3. Primitive-to-Polygon Expansion Tests
# ---------------------------------------------------------------------------


def test_expand_primitive_to_polygon_all_types_and_clearance_guarantee() -> None:
    clr = 0.25

    # Round pad
    round_pad = PCB_PrimitivePad(
        pad_number="1", shape=PadShape.ROUND, pad_type=PadType.SMD,
        layer=1, x=10.0, y=10.0, width=1.0, height=1.0, net_name="SIG",
    )
    poly_round = expand_primitive_to_polygon(round_pad, clr, arc_segments=16)
    assert polygon_is_simple(poly_round)
    assert _signed_area_p2d(poly_round) > math.pi * (0.5 + clr) ** 2 * 0.99
    # Every boundary edge of circumscribed circle has distance >= r + clr from center
    for i in range(len(poly_round)):
        a, b = poly_round[i], poly_round[(i + 1) % len(poly_round)]
        dist_edge = distance_between_shapes(("capsule", a, b, 0.0), pad_to_shape(round_pad))
        assert dist_edge >= clr - 1e-6

    # Rotated rectangular pad
    rect_pad = PCB_PrimitivePad(
        pad_number="2", shape=PadShape.RECT, pad_type=PadType.SMD,
        layer=1, x=5.0, y=5.0, width=2.0, height=1.0, rotation=45.0, net_name="SIG",
    )
    poly_rect = expand_primitive_to_polygon(rect_pad, clr)
    assert len(poly_rect) == 4
    assert _signed_area_p2d(poly_rect) == pytest.approx((2.0 + 2 * clr) * (1.0 + 2 * clr), abs=1e-6)

    # Rotated oval pad
    oval_pad = PCB_PrimitivePad(
        pad_number="3", shape=PadShape.OVAL, pad_type=PadType.SMD,
        layer=1, x=8.0, y=6.0, width=3.0, height=1.2, rotation=30.0, net_name="SIG",
    )
    poly_oval = expand_primitive_to_polygon(oval_pad, clr, arc_segments=16)
    assert polygon_is_simple(poly_oval)
    assert _signed_area_p2d(poly_oval) > 0.0

    # NPTH pad
    npth_pad = PCB_PrimitivePad(
        pad_number="H1", shape=PadShape.ROUND, pad_type=PadType.NPTH,
        layer=int(PCB_LayerId.MULTI_LAYER), x=15.0, y=15.0, width=2.0, height=2.0, drill_diameter=2.0,
    )
    poly_npth = expand_primitive_to_polygon(npth_pad, clr, arc_segments=16)
    assert polygon_is_simple(poly_npth)
    assert _signed_area_p2d(poly_npth) == pytest.approx(math.pi * 1.25 ** 2, rel=0.02)

    # Track capsule
    track = PCB_PrimitiveLine(
        layer=1, start=Point2D(x=0.0, y=0.0), end=Point2D(x=10.0, y=0.0), width=0.5, net_name="SIG",
    )
    poly_track = expand_primitive_to_polygon(track, clr, arc_segments=16)
    assert polygon_is_simple(poly_track)
    expected_capsule_area = 10.0 * (0.5 + 2 * clr) + math.pi * (0.25 + clr) ** 2
    assert _signed_area_p2d(poly_track) == pytest.approx(expected_capsule_area, rel=0.02)

    # Arc (90-degree open arc & 360-degree full ring)
    arc90 = PCB_PrimitiveArc(
        layer=1, center=Point2D(x=0.0, y=0.0), radius=5.0,
        start_angle=0.0, end_angle=90.0, width=0.4, net_name="SIG",
    )
    poly_arc = expand_primitive_to_polygon(arc90, clr, arc_segments=16)
    assert polygon_is_simple(poly_arc)
    assert _signed_area_p2d(poly_arc) > 0.0

    # Via & Hole
    via = PCB_PrimitiveVia(x=10.0, y=10.0, diameter=0.8, drill_diameter=0.4, net_name="SIG")
    hole = PCB_PrimitiveHole(x=20.0, y=20.0, diameter=3.0, plated=False)
    assert polygon_is_simple(expand_primitive_to_polygon(via, clr))
    assert polygon_is_simple(expand_primitive_to_polygon(hole, clr))

    # KEEPOUT region must NOT receive extra clearance bloat
    ko = PCB_PrimitiveRegion(
        layer=int(PCB_LayerId.KEEPOUT),
        region_type="KEEPOUT",
        points=_rect(2, 2, 6, 8),
    )
    poly_ko = expand_primitive_to_polygon(ko, clearance_mm=1.0)
    assert len(poly_ko) == 4
    assert _signed_area_p2d(poly_ko) == pytest.approx(24.0, abs=1e-6)


# ---------------------------------------------------------------------------
# 4. Pour Split & Dead-Copper / Isolated Island Removal Tests
# ---------------------------------------------------------------------------


def test_pour_split_in_half_by_foreign_track_and_island_removal() -> None:
    board = PCB_Document(name="SplitBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 20), (0, 20)], auto_close=True)
    pour = board.create_pour(
        [(2, 2), (38, 2), (38, 18), (2, 18)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.25,
        thermal_relief=False,
    )
    # Foreign-net vertical track slicing all the way across the pour at x = 20
    board.create_track((20.0, 0.5), (20.0, 19.5), width=0.5, layer=1, net_name="SIG")
    # Anchor ONLY the left half with a same-net GND via at (10, 10)
    gnd_via = board.create_via(10.0, 10.0, diameter=0.8, drill_diameter=0.4, net_name="GND")

    # Case A: remove_islands=False -> both halves stay in kept_faces
    res_keep = clip_pour(board, pour, remove_islands=False)
    assert len(res_keep.kept_faces) == 2
    assert res_keep.removed_islands == []
    connected_flags = sorted(f.connected_to_net for f in res_keep.kept_faces)
    assert connected_flags == [False, True]

    # Case B: remove_islands=True -> left anchored half kept, right dead half removed!
    res_pruned = clip_pour(board, pour, remove_islands=True)
    assert len(res_pruned.kept_faces) == 1
    assert len(res_pruned.removed_islands) == 1

    kept = res_pruned.kept_faces[0]
    removed = res_pruned.removed_islands[0]
    assert kept.connected_to_net is True
    assert kept.removed_as_island is False
    assert gnd_via.uuid in kept.anchor_uuids
    assert all(pt.x < 20.0 for pt in kept.outer)

    assert removed.connected_to_net is False
    assert removed.removed_as_island is True
    assert removed.anchor_uuids == []
    assert all(pt.x > 20.0 for pt in removed.outer)

    # Expected width of each half: track half-width + clearance = 0.25 + 0.25 = 0.50 -> x in [2, 19.5] and [20.5, 38]
    # Area of each half = 17.5 * 16.0 = 280.0 mm^2
    assert kept.area_mm2 == pytest.approx(280.0, abs=1e-4)
    assert removed.area_mm2 == pytest.approx(280.0, abs=1e-4)


def test_inner_layer_pour_anchored_by_multilayer_tht_pad_and_spanning_via() -> None:
    board = PCB_Document(name="FourLayer", copper_layers=4)
    board.set_board_outline([(0, 0), (40, 0), (40, 20), (0, 20)], auto_close=True)
    pour = board.create_pour(
        [(2, 2), (38, 2), (38, 18), (2, 18)],
        net_name="GND",
        layer=PCB_LayerId.INNER_1,
        clearance_mm=0.2,
        thermal_relief=False,
    )
    # Foreign track on INNER_1 splits pour into left and right
    board.create_track((20.0, 1.0), (20.0, 19.0), width=0.4, layer=PCB_LayerId.INNER_1, net_name="CLK")

    # Left half anchored by MULTI_LAYER THT component pad
    fp = LIB_Footprint(
        name="HDR_1",
        pads=[
            LIB_FootprintPad(
                pad_number="1", shape=PadShape.ROUND, pad_type=PadType.THT,
                x=0.0, y=0.0, width=1.8, height=1.8, drill_diameter=1.0,
                layer=int(PCB_LayerId.MULTI_LAYER),
            )
        ],
    )
    comp = board.place_component("J1", fp, x=10.0, y=10.0, layer=PCB_LayerId.TOP_LAYER)
    comp.pads[0].net_name = "GND"

    # Right half has a blind via ONLY between INNER_2 and BOTTOM (does NOT span INNER_1!)
    board.create_via(
        30.0, 10.0, diameter=0.8, drill_diameter=0.4, net_name="GND",
        start_layer=PCB_LayerId.INNER_2, end_layer=PCB_LayerId.BOTTOM_LAYER,
    )

    res = clip_pour(board, pour, remove_islands=True)
    assert len(res.kept_faces) == 1
    assert len(res.removed_islands) == 1
    assert comp.pads[0].uuid in res.kept_faces[0].anchor_uuids
    assert all(pt.x < 20.0 for pt in res.kept_faces[0].outer)

    # Now add a spanning via from TOP to BOTTOM on right half -> both halves stay!
    span_via = board.create_via(
        30.0, 14.0, diameter=0.8, drill_diameter=0.4, net_name="GND",
        start_layer=PCB_LayerId.TOP_LAYER, end_layer=PCB_LayerId.BOTTOM_LAYER,
    )
    res2 = clip_pour(board, pour, remove_islands=True)
    assert len(res2.kept_faces) == 2
    assert res2.removed_islands == []
    all_anchors = {u for f in res2.kept_faces for u in f.anchor_uuids}
    assert comp.pads[0].uuid in all_anchors
    assert span_via.uuid in all_anchors


def test_min_island_area_removes_small_connected_copper_sliver() -> None:
    board = PCB_Document(name="MinArea", copper_layers=2)
    board.set_board_outline([(0, 0), (30, 0), (30, 20), (0, 20)], auto_close=True)
    pour = board.create_pour(
        [(2, 2), (28, 2), (28, 18), (2, 18)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.2,
        thermal_relief=False,
    )
    # Slice off a tiny corner with a track, leaving a small piece (~2x16 = 32? make it smaller)
    # Track at x=4.5 width=0.6 + 2*0.2 = 1.0 -> left strip x in [2, 4.0] => 2*16 = 32 mm^2
    board.create_track((4.5, 1.0), (4.5, 19.0), width=0.6, layer=1, net_name="SIG")
    board.create_via(3.0, 10.0, diameter=0.6, drill_diameter=0.3, net_name="GND")
    board.create_via(15.0, 10.0, diameter=0.6, drill_diameter=0.3, net_name="GND")

    res = clip_pour(board, pour, remove_islands=True, min_island_area_mm2=50.0)
    assert len(res.kept_faces) == 1
    assert len(res.removed_islands) == 1
    assert res.removed_islands[0].connected_to_net is True
    assert res.removed_islands[0].removed_as_island is True
    assert res.removed_islands[0].area_mm2 == pytest.approx(32.0, abs=1e-4)


# ---------------------------------------------------------------------------
# 5. Interior Cutouts (Pad / Via / Hole / NPTH / Arc / Keepout) & Exact Area
# ---------------------------------------------------------------------------


def test_interior_foreign_pad_via_hole_npth_and_keepout_create_exact_holes() -> None:
    board = PCB_Document(name="HolesBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (60, 0), (60, 40), (0, 40)], auto_close=True)
    clr = 0.25
    pour = board.create_pour(
        [(2, 2), (58, 2), (58, 38), (2, 38)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=clr,
        thermal_relief=False,
    )
    # Anchor pour with same-net via
    board.create_via(5.0, 5.0, diameter=0.8, drill_diameter=0.4, net_name="GND")

    # 1. Interior foreign-net rectangular SMD pad (1.0 x 2.0 -> expanded 1.5 x 2.5 = 3.75 mm^2)
    pad = board.create_pad(
        PCB_PrimitivePad(
            pad_number="V1", shape=PadShape.RECT, pad_type=PadType.SMD,
            layer=1, x=15.0, y=15.0, width=1.0, height=2.0, net_name="VCC",
        )
    )
    # 2. Interior foreign-net via (d=0.8 -> r_exp = 0.4 + 0.25 = 0.65)
    via = board.create_via(25.0, 15.0, diameter=0.8, drill_diameter=0.4, net_name="SIG")
    # 3. Interior mounting hole (d=2.0 -> r_exp = 1.0 + 0.25 = 1.25)
    hole = board.create_hole(35.0, 15.0, diameter=2.0, plated=False)
    # 4. Interior NPTH pad (d=1.6 -> r_exp = 0.8 + 0.25 = 1.05)
    npth = board.create_pad(
        PCB_PrimitivePad(
            pad_number="M1", shape=PadShape.ROUND, pad_type=PadType.NPTH,
            layer=int(PCB_LayerId.MULTI_LAYER), x=15.0, y=28.0,
            width=1.6, height=1.6, drill_diameter=1.6,
        )
    )
    # 5. Interior KEEPOUT region (5 x 4 = 20.0 mm^2 exact, no bloat!)
    ko = board.create_region(
        [(42, 22), (47, 22), (47, 26), (42, 26)],
        region_type="KEEPOUT",
        layer=PCB_LayerId.KEEPOUT,
    )

    res = clip_pour(board, pour, remove_islands=True, arc_segments=16)
    assert len(res.kept_faces) == 1
    assert res.removed_islands == []

    face = res.kept_faces[0]
    assert len(face.holes) == 5
    assert _signed_area_p2d(face.outer) == pytest.approx(56.0 * 36.0, abs=1e-5)
    assert polygon_is_simple(face.outer)
    for h in face.holes:
        assert _signed_area_p2d(h) < 0.0  # CW interior hole
        assert polygon_is_simple(h)

    # Verify exact expected cutout area sum matches polygon expansion areas
    expected_cutout_area = sum(
        polygon_area(expand_primitive_to_polygon(prim, clr, arc_segments=16))
        for prim in (pad, via, hole, npth, ko)
    )
    expected_net_area = 56.0 * 36.0 - expected_cutout_area
    assert face.area_mm2 == pytest.approx(expected_net_area, abs=1e-4)

    # Also verify against analytical areas: rect=3.75, keepout=20.0, circles within 1.5%
    analytical_cutout = (
        (1.0 + 2 * clr) * (2.0 + 2 * clr)
        + math.pi * (0.4 + clr) ** 2
        + math.pi * (1.0 + clr) ** 2
        + math.pi * (0.8 + clr) ** 2
        + 20.0
    )
    assert face.area_mm2 == pytest.approx(56.0 * 36.0 - analytical_cutout, abs=0.25)


def test_foreign_net_arc_cuts_clean_interior_hole() -> None:
    board = PCB_Document(name="ArcCutBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 40), (0, 40)], auto_close=True)
    pour = board.create_pour(
        [(2, 2), (38, 2), (38, 38), (2, 38)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.2,
        thermal_relief=False,
    )
    board.create_via(5.0, 5.0, diameter=0.8, drill_diameter=0.4, net_name="GND")
    board.create_arc(
        center=(20.0, 20.0), radius=6.0, start_angle=0.0, end_angle=120.0,
        width=0.4, layer=1, net_name="SIG",
    )

    res = clip_pour(board, pour, remove_islands=True, arc_segments=16)
    assert len(res.kept_faces) == 1
    face = res.kept_faces[0]
    assert len(face.holes) == 1
    assert polygon_is_simple(face.holes[0])
    assert _signed_area_p2d(face.holes[0]) < 0.0
    # Arc length ~ (2*pi/3)*6 = 12.566, swept width = 0.4 + 0.4 = 0.8 -> area ~ 10.05 + caps (~0.5) ~ 10.6
    assert 36.0 * 36.0 - face.area_mm2 == pytest.approx(10.6, abs=0.8)


# ---------------------------------------------------------------------------
# 6. Board Outline Clipping Tests
# ---------------------------------------------------------------------------


def test_pour_clipped_to_board_outline_when_extending_outside() -> None:
    board = PCB_Document(name="OutlineClip", copper_layers=2)
    board.set_board_outline([(0, 0), (20, 0), (20, 20), (0, 20)], auto_close=True)
    # Pour extends beyond outline on right and top: [-5, 30] x [5, 25]
    # Intersection with [0, 20] x [0, 20] is [0, 20] x [5, 20] -> area = 300 mm^2
    pour = board.create_pour(
        [(-5, 5), (30, 5), (30, 25), (-5, 25)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.2,
        thermal_relief=False,
    )
    board.create_via(10.0, 10.0, diameter=0.8, drill_diameter=0.4, net_name="GND")

    res_clipped = clip_pour(board, pour, remove_islands=True, clip_to_outline=True)
    assert len(res_clipped.kept_faces) == 1
    face = res_clipped.kept_faces[0]
    assert face.area_mm2 == pytest.approx(300.0, abs=1e-5)
    for pt in face.outer:
        assert -1e-6 <= pt.x <= 20.0 + 1e-6
        assert 5.0 - 1e-6 <= pt.y <= 20.0 + 1e-6

    # With clip_to_outline=False, full unclipped area 35 * 20 = 700 mm^2 is kept
    res_unclipped = clip_pour(board, pour, remove_islands=True, clip_to_outline=False)
    assert len(res_unclipped.kept_faces) == 1
    assert res_unclipped.kept_faces[0].area_mm2 == pytest.approx(700.0, abs=1e-5)


def test_pour_completely_outside_board_outline_returns_empty_with_warning() -> None:
    board = PCB_Document(name="OutsideBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (10, 0), (10, 10), (0, 10)], auto_close=True)
    pour = board.create_pour(
        [(20, 20), (30, 20), (30, 30), (20, 30)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.2,
    )
    res = clip_pour(board, pour, clip_to_outline=True)
    assert res.kept_faces == []
    assert res.removed_islands == []
    assert res.thermal_spokes == []
    assert len(res.warnings) == 1


# ---------------------------------------------------------------------------
# 7. Collision-Aware Thermal Relief Spoke Tests
# ---------------------------------------------------------------------------


def test_thermal_relief_open_space_keeps_4_spokes_and_anchors_pour() -> None:
    board = PCB_Document(name="ThermalOpen", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    clr = 0.25
    pour = board.create_pour(
        [(2, 2), (38, 2), (38, 28), (2, 28)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=clr,
        thermal_relief=True,
    )
    gnd_pad = board.create_pad(
        PCB_PrimitivePad(
            pad_number="G1", shape=PadShape.RECT, pad_type=PadType.SMD,
            layer=1, x=20.0, y=15.0, width=1.6, height=1.2, rotation=45.0, net_name="GND",
        )
    )

    res = clip_pour(board, pour, remove_islands=True)
    assert res.warnings == []
    assert len(res.kept_faces) == 1
    assert res.removed_islands == []

    # Pad creates an authentic thermal moat hole in CopperFace.holes
    face = res.kept_faces[0]
    assert len(face.holes) == 1
    assert face.connected_to_net is True
    assert gnd_pad.uuid in face.anchor_uuids
    expected_moat_area = (1.6 + 2 * clr) * (1.2 + 2 * clr)
    assert polygon_area(face.holes[0]) == pytest.approx(expected_moat_area, abs=1e-5)

    # All 4 spokes rotated by 45 deg survive
    assert len(res.thermal_spokes) == 4
    assert all(s.kept for s in res.thermal_spokes)
    assert all(s.blocked_reason == "" for s in res.thermal_spokes)
    assert sorted(round(s.angle_deg, 3) for s in res.thermal_spokes) == [45.0, 135.0, 225.0, 315.0]


def test_thermal_relief_drops_only_blocked_spokes_and_warns_below_two() -> None:
    board = PCB_Document(name="ThermalBlocked", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    clr = 0.25
    pour = board.create_pour(
        [(2, 2), (38, 2), (38, 28), (2, 28)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=clr,
        thermal_relief=True,
    )
    # Same-net pad centered at (20, 15), width=2.0, height=2.0 -> edges at x=19..21, y=14..16
    # Moat edges at x=18.75..21.25, y=13.75..16.25; spoke tips at +/-1.30 -> (21.30,15), (18.70,15), (20,16.30), (20,13.70)
    gnd_pad = board.create_pad(
        PCB_PrimitivePad(
            pad_number="G1", shape=PadShape.RECT, pad_type=PadType.SMD,
            layer=1, x=20.0, y=15.0, width=2.0, height=2.0, net_name="GND",
        )
    )

    # Place ONE foreign-net vertical track blocking ONLY the +X (0 deg) spoke at x=21.35, width=0.2 (left edge 21.25)
    t_right = board.create_track((21.35, 13.0), (21.35, 17.0), width=0.2, layer=1, net_name="SIG1")
    res1 = clip_pour(board, pour, remove_islands=True)
    kept1 = [s for s in res1.thermal_spokes if s.kept]
    dropped1 = [s for s in res1.thermal_spokes if not s.kept]
    assert len(kept1) == 3
    assert len(dropped1) == 1
    assert dropped1[0].angle_deg == pytest.approx(0.0, abs=1e-6)
    assert "foreign_copper_clearance" in dropped1[0].blocked_reason
    assert res1.warnings == []

    # Verify zero foreign-net short: every kept spoke has >= clr - 1e-4 distance to t_right
    t_right_shape = ("capsule", t_right.start, t_right.end, t_right.width * 0.5)
    for s in kept1:
        spoke_shape = ("capsule", s.start, s.end, s.width_mm * 0.5)
        assert distance_between_shapes(spoke_shape, t_right_shape) >= clr - 1e-4

    # Block a SECOND spoke (+Y, 90 deg) with a foreign-net pad -> 2 spokes remain, still no warning
    p_top = board.create_pad(
        PCB_PrimitivePad(
            pad_number="F1", shape=PadShape.RECT, pad_type=PadType.SMD,
            layer=1, x=20.0, y=16.55, width=1.0, height=0.5, net_name="VCC",
        )
    )
    res2 = clip_pour(board, pour, remove_islands=True)
    kept2 = [s for s in res2.thermal_spokes if s.kept]
    dropped2 = [s for s in res2.thermal_spokes if not s.kept]
    assert len(kept2) == 2
    assert len(dropped2) == 2
    assert sorted(round(s.angle_deg, 1) for s in kept2) == [180.0, 270.0]
    assert res2.warnings == []

    # Block a THIRD spoke (-X, 180 deg) with a foreign track -> ONLY 1 spoke survives -> WARNING emitted!
    t_left = board.create_track((18.65, 13.0), (18.65, 17.0), width=0.2, layer=1, net_name="SIG2")
    res3 = clip_pour(board, pour, remove_islands=True)
    kept3 = [s for s in res3.thermal_spokes if s.kept]
    dropped3 = [s for s in res3.thermal_spokes if not s.kept]
    assert len(kept3) == 1
    assert kept3[0].angle_deg == pytest.approx(270.0, abs=1e-6)
    assert len(dropped3) == 3
    assert len(res3.warnings) == 1
    assert gnd_pad.uuid in res3.warnings[0]

    # Verify surviving spoke maintains full clearance to ALL foreign obstacles
    surviving_shape = ("capsule", kept3[0].start, kept3[0].end, kept3[0].width_mm * 0.5)
    for obs in (
        t_right_shape,
        pad_to_shape(p_top),
        ("capsule", t_left.start, t_left.end, t_left.width * 0.5),
    ):
        assert distance_between_shapes(surviving_shape, obs) >= clr - 1e-4

    # Block the FOURTH spoke (-Y, 270 deg) with a KEEPOUT -> 0 spokes survive -> pour becomes dead island!
    board.create_region(
        [(19.0, 13.0), (21.0, 13.0), (21.0, 13.75), (19.0, 13.75)],
        region_type="KEEPOUT",
        layer=PCB_LayerId.KEEPOUT,
    )
    res4 = clip_pour(board, pour, remove_islands=True)
    assert all(not s.kept for s in res4.thermal_spokes)
    assert len(res4.warnings) == 1
    assert res4.kept_faces == []
    assert len(res4.removed_islands) == 1


def test_thermal_relief_round_and_oval_pads_and_bottom_component_rotation() -> None:
    board = PCB_Document(name="ThermalShapes", copper_layers=2)
    board.set_board_outline([(0, 0), (50, 0), (50, 40), (0, 40)], auto_close=True)
    pour_top = board.create_pour(
        [(2, 2), (48, 2), (48, 38), (2, 38)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.2,
        thermal_relief=True,
    )
    p_round = board.create_pad(
        PCB_PrimitivePad(
            pad_number="R1", shape=PadShape.ROUND, pad_type=PadType.SMD,
            layer=1, x=15.0, y=20.0, width=1.6, height=1.6, net_name="GND",
        )
    )
    p_oval = board.create_pad(
        PCB_PrimitivePad(
            pad_number="O1", shape=PadShape.OVAL, pad_type=PadType.SMD,
            layer=1, x=30.0, y=20.0, width=2.4, height=1.2, rotation=30.0, net_name="GND",
        )
    )

    res_top = clip_pour(board, pour_top, remove_islands=True)
    assert res_top.warnings == []
    assert len(res_top.kept_faces) == 1
    assert len(res_top.kept_faces[0].holes) == 2
    assert len(res_top.thermal_spokes) == 8
    assert all(s.kept for s in res_top.thermal_spokes)
    assert set(res_top.kept_faces[0].anchor_uuids) == {p_round.uuid, p_oval.uuid}

    # Bottom layer pour with mirrored rotated component pad
    pour_bot = board.create_pour(
        [(2, 2), (48, 2), (48, 38), (2, 38)],
        net_name="GND",
        layer=PCB_LayerId.BOTTOM_LAYER,
        clearance_mm=0.2,
        thermal_relief=True,
    )
    fp = LIB_Footprint(
        name="SMD1",
        pads=[
            LIB_FootprintPad(
                pad_number="1", shape=PadShape.RECT, pad_type=PadType.SMD,
                x=2.0, y=0.0, width=1.4, height=1.0, rotation=15.0, layer=1,
            )
        ],
    )
    comp = board.place_component("C1", fp, x=25.0, y=20.0, rotation=90.0, layer=PCB_LayerId.BOTTOM_LAYER)
    comp.pads[0].net_name = "GND"

    res_bot = clip_pour(board, pour_bot, remove_islands=True)
    assert res_bot.warnings == []
    assert len(res_bot.kept_faces) == 1
    assert len(res_bot.thermal_spokes) == 4
    assert all(s.kept for s in res_bot.thermal_spokes)
    # Bottom layer world_pad_rotation = comp.rotation - pad.rotation = 90 - 15 = 75 deg
    assert sorted(round(s.angle_deg, 2) for s in res_bot.thermal_spokes) == [75.0, 165.0, 255.0, 345.0]


# ---------------------------------------------------------------------------
# 8. Adversarial & Edge-Case Tests
# ---------------------------------------------------------------------------


def test_full_360_degree_foreign_arc_creates_isolated_inner_island() -> None:
    board = PCB_Document(name="RingArcBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 40), (0, 40)], auto_close=True)
    pour = board.create_pour(
        [(2, 2), (38, 2), (38, 38), (2, 38)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.2,
        thermal_relief=False,
    )
    board.create_via(5.0, 5.0, diameter=0.8, drill_diameter=0.4, net_name="GND")
    # 360-degree foreign ring centered at (20, 20), r=5, width=0.4 -> encloses inner copper disk r~4.6
    board.create_arc(
        center=(20.0, 20.0), radius=5.0, start_angle=0.0, end_angle=360.0,
        width=0.4, layer=1, net_name="RING",
    )

    res = clip_pour(board, pour, remove_islands=True, arc_segments=16)
    assert len(res.kept_faces) == 1
    assert len(res.removed_islands) == 1
    outer_face = res.kept_faces[0]
    inner_island = res.removed_islands[0]
    assert len(outer_face.holes) == 1
    assert polygon_is_simple(outer_face.outer)
    assert polygon_is_simple(outer_face.holes[0])
    assert polygon_is_simple(inner_island.outer)
    # Inner disk radius ~ 5.0 - (0.2 + 0.2) = 4.6 -> area ~ pi * 4.6^2 = 66.5 mm^2
    assert inner_island.area_mm2 == pytest.approx(math.pi * 4.6 ** 2, rel=0.06)
    assert inner_island.connected_to_net is False
    assert inner_island.removed_as_island is True


def test_via_inside_keepout_hole_does_not_anchor_surrounding_pour_and_cutout_region() -> None:
    board = PCB_Document(name="HoleAnchorBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    pour = board.create_pour(
        [(2, 2), (38, 2), (38, 28), (2, 28)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.2,
        thermal_relief=False,
    )
    # Large KEEPOUT hole in center, with a GND via stranded inside the hole (not touching pour copper!)
    board.create_region(
        [(15, 10), (25, 10), (25, 20), (15, 20)],
        region_type="KEEPOUT",
        layer=PCB_LayerId.KEEPOUT,
    )
    board.create_via(20.0, 15.0, diameter=0.8, drill_diameter=0.4, net_name="GND")
    # Also add a CUTOUT region on BOARD_OUTLINE layer
    board.create_region(
        [(28, 10), (34, 10), (34, 16), (28, 16)],
        region_type="CUTOUT",
        layer=PCB_LayerId.BOARD_OUTLINE,
    )

    res_no_anchor = clip_pour(board, pour, remove_islands=True)
    # Via inside keepout must NOT anchor the surrounding face!
    assert res_no_anchor.kept_faces == []
    assert len(res_no_anchor.removed_islands) == 1
    assert len(res_no_anchor.removed_islands[0].holes) == 2
    assert res_no_anchor.removed_islands[0].connected_to_net is False

    # Add a real GND track touching the pour copper -> now pour is anchored with both holes preserved!
    trk = board.create_track((4.0, 4.0), (8.0, 4.0), width=0.4, layer=1, net_name="GND")
    res_anchored = clip_pour(board, pour, remove_islands=True)
    assert len(res_anchored.kept_faces) == 1
    assert res_anchored.removed_islands == []
    assert trk.uuid in res_anchored.kept_faces[0].anchor_uuids
    assert len(res_anchored.kept_faces[0].holes) == 2
    # Area = 36*26 - 10*10 - 6*6 = 936 - 100 - 36 = 800
    assert res_anchored.kept_faces[0].area_mm2 == pytest.approx(800.0, abs=1e-4)


def test_concave_l_outline_and_overlapping_multi_primitive_cluster() -> None:
    board = PCB_Document(name="ConcaveComplex", copper_layers=2)
    # L-shaped board outline: [0, 30]x[0, 15] union [0, 15]x[15, 30] -> area = 675
    board.set_board_outline(
        [(0, 0), (30, 0), (30, 15), (15, 15), (15, 30), (0, 30)],
        auto_close=True,
    )
    # Rectangular pour covering [0, 30]x[0, 30] -> clipped to L-shape
    pour = board.create_pour(
        [(0, 0), (30, 0), (30, 30), (0, 30)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.25,
        thermal_relief=False,
    )
    board.create_via(3.0, 3.0, diameter=0.8, drill_diameter=0.4, net_name="GND")
    # Overlapping cluster inside lower arm: 2 close foreign vias + diagonal track + rotated pad
    board.create_via(20.0, 7.0, diameter=1.0, drill_diameter=0.5, net_name="SIG")
    board.create_via(20.8, 7.5, diameter=1.0, drill_diameter=0.5, net_name="SIG")
    board.create_track((18.5, 5.5), (23.0, 9.5), width=0.5, layer=1, net_name="SIG")
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="P1", shape=PadShape.RECT, pad_type=PadType.SMD,
            layer=1, x=22.5, y=9.0, width=1.6, height=1.0, rotation=35.0, net_name="VCC",
        )
    )

    res = clip_pour(board, pour, remove_islands=True, clip_to_outline=True, arc_segments=16)
    assert len(res.kept_faces) == 1
    face = res.kept_faces[0]
    assert polygon_is_simple(face.outer)
    # All 4 overlapping obstacles merged cleanly into 1 interior hole
    assert len(face.holes) == 1
    assert polygon_is_simple(face.holes[0])
    assert _signed_area_p2d(face.holes[0]) < 0.0
    assert 650.0 < face.area_mm2 < 670.0


def test_thermal_pad_outside_pour_ignored_and_spoke_into_removed_sliver_dropped() -> None:
    board = PCB_Document(name="ThermalEdge", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 20), (0, 20)], auto_close=True)
    pour = board.create_pour(
        [(5, 5), (35, 5), (35, 15), (5, 15)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.2,
        thermal_relief=True,
    )
    # Same-net pad completely outside pour -> must NOT generate thermal spokes or warnings
    outside_pad = board.create_pad(
        PCB_PrimitivePad(
            pad_number="OUT1", shape=PadShape.RECT, pad_type=PadType.SMD,
            layer=1, x=2.0, y=10.0, width=1.0, height=1.0, net_name="GND",
        )
    )
    # Same-net pad inside pour near left edge at (6.0, 10.0), width=1.6, height=1.6
    # Left spoke tip at x = 6.0 - (0.8 + 0.2 + 0.05) = 4.95 -> outside pour (pour starts at x=5.0)!
    edge_pad = board.create_pad(
        PCB_PrimitivePad(
            pad_number="IN1", shape=PadShape.RECT, pad_type=PadType.SMD,
            layer=1, x=6.0, y=10.0, width=1.6, height=1.6, net_name="GND",
        )
    )

    res = clip_pour(board, pour, remove_islands=True)
    assert all(s.pad_uuid != outside_pad.uuid for s in res.thermal_spokes)
    pad_spokes = [s for s in res.thermal_spokes if s.pad_uuid == edge_pad.uuid]
    assert len(pad_spokes) == 4
    kept_spokes = [s for s in pad_spokes if s.kept]
    dropped_spokes = [s for s in pad_spokes if not s.kept]
    assert len(kept_spokes) == 3
    assert len(dropped_spokes) == 1
    assert dropped_spokes[0].angle_deg == pytest.approx(180.0, abs=1e-6)
    assert dropped_spokes[0].blocked_reason == "tip_not_in_pour_copper"
    assert res.warnings == []

    # Now set min_island_area_mm2 larger than the whole pour -> face removed, spokes dropped, warning emitted!
    res_removed = clip_pour(board, pour, remove_islands=True, min_island_area_mm2=1000.0)
    assert res_removed.kept_faces == []
    assert len(res_removed.removed_islands) == 1
    assert all(not s.kept for s in res_removed.thermal_spokes)
    assert any(s.blocked_reason == "target_face_removed_as_island" for s in res_removed.thermal_spokes)
    assert len(res_removed.warnings) == 1
