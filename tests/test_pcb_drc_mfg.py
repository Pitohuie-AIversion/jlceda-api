"""Unit and boundary tests for jlceda.pcb.drc (DRC001-DRC009) and manufacture exports."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pytest

from jlceda.core.errors import ExportError, RuleCheckError
from jlceda.lib.models import PadShape, PadType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb import (
    DrcRules,
    DrcSeverity,
    PCB_DRC,
    PCB_Document,
    PCB_LayerId,
    PCB_ManufactureData,
    PCB_PrimitivePad,
)


def _build_clean_routed_board() -> PCB_Document:
    lib = LIB_LibrariesList()
    fp_0603 = lib.get_footprint("0603_SMD")
    fp_hdr = lib.get_footprint("HDR_1x4_2.54MM")

    board = PCB_Document(name="CleanBoard", copper_layers=4)
    board.set_board_outline([(0, 0), (50, 0), (50, 40), (0, 40)], auto_close=True)

    r1 = board.place_component("R1", fp_0603, x=10.0, y=20.0)
    j1 = board.place_component("J1", fp_hdr, x=25.0, y=20.0)

    r1.get_pad("1").net_name = "VCC"
    r1.get_pad("2").net_name = "SIG"
    j1.get_pad("1").net_name = "VCC"
    j1.get_pad("2").net_name = "SIG"

    # Route VCC on TopLayer above y=20, SIG via TopLayer->Via->BottomLayer below y=20
    p_r1_1 = r1.world_pad_position("1")
    p_j1_1 = j1.world_pad_position("1")
    board.create_track(p_r1_1, (p_r1_1.x, 24.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")
    board.create_track((p_r1_1.x, 24.0), (p_j1_1.x, 24.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")
    board.create_track((p_j1_1.x, 24.0), p_j1_1, width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")

    p_r1_2 = r1.world_pad_position("2")
    p_j1_2 = j1.world_pad_position("2")
    board.create_track(p_r1_2, (14.0, 14.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="SIG")
    board.create_via(14.0, 14.0, diameter=0.50, drill_diameter=0.25, net_name="SIG", start_layer=1, end_layer=2)
    board.create_track((14.0, 14.0), (p_j1_2.x, 14.0), width=0.25, layer=PCB_LayerId.BOTTOM_LAYER, net_name="SIG")
    board.create_track((p_j1_2.x, 14.0), p_j1_2, width=0.25, layer=PCB_LayerId.BOTTOM_LAYER, net_name="SIG")
    board.create_hole(4.0, 4.0, diameter=2.0, plated=False)
    board.create_text("JLC-TEST", 10.0, 35.0, layer=PCB_LayerId.TOP_SILK)
    return board


def test_clean_routed_board_passes_drc_zero_errors() -> None:
    board = _build_clean_routed_board()
    report = PCB_DRC().check(board, raise_on_error=True)
    assert report.passed is True
    assert report.error_count == 0
    assert report.warning_count == 0
    assert report.violations == []


def test_clearance_prefilter_matches_exhaustive_report(monkeypatch) -> None:
    from jlceda.pcb import drc

    board = _build_clean_routed_board()
    board.create_track((5, 8), (16, 8), width=0.2, layer=1, net_name="A")
    # Include pairs a micron below, directly at, and a micron above the limit.
    for x, gap in [(5, 0.149), (8, 0.15), (11, 0.151)]:
        board.create_track((x, 8.2 + gap), (x + 1, 8.2 + gap), width=0.2, layer=1, net_name="B")
    board.create_arc((15, 8), radius=0.5, start_angle=0, end_angle=180, width=0.2, layer=1, net_name="B")
    board.create_text("R1", 10, 20, layer=PCB_LayerId.TOP_SILK)
    checked = PCB_DRC().check(board)
    assert any(v.rule_id == "DRC004" for v in checked.violations)
    assert any(v.rule_id == "DRC009" for v in checked.violations)
    monkeypatch.setattr(drc, "_bboxes_within", lambda *args: True)
    assert checked == PCB_DRC().check(board)


def test_far_apart_tracks_skip_exact_distance(monkeypatch) -> None:
    from jlceda.pcb import drc

    board = PCB_Document(name="Separated")
    for i in range(50):
        board.create_track((i, 0), (i, 10), width=0.2, layer=1, net_name=f"N{i}")

    def unexpected(*args):
        pytest.fail("Disjoint bounding boxes never need an exact distance")

    monkeypatch.setattr(drc, "distance_between_shapes", unexpected)
    PCB_DRC().check(board, rules=DrcRules(check_unrouted=False))


def test_drc_rules_001_through_009() -> None:
    drc = PCB_DRC()

    # DRC001: missing board outline
    b1 = PCB_Document(name="NoOutline")
    rep1 = drc.check(b1)
    assert any(v.rule_id == "DRC001" and v.severity == DrcSeverity.ERROR for v in rep1.violations)
    with pytest.raises(RuleCheckError):
        drc.check(b1, raise_on_error=True)

    # DRC002: track and arc width < min_track_width_mm
    b2 = PCB_Document(name="ThinTrack")
    b2.set_board_outline([(0, 0), (30, 0), (30, 30), (0, 30)], auto_close=True)
    b2.create_track((5, 5), (15, 5), width=0.10, layer=1, net_name="N1")
    b2.create_arc((15, 15), radius=3.0, start_angle=0, end_angle=90, width=0.12, layer=1, net_name="N2")
    rep2 = drc.check(b2)
    assert sum(1 for v in rep2.violations if v.rule_id == "DRC002") == 2

    # DRC003: via diameter, drill, and annular ring violations
    b3 = PCB_Document(name="BadVia")
    b3.set_board_outline([(0, 0), (30, 0), (30, 30), (0, 30)], auto_close=True)
    b3.create_via(10, 10, diameter=0.35, drill_diameter=0.15, net_name="N1")  # diam < 0.40 & drill < 0.20
    b3.create_via(20, 10, diameter=0.45, drill_diameter=0.35, net_name="N2")  # ring 0.05 < 0.10
    rep3 = drc.check(b3)
    assert sum(1 for v in rep3.violations if v.rule_id == "DRC003") == 2

    # DRC004: copper clearance < min_clearance_mm (including MULTI_LAYER THT pad vs bottom track)
    b4 = PCB_Document(name="Clearance")
    b4.set_board_outline([(0, 0), (40, 0), (40, 40), (0, 40)], auto_close=True)
    b4.create_pad(
        PCB_PrimitivePad(
            pad_number="1",
            shape=PadShape.ROUND,
            pad_type=PadType.THT,
            layer=PCB_LayerId.MULTI_LAYER,
            x=15.0,
            y=15.0,
            width=1.6,
            height=1.6,
            drill_diameter=0.8,
            net_name="VCC",
        )
    )
    b4.create_track((15.0, 16.0), (25.0, 16.0), width=0.2, layer=PCB_LayerId.BOTTOM_LAYER, net_name="GND")
    rep4 = drc.check(b4)
    assert any(v.rule_id == "DRC004" and v.severity == DrcSeverity.ERROR for v in rep4.violations)

    # DRC005: copper outside outline and edge clearance violation
    b5 = PCB_Document(name="EdgeClearance")
    b5.set_board_outline([(0, 0), (30, 0), (30, 30), (0, 30)], auto_close=True)
    b5.create_track((10, 0.2), (20, 0.2), width=0.2, layer=1, net_name="N1")  # edge dist = 0.1 < 0.30
    b5.create_track((35, 10), (38, 10), width=0.2, layer=1, net_name="N2")  # completely outside
    rep5 = drc.check(b5)
    assert sum(1 for v in rep5.violations if v.rule_id == "DRC005") == 2

    # DRC006: keepout intersection
    b6 = PCB_Document(name="Keepout")
    b6.set_board_outline([(0, 0), (30, 0), (30, 30), (0, 30)], auto_close=True)
    b6.create_region([(10, 10), (20, 10), (20, 20), (10, 20)], region_type="KEEPOUT", layer=PCB_LayerId.KEEPOUT)
    b6.create_track((5, 15), (25, 15), width=0.2, layer=1, net_name="N1")
    rep6 = drc.check(b6)
    assert any(v.rule_id == "DRC006" and v.severity == DrcSeverity.ERROR for v in rep6.violations)

    # DRC007: unrouted net
    b7 = PCB_Document(name="Unrouted")
    b7.set_board_outline([(0, 0), (30, 0), (30, 30), (0, 30)], auto_close=True)
    b7.create_pad(PCB_PrimitivePad(pad_number="1", x=5, y=15, width=1.0, height=1.0, net_name="SIG"))
    b7.create_pad(PCB_PrimitivePad(pad_number="2", x=25, y=15, width=1.0, height=1.0, net_name="SIG"))
    rep7 = drc.check(b7)
    assert any(v.rule_id == "DRC007" and v.net_name == "SIG" for v in rep7.violations)

    # DRC008: hole-to-hole edge clearance
    b8 = PCB_Document(name="HoleSpacing")
    b8.set_board_outline([(0, 0), (30, 0), (30, 30), (0, 30)], auto_close=True)
    b8.create_hole(10.0, 10.0, diameter=1.0, plated=False)
    b8.create_hole(11.1, 10.0, diameter=1.0, plated=False)  # edge dist = 0.1 < 0.25
    rep8 = drc.check(b8, rules=DrcRules(check_unrouted=False))
    assert any(v.rule_id == "DRC008" and v.severity == DrcSeverity.ERROR for v in rep8.violations)

    # DRC009: silkscreen over exposed pad (WARNING, matching side only)
    b9 = PCB_Document(name="SilkOverPad")
    b9.set_board_outline([(0, 0), (30, 0), (30, 30), (0, 30)], auto_close=True)
    b9.create_pad(PCB_PrimitivePad(pad_number="1", layer=PCB_LayerId.TOP_LAYER, x=15, y=15, width=2.0, height=2.0))
    b9.create_track((14, 15), (16, 15), width=0.15, layer=PCB_LayerId.TOP_SILK)
    b9.create_track((14, 15), (16, 15), width=0.15, layer=PCB_LayerId.BOTTOM_SILK)  # opposite side: OK
    rep9 = drc.check(b9)
    assert rep9.passed is True
    assert rep9.error_count == 0
    assert rep9.warning_count == 1
    assert rep9.violations[0].rule_id == "DRC009"
    assert rep9.violations[0].severity == DrcSeverity.WARNING


def test_manufacture_exports_gerber_excellon_bom_cpl_and_multilayer(tmp_path: Path) -> None:
    board = _build_clean_routed_board()
    # Add NPTH pad to verify it only appears in Excellon drill, not copper/solder mask Gerbers
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="M1",
            shape=PadShape.ROUND,
            pad_type=PadType.NPTH,
            layer=PCB_LayerId.MULTI_LAYER,
            x=42.0,
            y=32.0,
            width=2.2,
            height=2.2,
            drill_diameter=2.2,
        )
    )
    # Add a bottom-side resistor R2 for CPL Bottom & BottomPaste verification
    fp_0603 = LIB_LibrariesList().get_footprint("0603_SMD")
    board.place_component("R2", fp_0603, x=12.0, y=30.0, layer=PCB_LayerId.BOTTOM_LAYER)

    mfg = PCB_ManufactureData()

    # MULTI_LAYER THT pad (J1 at x=25.0, y=20.0 -> 25000000, 20000000) across copper & both solder masks
    top_gerber = mfg.export_gerber_layer(board, PCB_LayerId.TOP_LAYER)
    bot_gerber = mfg.export_gerber_layer(board, PCB_LayerId.BOTTOM_LAYER)
    in1_gerber = mfg.export_gerber_layer(board, PCB_LayerId.INNER_1)
    top_mask = mfg.export_gerber_layer(board, PCB_LayerId.TOP_SOLDER_MASK)
    bot_mask = mfg.export_gerber_layer(board, PCB_LayerId.BOTTOM_SOLDER_MASK)
    top_paste = mfg.export_gerber_layer(board, PCB_LayerId.TOP_PASTE)
    bot_paste = mfg.export_gerber_layer(board, PCB_LayerId.BOTTOM_PASTE)

    for g in (top_gerber, bot_gerber, in1_gerber, top_mask, bot_mask):
        assert "%FSLAX46Y46*%" in g
        assert "%MOMM*%" in g
        assert g.strip().endswith("M02*")
        assert "X25000000Y20000000D03*" in g  # J1.1 THT pad on MULTI_LAYER
        assert "X42000000Y32000000" not in g  # NPTH must not appear in copper/mask Gerbers

    # THT pad must not be in paste layer; bottom-layer R2 pads must appear in BottomPaste
    assert "X25000000Y20000000" not in top_paste
    assert "X12800000Y30000000D03*" in bot_paste

    # 4-layer Gerber bundle produces 11 files
    bundle = mfg.export_gerber_bundle(board)
    assert len(bundle) == 11
    assert "Gerber_InnerLayer1.G1" in bundle
    assert "Gerber_InnerLayer2.G2" in bundle

    # Excellon drill includes plated via + THT pads and non-plated NPTH + hole
    drill_text = mfg.export_excellon_drill(board)
    assert drill_text.startswith("M48\n")
    assert "METRIC,TZ" in drill_text
    assert "; PLATED" in drill_text
    assert "; NON_PLATED" in drill_text
    assert "X42.0000Y32.0000" in drill_text  # NPTH pad
    assert "X4.0000Y4.0000" in drill_text    # mounting hole
    assert drill_text.strip().endswith("M30")

    # CPL & BOM CSV parsing
    cpl_rows = list(csv.DictReader(io.StringIO(mfg.export_cpl_csv(board))))
    assert len(cpl_rows) == 3
    by_des = {row["Designator"]: row for row in cpl_rows}
    assert by_des["R1"]["Layer"] == "Top"
    assert by_des["R2"]["Layer"] == "Bottom"
    assert by_des["J1"]["Layer"] == "Top"

    bom_rows = list(csv.DictReader(io.StringIO(mfg.export_bom_csv(board))))
    assert len(bom_rows) == 2  # R1 and R2 grouped (same 0603_SMD footprint/value)

    # IPC netlist report
    ipc = mfg.export_ipc_netlist_report(board)
    assert ipc["copper_layers"] == 4
    assert ipc["net_count"] == 2
    assert ipc["routed_nets"] == 2
    assert ipc["airwire_count"] == 0

    # export_all writes all files to disk with UTF-8
    out_dir = tmp_path / "mfg_out"
    written = mfg.export_all(board, out_dir)
    assert "Drill_Through.drl" in written
    assert "BOM.csv" in written
    assert "CPL.csv" in written
    assert "netlist_report.json" in written
    for path in written.values():
        assert path.exists()
    parsed_net = json.loads(written["netlist_report.json"].read_text(encoding="utf-8"))
    assert parsed_net["board_name"] == "CleanBoard"

    # export_all raises ExportError when board outline is missing
    empty_board = PCB_Document(name="NoOutlineExport")
    with pytest.raises(ExportError):
        mfg.export_all(empty_board, tmp_path / "bad_out")
