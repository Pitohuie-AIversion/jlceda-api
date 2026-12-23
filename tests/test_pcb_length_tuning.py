"""Comprehensive tests for PCB net length measurement, diff pairs, length matching, and meander tuning."""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError as PydanticValidationError

from jlceda.core.errors import ValidationError
from jlceda.lib.models import LIB_Footprint, LIB_FootprintPad, PadShape, PadType
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.drc import PCB_DRC
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.length_tuning import (
    DiffPairResult,
    DiffPairSpec,
    LengthCheckReport,
    LengthMatchGroup,
    LengthTuningViolation,
    MeanderConfig,
    NetLengthResult,
    TuneResult,
    check_diff_pairs,
    check_matched_lengths,
    estimate_diff_impedance,
    measure_net_length,
    tune_net_length,
)
from jlceda.pcb.primitives import PCB_PrimitivePad, distance_between_shapes


def _make_board(width: float = 60.0, height: float = 40.0, copper_layers: int = 2) -> PCB_Document:
    board = PCB_Document(name="TuneBoard", copper_layers=copper_layers)
    board.set_board_outline(
        [(0.0, 0.0), (width, 0.0), (width, height), (0.0, height)],
        auto_close=True,
    )
    return board


def _make_smd_pad(x: float, y: float, net_name: str, pad_number: str = "1", layer: int = 1) -> PCB_PrimitivePad:
    return PCB_PrimitivePad(
        pad_number=pad_number,
        shape=PadShape.RECT,
        pad_type=PadType.SMD,
        layer=layer,
        x=x,
        y=y,
        width=0.8,
        height=0.8,
        net_name=net_name,
    )


# ---------------------------------------------------------------------------
# 1. Exact net length measurement (tracks, 90/180 deg arcs, vias, branches)
# ---------------------------------------------------------------------------


def test_measure_net_length_straight_tracks_90_180_arcs_and_vias() -> None:
    board = _make_board(copper_layers=2)
    # Route on NET_RF:
    # Pad1 (5, 10, L1) -> Track (5,10)-(15,10) [10 mm, L1]
    # -> 90 deg Arc center (15, 15) r=5 angles -90..0 [2.5*pi mm, L1] ends at (20, 15)
    # -> Via at (20, 15) L1->L2 [1.6 mm Z]
    # -> 180 deg Arc center (25, 15) r=5 angles 180..0 [5*pi mm, L2] ends at (30, 15)
    # -> Track (30, 15)-(33, 19) [5 mm, L2] -> Pad2 (33, 19, L2)
    board.create_pad(_make_smd_pad(5.0, 10.0, "NET_RF", "1", layer=1))
    board.create_pad(_make_smd_pad(33.0, 19.0, "NET_RF", "2", layer=2))
    board.create_track((5.0, 10.0), (15.0, 10.0), width=0.25, layer=1, net_name="NET_RF")
    board.create_arc(
        (15.0, 15.0),
        radius=5.0,
        start_angle=-90.0,
        end_angle=0.0,
        width=0.25,
        layer=1,
        net_name="NET_RF",
    )
    board.create_via(
        20.0,
        15.0,
        diameter=0.6,
        drill_diameter=0.3,
        net_name="NET_RF",
        start_layer=1,
        end_layer=2,
    )
    board.create_arc(
        (25.0, 15.0),
        radius=5.0,
        start_angle=180.0,
        end_angle=0.0,
        width=0.25,
        layer=2,
        net_name="NET_RF",
    )
    board.create_track((30.0, 15.0), (33.0, 19.0), width=0.25, layer=2, net_name="NET_RF")

    res = measure_net_length(board, "NET_RF", include_via_z=True, board_thickness_mm=1.6)
    assert isinstance(res, NetLengthResult)
    expected_l1 = 10.0 + 5.0 * math.pi / 2.0
    expected_l2 = 5.0 * math.pi + 5.0
    expected_total = expected_l1 + expected_l2 + 1.6

    assert res.net_name == "NET_RF"
    assert res.track_count == 2
    assert res.arc_count == 2
    assert res.via_count == 1
    assert res.via_z_mm == pytest.approx(1.6, abs=1e-9)
    assert res.layer_lengths_mm[1] == pytest.approx(expected_l1, abs=1e-9)
    assert res.layer_lengths_mm[2] == pytest.approx(expected_l2, abs=1e-9)
    assert res.total_copper_mm == pytest.approx(expected_total, abs=1e-9)
    assert res.longest_path_mm == pytest.approx(expected_total, abs=1e-9)

    # Excluding via Z
    res_no_z = measure_net_length(board, "NET_RF", include_via_z=False, board_thickness_mm=1.6)
    assert res_no_z.via_count == 1
    assert res_no_z.via_z_mm == 0.0
    assert res_no_z.total_copper_mm == pytest.approx(expected_l1 + expected_l2, abs=1e-9)
    assert res_no_z.longest_path_mm == pytest.approx(expected_l1 + expected_l2, abs=1e-9)


def test_measure_net_length_4layer_blind_via_and_t_branch_longest_path() -> None:
    board = _make_board(copper_layers=4)
    # 4-layer stackup order: [1, 15, 16, 2] -> 3 dielectric intervals
    # Blind via 1 -> 15 spans 1/3 of 1.5 mm = 0.5 mm
    board.create_pad(_make_smd_pad(5.0, 20.0, "CLK", "1", layer=1))
    board.create_pad(_make_smd_pad(25.0, 20.0, "CLK", "2", layer=15))
    board.create_pad(_make_smd_pad(15.0, 24.0, "CLK", "3", layer=1))

    board.create_track((5.0, 20.0), (15.0, 20.0), width=0.2, layer=1, net_name="CLK")
    # Short T-branch to Pad 3 (4 mm)
    board.create_track((15.0, 20.0), (15.0, 24.0), width=0.2, layer=1, net_name="CLK")
    # Blind via at (15, 20) to Inner1 (15) + 10 mm track to Pad 2
    board.create_via(
        15.0,
        20.0,
        diameter=0.5,
        drill_diameter=0.25,
        net_name="CLK",
        start_layer=int(PCB_LayerId.TOP_LAYER),
        end_layer=int(PCB_LayerId.INNER_1),
    )
    board.create_track(
        (15.0, 20.0),
        (25.0, 20.0),
        width=0.2,
        layer=int(PCB_LayerId.INNER_1),
        net_name="CLK",
    )

    res = measure_net_length(board, "CLK", include_via_z=True, board_thickness_mm=1.5)
    assert res.via_z_mm == pytest.approx(0.5, abs=1e-9)
    assert res.total_copper_mm == pytest.approx(10.0 + 4.0 + 10.0 + 0.5, abs=1e-9)
    # Longest pad-to-pad path is Pad1 -> Via -> Pad2 = 10 + 0.5 + 10 = 20.5 mm (excludes 4 mm stub)
    assert res.longest_path_mm == pytest.approx(20.5, abs=1e-9)


def test_measure_net_length_unrouted_returns_zeros() -> None:
    board = _make_board()
    res = measure_net_length(board, "EMPTY_NET")
    assert res.total_copper_mm == 0.0
    assert res.longest_path_mm == 0.0
    assert res.track_count == 0
    assert res.arc_count == 0
    assert res.via_count == 0
    assert res.via_z_mm == 0.0
    assert res.layer_lengths_mm == {}


# ---------------------------------------------------------------------------
# 2. Differential impedance & differential pair verification
# ---------------------------------------------------------------------------


def test_estimate_diff_impedance_realistic_microstrip_and_monotonicity() -> None:
    # Typical 90-ohm USB diff pair: w=0.28 mm, gap=0.20 mm, h=0.20 mm, er=4.2
    z_usb = estimate_diff_impedance(0.28, 0.20, dielectric_h_mm=0.20, dielectric_er=4.2)
    assert 80.0 <= z_usb <= 110.0

    # Wider trace lowers Z_diff; narrower gap lowers Z_diff; higher er lowers Z_diff
    z_wider = estimate_diff_impedance(0.40, 0.20, dielectric_h_mm=0.20, dielectric_er=4.2)
    z_tighter = estimate_diff_impedance(0.28, 0.12, dielectric_h_mm=0.20, dielectric_er=4.2)
    z_higher_er = estimate_diff_impedance(0.28, 0.20, dielectric_h_mm=0.20, dielectric_er=4.8)
    assert z_wider < z_usb
    assert z_tighter < z_usb
    assert z_higher_er < z_usb

    with pytest.raises(ValidationError):
        estimate_diff_impedance(0.2, 0.2, dielectric_er=0.5)


def test_check_diff_pairs_pass_and_failure_codes() -> None:
    # Passing well-matched parallel pair (w=0.28, center-to-center=0.48 -> edge gap=0.20 mm)
    board_ok = _make_board()
    board_ok.create_track((5.0, 15.0), (45.0, 15.0), width=0.28, layer=1, net_name="USB_DP")
    board_ok.create_track((5.0, 15.48), (45.0, 15.48), width=0.28, layer=1, net_name="USB_DN")

    spec = DiffPairSpec(
        name="USB0",
        positive_net="USB_DP",
        negative_net="USB_DN",
        target_gap_mm=0.20,
        gap_tolerance_mm=0.08,
        max_skew_mm=0.50,
        target_impedance_ohm=90.0,
        dielectric_er=4.2,
        dielectric_h_mm=0.20,
    )
    report_ok = check_diff_pairs(board_ok, [spec])
    assert isinstance(report_ok, LengthCheckReport)
    assert report_ok.passed is True
    assert report_ok.violations == []
    assert len(report_ok.diff_pairs) == 1
    pr = report_ok.diff_pairs[0]
    assert isinstance(pr, DiffPairResult)
    assert pr.passed is True
    assert pr.skew_mm == pytest.approx(0.0, abs=1e-9)
    assert pr.min_gap_mm == pytest.approx(0.20, abs=1e-6)
    assert pr.max_gap_mm == pytest.approx(0.20, abs=1e-6)
    assert pr.coupled_ratio == pytest.approx(1.0, abs=1e-6)
    assert pr.estimated_zdiff_ohm is not None
    assert 80.0 <= pr.estimated_zdiff_ohm <= 110.0

    # DIFF001: Excess skew (> 0.50 mm)
    board_skew = _make_board()
    board_skew.create_track((5.0, 15.0), (45.0, 15.0), width=0.28, layer=1, net_name="USB_DP")
    board_skew.create_track((5.0, 15.48), (42.0, 15.48), width=0.28, layer=1, net_name="USB_DN")
    rep_skew = check_diff_pairs(board_skew, [spec])
    assert rep_skew.passed is False
    assert rep_skew.diff_pairs[0].passed is False
    assert rep_skew.diff_pairs[0].skew_mm == pytest.approx(3.0, abs=1e-6)
    assert any(v.code == "DIFF001" and v.severity == "ERROR" for v in rep_skew.violations)

    # DIFF002 (gap too wide)
    board_wide = _make_board()
    board_wide.create_track((5.0, 15.0), (45.0, 15.0), width=0.28, layer=1, net_name="USB_DP")
    board_wide.create_track((5.0, 16.28), (45.0, 16.28), width=0.28, layer=1, net_name="USB_DN")
    rep_wide = check_diff_pairs(board_wide, [spec])
    assert rep_wide.passed is False
    assert rep_wide.diff_pairs[0].max_gap_mm == pytest.approx(1.0, abs=1e-6)
    assert any(v.code == "DIFF002" and v.severity == "ERROR" for v in rep_wide.violations)

    # DIFF002 (gap too narrow)
    board_narrow = _make_board()
    board_narrow.create_track((5.0, 15.0), (45.0, 15.0), width=0.28, layer=1, net_name="USB_DP")
    board_narrow.create_track((5.0, 15.33), (45.0, 15.33), width=0.28, layer=1, net_name="USB_DN")
    rep_narrow = check_diff_pairs(board_narrow, [spec])
    assert rep_narrow.passed is False
    assert rep_narrow.diff_pairs[0].min_gap_mm == pytest.approx(0.05, abs=1e-6)
    assert any(v.code == "DIFF002" and v.severity == "ERROR" for v in rep_narrow.violations)

    # DIFF003 (missing/unrouted net)
    board_missing = _make_board()
    board_missing.create_track((5.0, 15.0), (45.0, 15.0), width=0.28, layer=1, net_name="USB_DP")
    rep_missing = check_diff_pairs(board_missing, [spec])
    assert rep_missing.passed is False
    assert rep_missing.diff_pairs[0].passed is False
    assert any(v.code == "DIFF003" and v.severity == "ERROR" for v in rep_missing.violations)

    # DIFF004 (impedance warning > 20% off, while still passing errors)
    board_z = _make_board()
    board_z.create_track((5.0, 15.0), (45.0, 15.0), width=0.80, layer=1, net_name="USB_DP")
    board_z.create_track((5.0, 16.00), (45.0, 16.00), width=0.80, layer=1, net_name="USB_DN")
    rep_z = check_diff_pairs(board_z, [spec])
    assert rep_z.passed is True  # DIFF004 is WARNING, not ERROR
    assert any(v.code == "DIFF004" and v.severity == "WARNING" for v in rep_z.violations)


# ---------------------------------------------------------------------------
# 3. Matched-length bus groups (LEN001, LEN002)
# ---------------------------------------------------------------------------


def test_check_matched_lengths_pass_len001_and_len002() -> None:
    board = _make_board()
    board.create_track((5.0, 10.0), (35.0, 10.0), width=0.2, layer=1, net_name="D0")  # 30.0 mm
    board.create_track((5.0, 12.0), (35.6, 12.0), width=0.2, layer=1, net_name="D1")  # 30.6 mm
    board.create_track((5.0, 14.0), (34.8, 14.0), width=0.2, layer=1, net_name="D2")  # 29.8 mm

    # Spread = 0.8 mm <= 1.0 mm -> PASS
    group_ok = LengthMatchGroup(name="DATA_BUS", nets=["D0", "D1", "D2"], tolerance_mm=1.0)
    rep_ok = check_matched_lengths(board, [group_ok])
    assert rep_ok.passed is True
    assert rep_ok.violations == []
    assert set(rep_ok.net_lengths.keys()) == {"D0", "D1", "D2"}

    # Tighten tolerance to 0.5 mm -> FAIL LEN001
    group_tight = LengthMatchGroup(name="DATA_BUS", nets=["D0", "D1", "D2"], tolerance_mm=0.5)
    rep_fail = check_matched_lengths(board, [group_tight])
    assert rep_fail.passed is False
    assert any(v.code == "LEN001" and v.severity == "ERROR" for v in rep_fail.violations)

    # Explicit target_length_mm failure -> FAIL LEN001
    group_target = LengthMatchGroup(
        name="DATA_BUS",
        nets=["D0", "D1", "D2"],
        tolerance_mm=0.5,
        target_length_mm=32.0,
    )
    rep_target = check_matched_lengths(board, [group_target])
    assert rep_target.passed is False
    assert len([v for v in rep_target.violations if v.code == "LEN001"]) == 3

    # Unrouted net in group -> FAIL LEN002
    group_unrouted = LengthMatchGroup(name="DATA_BUS", nets=["D0", "D3_MISSING"], tolerance_mm=1.0)
    rep_unrouted = check_matched_lengths(board, [group_unrouted])
    assert rep_unrouted.passed is False
    assert any(v.code == "LEN002" and "D3_MISSING" in v.nets for v in rep_unrouted.violations)


# ---------------------------------------------------------------------------
# 4. Serpentine / trombone meander tuning + obstacle avoidance + DRC clean
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("corner_style", ["chamfer", "square"])
def test_tune_net_length_hits_target_and_passes_drc(corner_style: str) -> None:
    board = _make_board(width=60.0, height=40.0)
    board.create_pad(_make_smd_pad(6.0, 20.0, "SIG_A", "1", layer=1))
    board.create_pad(_make_smd_pad(46.0, 20.0, "SIG_A", "2", layer=1))
    board.create_track((6.0, 20.0), (46.0, 20.0), width=0.20, layer=1, net_name="SIG_A")

    # Baseline DRC is clean
    assert PCB_DRC().check(board).error_count == 0

    cfg = MeanderConfig(
        amplitude_mm=1.2,
        max_amplitude_mm=3.0,
        pitch_mm=0.8,
        clearance_mm=0.20,
        tolerance_mm=0.10,
        edge_clearance_mm=0.40,
        corner_style=corner_style,  # type: ignore[arg-type]
    )
    res = tune_net_length(board, "SIG_A", target_length_mm=48.0, config=cfg)

    assert isinstance(res, TuneResult)
    assert res.net_name == "SIG_A"
    assert res.before_mm == pytest.approx(40.0, abs=1e-6)
    assert res.target_mm == 48.0
    assert res.achieved is True
    assert abs(res.after_mm - 48.0) <= 0.10
    assert res.delta_added_mm == pytest.approx(res.after_mm - res.before_mm, abs=1e-6)
    assert res.meander_waves >= 1
    assert res.tracks_replaced == 1
    assert res.tracks_created > 1

    # Independent measurement agrees
    measured = measure_net_length(board, "SIG_A")
    assert abs(measured.longest_path_mm - 48.0) <= 0.10
    assert abs(measured.total_copper_mm - 48.0) <= 0.10

    # Resulting board passes PCB_DRC with 0 errors
    drc_report = PCB_DRC().check(board)
    assert drc_report.passed is True
    assert drc_report.error_count == 0


def test_tune_net_length_avoids_obstacle_by_meandering_to_clear_side() -> None:
    board = _make_board(width=60.0, height=40.0)
    # Main net SIG_TUNE along y=20 from x=6 to x=46 (40 mm)
    board.create_pad(_make_smd_pad(6.0, 20.0, "SIG_TUNE", "1", layer=1))
    board.create_pad(_make_smd_pad(46.0, 20.0, "SIG_TUNE", "2", layer=1))
    board.create_track((6.0, 20.0), (46.0, 20.0), width=0.20, layer=1, net_name="SIG_TUNE")

    # Place foreign obstacle track + keepout right above (+y side) at y=20.6
    board.create_pad(_make_smd_pad(8.0, 20.8, "BLOCKER", "1", layer=1))
    board.create_pad(_make_smd_pad(44.0, 20.8, "BLOCKER", "2", layer=1))
    board.create_track((8.0, 20.8), (44.0, 20.8), width=0.20, layer=1, net_name="BLOCKER")
    board.create_region(
        [(10.0, 21.5), (42.0, 21.5), (42.0, 26.0), (10.0, 26.0)],
        region_type="KEEPOUT",
        layer=int(PCB_LayerId.KEEPOUT),
    )

    assert PCB_DRC().check(board).error_count == 0

    res = tune_net_length(board, "SIG_TUNE", target_length_mm=46.0)
    assert res.achieved is True
    assert abs(res.after_mm - 46.0) <= 0.10
    assert res.meander_waves >= 1

    # All meander vertices must deflect into the clear -y side (y <= 20.0 + 1e-6)
    tune_tracks = board.list_primitives(kind="track", net_name="SIG_TUNE")
    ys = [pt.y for tr in tune_tracks for pt in (tr.start, tr.end)]  # type: ignore[attr-defined]
    assert max(ys) <= 20.0 + 1e-6
    assert min(ys) < 19.5

    # Full PCB DRC passes with zero errors
    drc = PCB_DRC().check(board)
    assert drc.passed is True
    assert drc.error_count == 0


def test_tune_net_length_already_long_enough_is_noop() -> None:
    board = _make_board()
    board.create_pad(_make_smd_pad(5.0, 20.0, "LONG_NET", "1", layer=1))
    board.create_pad(_make_smd_pad(45.0, 20.0, "LONG_NET", "2", layer=1))
    board.create_track((5.0, 20.0), (45.0, 20.0), width=0.20, layer=1, net_name="LONG_NET")

    res = tune_net_length(board, "LONG_NET", target_length_mm=35.0)
    assert res.before_mm == pytest.approx(40.0, abs=1e-6)
    assert res.after_mm == pytest.approx(40.0, abs=1e-6)
    assert res.delta_added_mm == 0.0
    assert res.achieved is True
    assert res.meander_waves == 0
    assert res.tracks_replaced == 0
    assert res.tracks_created == 0
    assert len(board.list_primitives(kind="track", net_name="LONG_NET")) == 1
    assert PCB_DRC().check(board).error_count == 0


def test_tune_net_length_with_component_footprint_and_strict_dto_forbid() -> None:
    board = _make_board(width=60.0, height=40.0)
    fp = LIB_Footprint(
        name="R0603",
        pads=[
            LIB_FootprintPad(
                pad_number="1", x=-0.8, y=0.0, width=0.8, height=0.9, pad_type=PadType.SMD
            ),
            LIB_FootprintPad(
                pad_number="2", x=0.8, y=0.0, width=0.8, height=0.9, pad_type=PadType.SMD
            ),
        ],
    )

    c1 = board.place_component("R1", fp, x=10.0, y=20.0)
    c2 = board.place_component("R2", fp, x=40.0, y=20.0)
    c1.get_pad("2").net_name = "BUS0"
    c2.get_pad("1").net_name = "BUS0"
    p1 = c1.world_pad_position("2")
    p2 = c2.world_pad_position("1")
    board.create_track(p1, p2, width=0.20, layer=1, net_name="BUS0")

    before = measure_net_length(board, "BUS0")
    target = before.longest_path_mm + 5.0
    res = tune_net_length(board, "BUS0", target_length_mm=target)
    assert res.achieved is True
    assert abs(res.after_mm - target) <= 0.10
    assert PCB_DRC().check(board).error_count == 0

    # Strict JlcBaseModel extra="forbid" verification
    with pytest.raises(PydanticValidationError):
        MeanderConfig(unknown_field=123)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        DiffPairSpec(name="BAD", positive_net="A", negative_net="A")
    with pytest.raises(ValidationError):
        MeanderConfig(amplitude_mm=3.0, max_amplitude_mm=1.0)
    with pytest.raises(PydanticValidationError):
        LengthTuningViolation(
            code="LEN001",
            severity="INFO",  # type: ignore[arg-type]
            group_name="G",
            nets=["A"],
            message="bad",
            measured_mm=1.0,
            limit_mm=0.5,
        )


def test_tune_net_length_edge_clearance_smaller_amplitude_and_diagonal_track() -> None:
    # Case A: Track near top board edge -> must meander inward (-y) and pass DRC005
    board_edge = _make_board(width=60.0, height=40.0)
    board_edge.create_pad(_make_smd_pad(6.0, 38.8, "EDGE_SIG", "1", layer=1))
    board_edge.create_pad(_make_smd_pad(46.0, 38.8, "EDGE_SIG", "2", layer=1))
    board_edge.create_track((6.0, 38.8), (46.0, 38.8), width=0.20, layer=1, net_name="EDGE_SIG")
    res_edge = tune_net_length(board_edge, "EDGE_SIG", target_length_mm=46.0)
    assert res_edge.achieved is True
    assert abs(res_edge.after_mm - 46.0) <= 0.10
    assert PCB_DRC().check(board_edge).error_count == 0

    # Case B: Obstacles on BOTH sides forcing smaller amplitude with more waves
    board_corridor = _make_board(width=60.0, height=40.0)
    board_corridor.create_pad(_make_smd_pad(6.0, 20.0, "CORR", "1", layer=1))
    board_corridor.create_pad(_make_smd_pad(46.0, 20.0, "CORR", "2", layer=1))
    board_corridor.create_track((6.0, 20.0), (46.0, 20.0), width=0.20, layer=1, net_name="CORR")
    # Corridors at y=21.1 (+y allows ~0.7 mm amplitude) and y=19.2 (-y blocked)
    board_corridor.create_track((6.0, 21.2), (46.0, 21.2), width=0.20, layer=1, net_name="OBS_TOP")
    board_corridor.create_track((6.0, 19.3), (46.0, 19.3), width=0.20, layer=1, net_name="OBS_BOT")
    cfg_corridor = MeanderConfig(amplitude_mm=1.5, max_amplitude_mm=3.0, pitch_mm=0.8)
    res_corr = tune_net_length(board_corridor, "CORR", target_length_mm=44.0, config=cfg_corridor)
    assert res_corr.achieved is True
    assert abs(res_corr.after_mm - 44.0) <= 0.10
    assert PCB_DRC().check(board_corridor).error_count == 0

    # Case C: 45-degree diagonal track + mounting hole obstacle on one side
    board_diag = _make_board(width=60.0, height=60.0)
    board_diag.create_pad(_make_smd_pad(10.0, 10.0, "DIAG", "1", layer=1))
    board_diag.create_pad(_make_smd_pad(40.0, 40.0, "DIAG", "2", layer=1))
    board_diag.create_track((10.0, 10.0), (40.0, 40.0), width=0.20, layer=1, net_name="DIAG")
    board_diag.create_hole(24.0, 26.5, diameter=2.0, plated=False)
    base_len = math.hypot(30.0, 30.0)
    res_diag = tune_net_length(board_diag, "DIAG", target_length_mm=base_len + 5.0)
    assert res_diag.achieved is True
    assert abs(res_diag.after_mm - (base_len + 5.0)) <= 0.10
    assert PCB_DRC().check(board_diag).error_count == 0

    # Case D: Unrouted net returns achieved=False with diagnostic warning
    res_empty = tune_net_length(board_diag, "UNROUTED_NET", target_length_mm=20.0)
    assert res_empty.achieved is False
    assert res_empty.delta_added_mm == 0.0
    assert len(res_empty.warnings) >= 1


def test_tune_net_length_fixes_diff_pair_skew_and_multi_segment_spillover() -> None:
    # End-to-end: fix DIFF001 skew on tight diff pair by tuning shorter net away from neighbor
    board = _make_board(width=60.0, height=40.0)
    board.create_track((5.0, 20.0), (45.0, 20.0), width=0.28, layer=1, net_name="DP")  # 40 mm
    board.create_track((5.0, 20.46), (42.0, 20.46), width=0.28, layer=1, net_name="DN")  # 37 mm (gap=0.18 mm)
    spec = DiffPairSpec(name="HS_PAIR", positive_net="DP", negative_net="DN", max_skew_mm=0.50)
    before_rep = check_diff_pairs(board, [spec])
    assert before_rep.passed is False
    assert any(v.code == "DIFF001" for v in before_rep.violations)

    tune_res = tune_net_length(board, "DN", target_length_mm=40.0)
    assert tune_res.achieved is True
    assert abs(tune_res.after_mm - 40.0) <= 0.10
    assert PCB_DRC().check(board).error_count == 0

    after_skew = abs(
        measure_net_length(board, "DP").longest_path_mm
        - measure_net_length(board, "DN").longest_path_mm
    )
    assert after_skew <= 0.10

    # Multi-segment spillover: two 10 mm legs with tight max_amplitude_mm=0.6 needing +14 mm
    board_multi = _make_board(width=60.0, height=40.0)
    board_multi.create_pad(_make_smd_pad(10.0, 15.0, "L_NET", "1", layer=1))
    board_multi.create_pad(_make_smd_pad(20.0, 25.0, "L_NET", "2", layer=1))
    board_multi.create_track((10.0, 15.0), (20.0, 15.0), width=0.20, layer=1, net_name="L_NET")
    board_multi.create_track((20.0, 15.0), (20.0, 25.0), width=0.20, layer=1, net_name="L_NET")
    cfg_tight = MeanderConfig(amplitude_mm=0.6, max_amplitude_mm=0.6, pitch_mm=0.8)
    res_multi = tune_net_length(board_multi, "L_NET", target_length_mm=34.0, config=cfg_tight)
    assert res_multi.achieved is True
    assert res_multi.tracks_replaced == 2
    assert abs(res_multi.after_mm - 34.0) <= 0.10
    assert PCB_DRC().check(board_multi).error_count == 0


def test_tune_net_length_avoids_board_outline_cutout_with_edge_clearance() -> None:
    # Regression test: CUTOUT region on BOARD_OUTLINE must apply across all copper layers
    # with clearance >= max(clearance_mm, edge_clearance_mm), flipping meander to -normal.
    board = _make_board(width=40.0, height=20.0)
    board.create_track((5.0, 10.0), (35.0, 10.0), width=0.20, layer=int(PCB_LayerId.TOP_LAYER), net_name="SIG")
    cutout_pts = [(12.0, 10.5), (28.0, 10.5), (28.0, 15.0), (12.0, 15.0)]
    cutout = board.create_region(
        cutout_pts,
        region_type="CUTOUT",
        layer=int(PCB_LayerId.BOARD_OUTLINE),
    )

    cfg = MeanderConfig(
        amplitude_mm=1.5,
        max_amplitude_mm=3.0,
        pitch_mm=0.8,
        clearance_mm=0.20,
        edge_clearance_mm=0.40,
    )
    res = tune_net_length(board, "SIG", target_length_mm=36.0, config=cfg)
    assert res.achieved is True
    assert abs(res.after_mm - 36.0) <= 0.10
    assert res.meander_waves >= 1
    assert PCB_DRC().check(board).error_count == 0

    cutout_shape = ("polygon", cutout.points)
    sig_tracks = board.list_primitives(kind="track", net_name="SIG")
    min_dist = min(
        distance_between_shapes(("capsule", tr.start, tr.end, tr.width * 0.5), cutout_shape)  # type: ignore[attr-defined]
        for tr in sig_tracks
    )
    assert min_dist >= max(cfg.clearance_mm, cfg.edge_clearance_mm) - 1e-5
    ys = [pt.y for tr in sig_tracks for pt in (tr.start, tr.end)]  # type: ignore[attr-defined]
    assert max(ys) <= 10.0 + 1e-6
    assert min(ys) < 9.0

    # Also verify edge_clearance_mm > clearance_mm is strictly enforced even across full track span
    board_margin = _make_board(width=40.0, height=20.0)
    board_margin.create_track(
        (5.0, 10.0), (35.0, 10.0), width=0.20, layer=int(PCB_LayerId.BOTTOM_LAYER), net_name="SIG_BOT"
    )
    cutout2 = board_margin.create_region(
        [(4.0, 11.4), (36.0, 11.4), (36.0, 15.0), (4.0, 15.0)],
        region_type="CUTOUT",
        layer=int(PCB_LayerId.BOARD_OUTLINE),
    )
    # Place another blocker on -y so meander must stay on +y with reduced amplitude respecting edge_clearance=0.60
    board_margin.create_track(
        (5.0, 9.2), (35.0, 9.2), width=0.20, layer=int(PCB_LayerId.BOTTOM_LAYER), net_name="BLOCK_BOT"
    )
    cfg2 = MeanderConfig(
        amplitude_mm=1.2,
        max_amplitude_mm=2.0,
        pitch_mm=0.8,
        clearance_mm=0.20,
        edge_clearance_mm=0.60,
    )
    res2 = tune_net_length(board_margin, "SIG_BOT", target_length_mm=33.0, config=cfg2)
    assert res2.achieved is True
    assert abs(res2.after_mm - 33.0) <= 0.10
    assert PCB_DRC().check(board_margin).error_count == 0
    cutout2_shape = ("polygon", cutout2.points)
    bot_tracks = board_margin.list_primitives(kind="track", net_name="SIG_BOT")
    min_dist2 = min(
        distance_between_shapes(("capsule", tr.start, tr.end, tr.width * 0.5), cutout2_shape)  # type: ignore[attr-defined]
        for tr in bot_tracks
    )
    assert min_dist2 >= 0.60 - 1e-5
