"""Comprehensive tests for PCB auto-placement and multi-layer 3D grid A* auto-routing."""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError as PydanticValidationError

from jlceda.core.errors import ValidationError
from jlceda.lib.models import LIB_Footprint, LIB_FootprintPad, PadShape, PadType
from jlceda.pcb.autoroute import (
    AutoPlaceConfig,
    AutoPlaceReport,
    AutoRouteConfig,
    AutoRouteReport,
    auto_place_components,
    auto_route_board,
)
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.drc import DrcRules, PCB_DRC
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.primitives import PCB_PrimitiveComponent, PCB_PrimitiveLine, PCB_PrimitiveVia


def _make_2pin_smd_footprint(name: str = "R0805", pitch: float = 2.0) -> LIB_Footprint:
    half = pitch * 0.5
    return LIB_Footprint(
        name=name,
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=-half,
                y=0.0,
                width=0.9,
                height=1.2,
                layer=int(PCB_LayerId.TOP_LAYER),
            ),
            LIB_FootprintPad(
                pad_number="2",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=half,
                y=0.0,
                width=0.9,
                height=1.2,
                layer=int(PCB_LayerId.TOP_LAYER),
            ),
        ],
    )


def _make_header_smd_footprint(pin_count: int = 4, pitch: float = 2.54) -> LIB_Footprint:
    pads: list[LIB_FootprintPad] = []
    offset = 0.5 * (pin_count - 1) * pitch
    for i in range(pin_count):
        pads.append(
            LIB_FootprintPad(
                pad_number=str(i + 1),
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=0.0,
                y=i * pitch - offset,
                width=1.2,
                height=1.0,
                layer=int(PCB_LayerId.TOP_LAYER),
            )
        )
    return LIB_Footprint(name=f"HDR_SMD_{pin_count}", pads=pads)


def _make_tht_2pin_footprint(name: str = "HDR_THT_2", pitch: float = 2.54) -> LIB_Footprint:
    half = pitch * 0.5
    return LIB_Footprint(
        name=name,
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.ROUND,
                pad_type=PadType.THT,
                x=-half,
                y=0.0,
                width=1.6,
                height=1.6,
                drill_diameter=0.8,
                layer=int(PCB_LayerId.MULTI_LAYER),
            ),
            LIB_FootprintPad(
                pad_number="2",
                shape=PadShape.ROUND,
                pad_type=PadType.THT,
                x=half,
                y=0.0,
                width=1.6,
                height=1.6,
                drill_diameter=0.8,
                layer=int(PCB_LayerId.MULTI_LAYER),
            ),
        ],
    )


def _rect_board(width: float, height: float, copper_layers: int = 2) -> PCB_Document:
    board = PCB_Document(name="TestBoard", copper_layers=copper_layers)
    board.set_board_outline(
        [(0.0, 0.0), (width, 0.0), (width, height), (0.0, height)],
        auto_close=True,
    )
    return board


def _assign_pad_net(comp: PCB_PrimitiveComponent, pad_number: str, net_name: str) -> None:
    comp.get_pad(pad_number).net_name = net_name


# ---------------------------------------------------------------------------
# DTO Validation Tests
# ---------------------------------------------------------------------------


def test_dto_strict_validation() -> None:
    p_cfg = AutoPlaceConfig()
    assert p_cfg.grid_mm == 0.5
    assert p_cfg.edge_margin_mm == 2.0
    assert p_cfg.component_gap_mm == 1.0
    assert p_cfg.iterations == 40
    assert p_cfg.respect_locked is True
    assert p_cfg.seed == 42

    with pytest.raises(PydanticValidationError):
        AutoPlaceConfig(unknown_field=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        AutoPlaceConfig(grid_mm=0.0)
    with pytest.raises(ValidationError):
        AutoPlaceConfig(iterations=True)  # type: ignore[arg-type]

    r_cfg = AutoRouteConfig()
    assert r_cfg.grid_mm == 0.25
    assert r_cfg.trace_width_mm == 0.20
    assert r_cfg.clearance_mm == 0.20
    assert r_cfg.via_diameter_mm == 0.50
    assert r_cfg.via_drill_mm == 0.25
    assert r_cfg.via_cost == 8.0
    assert r_cfg.bend_cost == 0.5
    assert r_cfg.allow_diagonal is True
    assert r_cfg.max_ripup_passes == 3
    assert r_cfg.max_expansions_per_net == 40000
    assert r_cfg.edge_clearance_mm == 0.40

    with pytest.raises(PydanticValidationError):
        AutoRouteConfig(extra_opt=True)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        AutoRouteConfig(via_diameter_mm=0.30, via_drill_mm=0.35)
    with pytest.raises(ValidationError):
        AutoRouteConfig(max_expansions_per_net=0)


# ---------------------------------------------------------------------------
# Auto-Placement Tests
# ---------------------------------------------------------------------------


def test_auto_place_missing_outline_raises_validation_error() -> None:
    board = PCB_Document(name="NoOutline")
    fp = _make_2pin_smd_footprint()
    board.place_component("R1", fp, 5.0, 5.0)
    with pytest.raises(ValidationError, match="outline"):
        auto_place_components(board)


def test_auto_place_legalizes_overlaps_reduces_hpwl_and_respects_locked() -> None:
    board = _rect_board(50.0, 40.0)
    fp = _make_2pin_smd_footprint("R0805", pitch=2.0)

    # Place locked anchor at (10, 20), plus overlapping/scattered connected components
    r1 = board.place_component("R1", fp, 10.0, 20.0)
    r1.locked = True

    # R2 and R3 overlap each other far away at (44, 35); R4 and R5 overlap at (44, 5)
    r2 = board.place_component("R2", fp, 44.0, 35.0)
    r3 = board.place_component("R3", fp, 44.0, 35.0)
    r4 = board.place_component("R4", fp, 44.0, 5.0)
    r5 = board.place_component("R5", fp, 44.2, 5.1)
    # R6 starts outside board outline
    r6 = board.place_component("R6", fp, 60.0, 20.0)

    # Connect them into a chain anchored at locked R1 so HPWL is very high initially
    _assign_pad_net(r1, "2", "NET_12")
    _assign_pad_net(r2, "1", "NET_12")
    _assign_pad_net(r2, "2", "NET_23")
    _assign_pad_net(r3, "1", "NET_23")
    _assign_pad_net(r3, "2", "NET_34")
    _assign_pad_net(r4, "1", "NET_34")
    _assign_pad_net(r4, "2", "NET_45")
    _assign_pad_net(r5, "1", "NET_45")
    _assign_pad_net(r5, "2", "NET_56")
    _assign_pad_net(r6, "1", "NET_56")

    cfg = AutoPlaceConfig(
        grid_mm=0.5,
        edge_margin_mm=2.0,
        component_gap_mm=1.0,
        iterations=50,
        respect_locked=True,
        seed=42,
    )
    report = auto_place_components(board, cfg)
    assert isinstance(report, AutoPlaceReport)
    assert report.components_locked == 1
    assert report.components_moved == 5
    assert report.overlapping_pairs == 0
    assert report.hpwl_after_mm < report.hpwl_before_mm

    # Locked component did not move
    assert r1.x == pytest.approx(10.0)
    assert r1.y == pytest.approx(20.0)

    # All movable components are grid-aligned and inside outline with edge_margin_mm
    for comp in (r2, r3, r4, r5, r6):
        assert abs(comp.x / cfg.grid_mm - round(comp.x / cfg.grid_mm)) < 1e-6
        assert abs(comp.y / cfg.grid_mm - round(comp.y / cfg.grid_mm)) < 1e-6
        for pad in comp.pads:
            wpos = comp.world_pad_position(pad.pad_number)
            assert wpos.x - pad.width * 0.5 >= cfg.edge_margin_mm - 1e-6
            assert wpos.x + pad.width * 0.5 <= 50.0 - cfg.edge_margin_mm + 1e-6
            assert wpos.y - pad.height * 0.5 >= cfg.edge_margin_mm - 1e-6
            assert wpos.y + pad.height * 0.5 <= 40.0 - cfg.edge_margin_mm + 1e-6


def test_auto_place_deterministic_seed_and_respect_locked_false() -> None:
    def _build() -> PCB_Document:
        b = _rect_board(30.0, 25.0)
        fp = _make_2pin_smd_footprint()
        c1 = b.place_component("R1", fp, 15.0, 12.5)
        c2 = b.place_component("R2", fp, 15.0, 12.5)
        c3 = b.place_component("R3", fp, 25.0, 20.0)
        _assign_pad_net(c1, "1", "N1")
        _assign_pad_net(c2, "1", "N1")
        _assign_pad_net(c2, "2", "N2")
        _assign_pad_net(c3, "1", "N2")
        return b

    b1 = _build()
    b2 = _build()
    rep1 = auto_place_components(b1, AutoPlaceConfig(seed=123))
    rep2 = auto_place_components(b2, AutoPlaceConfig(seed=123))
    assert rep1 == rep2
    for des in ("R1", "R2", "R3"):
        p1 = next(c for c in b1.list_primitives(kind="component") if c.designator == des)
        p2 = next(c for c in b2.list_primitives(kind="component") if c.designator == des)
        assert p1.x == pytest.approx(p2.x)
        assert p1.y == pytest.approx(p2.y)

    # Test respect_locked=False can relocate a locked component that overlaps another
    b3 = _rect_board(30.0, 25.0)
    fp = _make_2pin_smd_footprint()
    a = b3.place_component("R1", fp, 15.0, 12.5)
    b_comp = b3.place_component("R2", fp, 15.0, 12.5)
    a.locked = True
    b_comp.locked = True
    rep3 = auto_place_components(b3, AutoPlaceConfig(respect_locked=False))
    assert rep3.components_locked == 0
    assert rep3.overlapping_pairs == 0
    assert a.locked is True
    assert b_comp.locked is True


# ---------------------------------------------------------------------------
# Auto-Routing Tests
# ---------------------------------------------------------------------------


def test_auto_route_missing_outline_raises_validation_error() -> None:
    board = PCB_Document(name="NoOutline")
    fp = _make_2pin_smd_footprint()
    r1 = board.place_component("R1", fp, 5.0, 5.0)
    r2 = board.place_component("R2", fp, 15.0, 5.0)
    _assign_pad_net(r1, "1", "SIG")
    _assign_pad_net(r2, "1", "SIG")
    with pytest.raises(ValidationError, match="outline"):
        auto_route_board(board)


def test_auto_route_2net_crossing_uses_via_and_passes_drc() -> None:
    """Two crossing SMD airwires on TopLayer require via + BottomLayer crossover."""
    board = _rect_board(30.0, 20.0, copper_layers=2)
    hdr = _make_header_smd_footprint(pin_count=2, pitch=6.0)

    j1 = board.place_component("J1", hdr, 5.0, 10.0)
    j2 = board.place_component("J2", hdr, 25.0, 10.0)

    # Crossed nets: J1.1 (y=7) -> J2.2 (y=13) and J1.2 (y=13) -> J2.1 (y=7)
    _assign_pad_net(j1, "1", "NET_A")
    _assign_pad_net(j2, "2", "NET_A")
    _assign_pad_net(j1, "2", "NET_B")
    _assign_pad_net(j2, "1", "NET_B")

    assert len(board.compute_ratsnest()) == 2
    report = auto_route_board(board)
    assert isinstance(report, AutoRouteReport)
    assert report.nets_attempted == 2
    assert report.nets_routed == 2
    assert report.failed_nets == []
    assert report.remaining_airwires == 0
    assert report.tracks_created >= 2
    assert report.vias_created >= 2
    assert report.total_length_mm > 0.0
    assert board.compute_ratsnest() == []

    # Verify BottomLayer tracks and vias were genuinely created
    bottom_tracks = [
        p
        for p in board.list_primitives(kind="line", layer=int(PCB_LayerId.BOTTOM_LAYER))
        if isinstance(p, PCB_PrimitiveLine)
    ]
    vias = [p for p in board.list_primitives(kind="via") if isinstance(p, PCB_PrimitiveVia)]
    assert len(bottom_tracks) >= 1
    assert len(vias) >= 2

    drc = PCB_DRC().check(board)
    assert drc.passed is True, f"DRC failed: {[v.message for v in drc.violations]}"
    assert drc.error_count == 0


def test_auto_route_4net_crossing_bus_passes_drc() -> None:
    """Four crossing SMD nets on a 2-layer board must route 100% with 0 DRC errors."""
    board = _rect_board(40.0, 28.0, copper_layers=2)
    hdr = _make_header_smd_footprint(pin_count=4, pitch=4.0)

    j1 = board.place_component("J1", hdr, 6.0, 14.0)
    j2 = board.place_component("J2", hdr, 34.0, 14.0)

    # Full reversal: 1->4, 2->3, 3->2, 4->1 (all 4 nets cross pairwise!)
    for idx in range(4):
        net_name = f"BUS_{idx}"
        _assign_pad_net(j1, str(idx + 1), net_name)
        _assign_pad_net(j2, str(4 - idx), net_name)

    assert len(board.compute_ratsnest()) == 4
    report = auto_route_board(board)
    assert report.nets_attempted == 4
    assert report.nets_routed == 4
    assert report.failed_nets == []
    assert report.remaining_airwires == 0
    assert report.vias_created >= 2
    assert board.compute_ratsnest() == []

    drc = PCB_DRC().check(board)
    assert drc.passed is True, f"DRC failed: {[v.message for v in drc.violations]}"
    assert drc.error_count == 0


def test_auto_route_avoids_keepout_cutout_and_mounting_hole_zero_drc() -> None:
    """Router must detour around KEEPOUT region, CUTOUT, and mounting PCB_PrimitiveHole."""
    board = _rect_board(45.0, 25.0, copper_layers=2)
    fp = _make_2pin_smd_footprint("R0805", pitch=2.0)

    r1 = board.place_component("R1", fp, 5.0, 12.5)
    r2 = board.place_component("R2", fp, 40.0, 12.5)

    _assign_pad_net(r1, "2", "SIG_1")
    _assign_pad_net(r2, "1", "SIG_1")
    _assign_pad_net(r1, "1", "SIG_2")
    _assign_pad_net(r2, "2", "SIG_2")

    # Place a KEEPOUT block right across the direct horizontal path (x=13..19, y=8..17)
    board.create_region(
        [(13.0, 8.0), (19.0, 8.0), (19.0, 17.0), (13.0, 17.0)],
        region_type="KEEPOUT",
        layer=int(PCB_LayerId.KEEPOUT),
    )

    # Place a 3.2 mm mounting hole right on the centerline at (27, 12.5)
    board.create_hole(x=27.0, y=12.5, diameter=3.2, plated=False)

    report = auto_route_board(board)
    assert report.nets_attempted == 2
    assert report.nets_routed == 2
    assert report.failed_nets == []
    assert report.remaining_airwires == 0

    # Check default DRC AND strict DRC matching AutoRouteConfig clearance
    drc_default = PCB_DRC().check(board)
    assert drc_default.passed is True, f"DRC failed: {[v.message for v in drc_default.violations]}"
    assert drc_default.error_count == 0

    drc_strict = PCB_DRC().check(
        board,
        rules=DrcRules(
            min_clearance_mm=0.20,
            min_track_width_mm=0.20,
            min_board_edge_clearance_mm=0.40,
            min_hole_to_hole_mm=0.25,
        ),
    )
    assert drc_strict.passed is True, f"Strict DRC failed: {[v.message for v in drc_strict.violations]}"
    assert drc_strict.error_count == 0


def test_auto_route_unroutable_boxed_in_pad_recorded_in_failed_nets() -> None:
    """A pad completely enclosed by KEEPOUT walls must fail cleanly without crashing."""
    board = _rect_board(30.0, 20.0, copper_layers=2)
    fp = _make_2pin_smd_footprint("R0805", pitch=2.0)

    r1 = board.place_component("R1", fp, 6.0, 10.0)
    r2 = board.place_component("R2", fp, 24.0, 10.0)

    # R1.1 is boxed in; R1.2 -> R2.2 is cleanly routable
    _assign_pad_net(r1, "1", "TRAPPED")
    _assign_pad_net(r2, "1", "TRAPPED")
    _assign_pad_net(r1, "2", "FREE_NET")
    _assign_pad_net(r2, "2", "FREE_NET")

    # Box in R1.1 (centered at x=5.0, y=10.0) with 4 KEEPOUT walls on all copper layers
    board.create_region([(3.2, 8.2), (6.0, 8.2), (6.0, 8.8), (3.2, 8.8)], region_type="KEEPOUT")
    board.create_region([(3.2, 11.2), (6.0, 11.2), (6.0, 11.8), (3.2, 11.8)], region_type="KEEPOUT")
    board.create_region([(3.2, 8.2), (3.8, 8.2), (3.8, 11.8), (3.2, 11.8)], region_type="KEEPOUT")
    board.create_region([(5.7, 8.2), (6.2, 8.2), (6.2, 11.8), (5.7, 11.8)], region_type="KEEPOUT")

    report = auto_route_board(board)
    assert report.nets_attempted == 2
    assert report.nets_routed == 1
    assert report.failed_nets == ["TRAPPED"]
    assert report.remaining_airwires == 1
    assert board.compute_ratsnest(net_name="FREE_NET") == []
    assert len(board.compute_ratsnest(net_name="TRAPPED")) == 1
    assert any("TRAPPED" in w for w in report.warnings)

    # Aside from DRC007 (expected unrouted TRAPPED net), there must be zero clearance/keepout/edge errors
    drc_no_unrouted = PCB_DRC().check(board, rules=DrcRules(check_unrouted=False))
    assert drc_no_unrouted.passed is True, (
        f"Unexpected DRC errors: {[v.message for v in drc_no_unrouted.violations]}"
    )


def test_auto_route_tht_multilayer_offgrid_multipin_and_partial_nets() -> None:
    """Verify THT MULTI_LAYER pads, off-grid coordinates, 3-pin net, and nets= filter."""
    board = _rect_board(35.0, 25.0, copper_layers=2)
    tht = _make_tht_2pin_footprint("J_THT", pitch=2.54)
    smd = _make_2pin_smd_footprint("R0805", pitch=2.0)

    # Off-grid placement coordinates
    j1 = board.place_component("J1", tht, 6.13, 12.37)
    r1 = board.place_component("R1", smd, 17.61, 18.29)
    r2 = board.place_component("R2", smd, 28.42, 8.17)

    # 3-pin net VCC spanning THT + 2 SMD pads; 2-pin net GND
    _assign_pad_net(j1, "1", "VCC")
    _assign_pad_net(r1, "1", "VCC")
    _assign_pad_net(r2, "1", "VCC")

    _assign_pad_net(j1, "2", "GND")
    _assign_pad_net(r2, "2", "GND")

    # First route ONLY VCC using nets=["VCC"]
    rep_partial = auto_route_board(board, nets=["VCC"])
    assert rep_partial.nets_attempted == 1
    assert rep_partial.nets_routed == 1
    assert rep_partial.failed_nets == []
    assert board.compute_ratsnest(net_name="VCC") == []
    assert len(board.compute_ratsnest(net_name="GND")) == 1
    assert rep_partial.remaining_airwires == 1

    # Now route remaining net(s)
    rep_rest = auto_route_board(board)
    assert rep_rest.nets_attempted == 1
    assert rep_rest.nets_routed == 1
    assert rep_rest.remaining_airwires == 0
    assert board.compute_ratsnest() == []

    drc = PCB_DRC().check(board)
    assert drc.passed is True, f"DRC failed: {[v.message for v in drc.violations]}"
    assert drc.error_count == 0


def test_auto_route_ripup_and_reroute_resolves_blocking_net() -> None:
    """Prove rip-up-and-reroute resolves a deadlock that fails when max_ripup_passes=0."""

    def _build_deadlock_board() -> PCB_Document:
        board = _rect_board(30.0, 20.0, copper_layers=2)
        pad_fp = LIB_Footprint(
            name="SINGLE_PAD",
            pads=[
                LIB_FootprintPad(
                    pad_number="1",
                    shape=PadShape.RECT,
                    pad_type=PadType.SMD,
                    x=0.0,
                    y=0.0,
                    width=0.7,
                    height=0.7,
                    layer=int(PCB_LayerId.TOP_LAYER),
                )
            ],
        )

        # Block entire BottomLayer so routing is strictly single-layer on TopLayer
        board.create_region(
            [(0.5, 0.5), (29.5, 0.5), (29.5, 19.5), (0.5, 19.5)],
            region_type="KEEPOUT",
            layer=int(PCB_LayerId.BOTTOM_LAYER),
        )

        # TopLayer keepouts leave:
        #   - One single-lane corridor along y=10.0 (y=9.55..10.45, width 0.90 mm -> fits 1 trace)
        #   - Two narrow chimneys at x=10.2..11.8 and x=18.2..19.8 up to SHORT_NET pads (y=11.8)
        #     and continuing to a longer upper bridge at y=15.0..17.0 (x=10.2..19.8).
        # Bottom half wall (y=0.5..9.55)
        board.create_region(
            [(0.5, 0.5), (29.5, 0.5), (29.5, 9.55), (0.5, 9.55)],
            region_type="KEEPOUT",
            layer=int(PCB_LayerId.TOP_LAYER),
        )
        # Upper-left wall blocking LONG_NET from reaching upper bridge directly
        board.create_region(
            [(0.5, 10.45), (10.2, 10.45), (10.2, 19.5), (0.5, 19.5)],
            region_type="KEEPOUT",
            layer=int(PCB_LayerId.TOP_LAYER),
        )
        # Upper-right wall
        board.create_region(
            [(19.8, 10.45), (29.5, 10.45), (29.5, 19.5), (19.8, 19.5)],
            region_type="KEEPOUT",
            layer=int(PCB_LayerId.TOP_LAYER),
        )
        # Central island between chimneys (x=11.8..18.2, y=10.45..15.0)
        board.create_region(
            [(11.8, 10.45), (18.2, 10.45), (18.2, 15.0), (11.8, 15.0)],
            region_type="KEEPOUT",
            layer=int(PCB_LayerId.TOP_LAYER),
        )
        # Top cap above upper bridge (y=17.0..19.5)
        board.create_region(
            [(10.2, 17.0), (19.8, 17.0), (19.8, 19.5), (10.2, 19.5)],
            region_type="KEEPOUT",
            layer=int(PCB_LayerId.TOP_LAYER),
        )

        # SHORT_NET (length 8 mm): pads inside chimneys at (11.0, 11.8) and (19.0, 11.8).
        # Going down via y=10.0 is shorter than going up via y=16.0, so it hogs y=10.0 first!
        s1 = board.place_component("S1", pad_fp, 11.0, 11.8)
        s2 = board.place_component("S2", pad_fp, 19.0, 11.8)
        _assign_pad_net(s1, "1", "SHORT_NET")
        _assign_pad_net(s2, "1", "SHORT_NET")

        # LONG_NET (length 18 mm): pads at (6.0, 10.0) and (24.0, 10.0).
        # Can ONLY cross x=10.2..19.8 through the single-lane y=10.0 corridor because
        # S1/S2 pads block the chimneys above y=10.45.
        l1 = board.place_component("L1", pad_fp, 6.0, 10.0)
        l2 = board.place_component("L2", pad_fp, 24.0, 10.0)
        _assign_pad_net(l1, "1", "LONG_NET")
        _assign_pad_net(l2, "1", "LONG_NET")
        return board

    # Without rip-up, SHORT_NET hogs y=10.0 and LONG_NET fails
    board_no_ripup = _build_deadlock_board()
    rep0 = auto_route_board(board_no_ripup, AutoRouteConfig(max_ripup_passes=0))
    assert rep0.nets_attempted == 2
    assert rep0.nets_routed == 1
    assert rep0.failed_nets == ["LONG_NET"]

    # With rip-up enabled, router rips SHORT_NET, routes LONG_NET through y=10.0,
    # and re-routes SHORT_NET over the upper bridge at y=16.0!
    board_ripup = _build_deadlock_board()
    rep3 = auto_route_board(board_ripup, AutoRouteConfig(max_ripup_passes=3))
    assert rep3.nets_attempted == 2
    assert rep3.nets_routed == 2
    assert rep3.failed_nets == []
    assert rep3.remaining_airwires == 0

    drc = PCB_DRC().check(board_ripup)
    assert drc.passed is True, f"DRC failed: {[v.message for v in drc.violations]}"
    assert drc.error_count == 0


def test_auto_route_4layer_bottom_component_cutout_and_orthogonal_mode() -> None:
    """Verify 4-layer stackup, flipped bottom-layer component, CUTOUT obstacle, and 90-deg routing."""
    board = _rect_board(40.0, 26.0, copper_layers=4)
    fp = _make_2pin_smd_footprint("R0805", pitch=2.0)

    r1 = board.place_component("R1", fp, 6.0, 13.0, layer=int(PCB_LayerId.TOP_LAYER))
    r2 = board.place_component("R2", fp, 34.0, 13.0, layer=int(PCB_LayerId.TOP_LAYER))
    board.flip_component("R2")  # R2 SMD pads are now on BottomLayer!

    _assign_pad_net(r1, "1", "TOP_TO_BOT_1")
    _assign_pad_net(r2, "1", "TOP_TO_BOT_1")
    _assign_pad_net(r1, "2", "TOP_TO_BOT_2")
    _assign_pad_net(r2, "2", "TOP_TO_BOT_2")

    # Add a CUTOUT in the center + a pre-existing foreign copper arc & unassigned track
    board.create_region(
        [(17.0, 10.0), (23.0, 10.0), (23.0, 16.0), (17.0, 16.0)],
        region_type="CUTOUT",
        layer=int(PCB_LayerId.BOARD_OUTLINE),
    )
    board.create_arc(
        center=(20.0, 6.0),
        radius=1.5,
        start_angle=0.0,
        end_angle=180.0,
        width=0.25,
        layer=int(PCB_LayerId.TOP_LAYER),
        net_name="STATIC_ARC",
    )

    cfg = AutoRouteConfig(allow_diagonal=False)
    report = auto_route_board(board, cfg)
    assert report.nets_attempted == 2
    assert report.nets_routed == 2
    assert report.failed_nets == []
    assert report.remaining_airwires == 0
    assert report.vias_created >= 2

    # All routed tracks in orthogonal mode on grid-aligned pads must be H or V
    for prim in board.list_primitives(kind="line"):
        if isinstance(prim, PCB_PrimitiveLine) and prim.net_name in {"TOP_TO_BOT_1", "TOP_TO_BOT_2"}:
            dx = abs(prim.end.x - prim.start.x)
            dy = abs(prim.end.y - prim.start.y)
            assert dx <= 1e-6 or dy <= 1e-6, f"Non-orthogonal segment: {prim.start} -> {prim.end}"

    drc = PCB_DRC().check(board)
    assert drc.passed is True, f"DRC failed: {[v.message for v in drc.violations]}"
    assert drc.error_count == 0


def test_l_shaped_outline_auto_place_and_auto_route() -> None:
    """Verify non-rectangular L-shaped board outline containment for both place and route."""
    board = PCB_Document(name="LBoard", copper_layers=2)
    board.set_board_outline(
        [
            (0.0, 0.0),
            (36.0, 0.0),
            (36.0, 14.0),
            (18.0, 14.0),
            (18.0, 28.0),
            (0.0, 28.0),
        ],
        auto_close=True,
    )
    fp = _make_2pin_smd_footprint("R0805", pitch=2.0)
    # Place R1 in upper-left arm, R2 initially in the forbidden cutout notch (28, 22), R3 in lower-right arm
    r1 = board.place_component("R1", fp, 8.0, 22.0)
    r2 = board.place_component("R2", fp, 28.0, 22.0)
    r3 = board.place_component("R3", fp, 30.0, 7.0)

    _assign_pad_net(r1, "2", "L_NET_1")
    _assign_pad_net(r2, "1", "L_NET_1")
    _assign_pad_net(r2, "2", "L_NET_2")
    _assign_pad_net(r3, "1", "L_NET_2")

    p_rep = auto_place_components(
        board,
        AutoPlaceConfig(grid_mm=0.5, edge_margin_mm=2.0, component_gap_mm=1.5),
    )
    assert p_rep.overlapping_pairs == 0
    assert p_rep.components_moved >= 1

    r_rep = auto_route_board(board)
    assert r_rep.nets_attempted == 2
    assert r_rep.nets_routed == 2
    assert r_rep.remaining_airwires == 0

    drc = PCB_DRC().check(board)
    assert drc.passed is True, f"DRC failed: {[v.message for v in drc.violations]}"
    assert drc.error_count == 0


def test_auto_place_then_auto_route_end_to_end_zero_drc() -> None:
    """Place overlapping scattered components, route all nets, and pass DRC with 0 errors."""
    board = _rect_board(45.0, 35.0, copper_layers=2)
    fp = _make_2pin_smd_footprint("R0805", pitch=2.0)

    r1 = board.place_component("R1", fp, 8.0, 8.0)
    r2 = board.place_component("R2", fp, 8.0, 8.0)
    r3 = board.place_component("R3", fp, 38.0, 28.0)
    r4 = board.place_component("R4", fp, 38.0, 28.0)

    _assign_pad_net(r1, "2", "N1")
    _assign_pad_net(r2, "1", "N1")
    _assign_pad_net(r2, "2", "N2")
    _assign_pad_net(r3, "1", "N2")
    _assign_pad_net(r3, "2", "N3")
    _assign_pad_net(r4, "1", "N3")
    _assign_pad_net(r4, "2", "N4")
    _assign_pad_net(r1, "1", "N4")

    p_rep = auto_place_components(
        board,
        AutoPlaceConfig(grid_mm=0.5, edge_margin_mm=2.5, component_gap_mm=2.5, iterations=40),
    )
    assert p_rep.overlapping_pairs == 0
    assert p_rep.hpwl_after_mm < p_rep.hpwl_before_mm

    r_rep = auto_route_board(board)
    assert r_rep.nets_attempted == 4
    assert r_rep.nets_routed == 4
    assert r_rep.failed_nets == []
    assert r_rep.remaining_airwires == 0
    assert math.isfinite(r_rep.total_length_mm) and r_rep.total_length_mm > 0.0

    drc = PCB_DRC().check(board)
    assert drc.passed is True, f"DRC failed: {[v.message for v in drc.violations]}"
    assert drc.error_count == 0
