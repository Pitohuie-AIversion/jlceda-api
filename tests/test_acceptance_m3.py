"""Independent black-box acceptance tests for Milestone M3 (pcb).

Verified against SPEC.md §5.3 and §6 observable contracts.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pytest

from jlceda.core import ExportError, Point2D, RuleCheckError, StateError, ValidationError
from jlceda.dmt import DMT_SelectControl
from jlceda.lib import (
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_LibrariesList,
    PadShape,
    PadType,
)
from jlceda.pcb import (
    DrcRules,
    DrcSeverity,
    PCB_DRC,
    PCB_Document,
    PCB_Layer,
    PCB_LayerId,
    PCB_ManufactureData,
    PCB_PrimitivePad,
    PCB_SelectControl,
)
from jlceda.sch import SCH_Document, SCH_Netlist


def _make_mixed_tht_smd_footprint(uuid: str = "fp-mixed") -> LIB_Footprint:
    return LIB_Footprint(
        uuid=uuid,
        name="Mixed_SMD_THT_NPTH",
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=-2.0,
                y=0.0,
                width=1.0,
                height=1.2,
                layer=1,
            ),
            LIB_FootprintPad(
                pad_number="2",
                shape=PadShape.ROUND,
                pad_type=PadType.THT,
                x=2.0,
                y=0.0,
                width=1.6,
                height=1.6,
                drill_diameter=0.8,
                layer=12,
            ),
            LIB_FootprintPad(
                pad_number="MH1",
                shape=PadShape.ROUND,
                pad_type=PadType.NPTH,
                x=0.0,
                y=3.0,
                width=2.0,
                height=2.0,
                drill_diameter=1.5,
                layer=12,
            ),
        ],
    )


# ---------------------------------------------------------------------------
# 1. Layers (PCB_Layer & PCB_LayerId)
# ---------------------------------------------------------------------------


def test_pcb_layer_stackups_and_validation() -> None:
    assert int(PCB_LayerId.MULTI_LAYER) == 12

    l2 = PCB_Layer(copper_layers=2)
    assert l2.is_copper_layer(PCB_LayerId.TOP_LAYER) is True
    assert l2.is_copper_layer(PCB_LayerId.BOTTOM_LAYER) is True
    assert l2.is_copper_layer(PCB_LayerId.INNER_1) is False
    assert l2.is_valid_layer(PCB_LayerId.TOP_SILK) is True
    assert l2.is_valid_layer(999) is False
    assert len(l2.list_layers(copper_only=True)) == 2

    l2.set_copper_layers(4)
    assert l2.is_copper_layer(PCB_LayerId.INNER_1) is True
    assert l2.is_copper_layer(PCB_LayerId.INNER_2) is True
    assert l2.is_copper_layer(PCB_LayerId.INNER_3) is False
    assert len(l2.list_layers(copper_only=True)) == 4

    l6 = PCB_Layer(copper_layers=6)
    assert len(l6.list_layers(copper_only=True)) == 6
    assert l6.get_layer(PCB_LayerId.INNER_4).enabled is True

    for bad_count in (0, 1, 3, 5, 8, -2):
        with pytest.raises(ValidationError):
            PCB_Layer(copper_layers=bad_count)
        with pytest.raises(ValidationError):
            l2.set_copper_layers(bad_count)


# ---------------------------------------------------------------------------
# 2. PCB Document, Outline, Component Transforms, ECO, Ratsnest, SelectControl
# ---------------------------------------------------------------------------


def test_pcb_outline_validation_and_auto_close() -> None:
    board = PCB_Document(name="OutlineTest")

    # Unclosed outline with auto_close=False -> ValidationError
    open_rect = [(0.0, 0.0), (50.0, 0.0), (50.0, 40.0), (0.0, 40.0)]
    with pytest.raises(ValidationError):
        board.set_board_outline(open_rect, auto_close=False)

    # Self-intersecting bowtie -> ValidationError even with auto_close=True
    bowtie = [(0.0, 0.0), (10.0, 10.0), (10.0, 0.0), (0.0, 10.0), (0.0, 0.0)]
    with pytest.raises(ValidationError):
        board.set_board_outline(bowtie, auto_close=True)

    # Collinear zero-area -> ValidationError
    with pytest.raises(ValidationError):
        board.set_board_outline([(0.0, 0.0), (5.0, 0.0), (10.0, 0.0)], auto_close=True)

    # Valid with auto_close=True closes automatically
    closed = board.set_board_outline(open_rect, auto_close=True)
    assert len(closed) == 5
    assert closed[0] == closed[-1]
    assert board.get_board_outline() == closed


def test_pcb_component_tht_multilayer_flip_lock_and_roundtrip() -> None:
    fp = _make_mixed_tht_smd_footprint()
    board = PCB_Document(name="CompTest")
    board.set_board_outline([(0.0, 0.0), (60.0, 0.0), (60.0, 40.0), (0.0, 40.0)], auto_close=True)

    comp = board.place_component("J1", fp, x=20.0, y=15.0, rotation=90.0, layer=1, value="HDR")
    assert comp.get_pad("1").layer == int(PCB_LayerId.TOP_LAYER)
    assert comp.get_pad("2").layer == int(PCB_LayerId.MULTI_LAYER)
    assert comp.get_pad("MH1").layer == int(PCB_LayerId.MULTI_LAYER)

    # Before flip: top layer, rotation=90 CCW -> local (-2, 0) -> (0, -2) -> world (20, 13)
    w1_top = comp.world_pad_position("1")
    assert w1_top.x == pytest.approx(20.0, abs=1e-9)
    assert w1_top.y == pytest.approx(13.0, abs=1e-9)

    # Flip to BOTTOM_LAYER: SMD pad flips 1 -> 2, THT/NPTH stay on 12, local pad.x/y UNCHANGED
    local_x_before = comp.get_pad("1").x
    flipped = board.flip_component("J1")
    assert flipped.layer == int(PCB_LayerId.BOTTOM_LAYER)
    assert flipped.get_pad("1").layer == int(PCB_LayerId.BOTTOM_LAYER)
    assert flipped.get_pad("2").layer == int(PCB_LayerId.MULTI_LAYER)
    assert flipped.get_pad("MH1").layer == int(PCB_LayerId.MULTI_LAYER)
    assert flipped.get_pad("1").x == pytest.approx(local_x_before, abs=1e-12)

    # After flip: mirrored=True before 90 CCW -> local (-2, 0) mirrored -> (+2, 0) -> CCW 90 -> (0, +2) -> world (20, 17)
    w1_bot = flipped.world_pad_position("1")
    assert w1_bot.x == pytest.approx(20.0, abs=1e-9)
    assert w1_bot.y == pytest.approx(17.0, abs=1e-9)

    # Locked component move raises StateError
    flipped.locked = True
    with pytest.raises(StateError):
        board.move_component("J1", x=25.0, y=15.0)
    flipped.locked = False
    moved = board.move_component("J1", x=25.0, y=15.0, rotation=0.0)
    assert moved.x == pytest.approx(25.0)

    # Roundtrip serialization
    restored = PCB_Document.from_dict(board.to_dict())
    assert restored.name == "CompTest"
    assert len(restored.get_board_outline()) == 5
    assert restored.get_primitive(comp.uuid).x == pytest.approx(25.0)


def test_pcb_eco_import_ratsnest_bottom_to_tht_and_select_control() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)
    vcc_dev = lib.get_device("PWR_VCC_3V3")
    vcc_sym = lib.get_symbol(vcc_dev.symbol_uuid)
    gnd_dev = lib.get_device("PWR_GND")
    gnd_sym = lib.get_symbol(gnd_dev.symbol_uuid)

    # Build simple schematic with R1, R2, VCC_3V3, GND
    sch = SCH_Document(name="EcoSheet")
    sch.place_device(r_dev, r_sym, designator="R1", x=0.0, y=0.0, value="10k")
    sch.place_device(r_dev, r_sym, designator="R2", x=30.0, y=0.0, value="10k")
    # Connect R1.1 (-5.08, 0) to VCC_3V3, R1.2 (5.08, 0) to R2.1 (24.92, 0), R2.2 (35.08, 0) to GND
    sch.place_device(vcc_dev, vcc_sym, designator="#PWR1", x=-5.08, y=0.0)
    sch.create_wire([(5.08, 0.0), (24.92, 0.0)])
    sch.place_device(gnd_dev, gnd_sym, designator="#PWR2", x=35.08, y=0.0)

    netlist = SCH_Netlist().extract(sch, lib_registry=lib)

    board = PCB_Document(name="EcoBoard")
    board.set_board_outline([(0.0, 0.0), (80.0, 0.0), (80.0, 50.0), (0.0, 50.0)], auto_close=True)
    summary = board.import_netlist(netlist, lib_registry=lib, auto_place_missing=True)
    assert set(summary["added"]) == {"R1", "R2"}
    assert len(summary["skipped_virtual"]) == 2

    comps = board.list_primitives(kind="component")
    designators = {c.designator for c in comps}
    # Virtual power symbols MUST be skipped
    assert designators == {"R1", "R2"}

    # Position R1 and R2 cleanly and add a THT connector J1 on same net as R1.2 to verify bottom->THT routing
    r1_pcb = board.move_component("R1", x=15.0, y=20.0, rotation=0.0)
    r2_pcb = board.move_component("R2", x=35.0, y=20.0, rotation=0.0)
    r1_p2 = r1_pcb.world_pad_position("2")
    r2_p1 = r2_pcb.world_pad_position("1")
    mid_net = r1_pcb.get_pad("2").net_name
    assert mid_net is not None

    # Before routing, mid_net has 1 airwire
    initial_airwires = board.compute_ratsnest(net_name=mid_net)
    assert len(initial_airwires) == 1

    # Add a THT pad on mid_net at (25, 30) and route R1.2 (Top) -> Via (20, 25) -> Bottom track -> THT pad (25, 30) -> Bottom track -> Via (30, 25) -> Top track -> R2.1
    tht_pad = board.create_pad(
        PCB_PrimitivePad(
            pad_number="T1",
            shape=PadShape.ROUND,
            pad_type=PadType.THT,
            layer=int(PCB_LayerId.MULTI_LAYER),
            x=25.0,
            y=30.0,
            width=1.6,
            height=1.6,
            drill_diameter=0.8,
            net_name=mid_net,
        )
    )
    board.create_track(r1_p2, (20.0, 25.0), width=0.25, layer=1, net_name=mid_net)
    board.create_via(20.0, 25.0, diameter=0.6, drill_diameter=0.3, net_name=mid_net, start_layer=1, end_layer=2)
    board.create_track((20.0, 25.0), (tht_pad.x, tht_pad.y), width=0.25, layer=2, net_name=mid_net)
    board.create_track((tht_pad.x, tht_pad.y), (30.0, 25.0), width=0.25, layer=2, net_name=mid_net)
    board.create_via(30.0, 25.0, diameter=0.6, drill_diameter=0.3, net_name=mid_net, start_layer=1, end_layer=2)
    t_end = board.create_track((30.0, 25.0), r2_p1, width=0.25, layer=1, net_name=mid_net)

    assert board.compute_ratsnest(net_name=mid_net) == []

    # SelectControl checks
    dmt_sel = DMT_SelectControl()
    pcb_sel = PCB_SelectControl(dmt_select=dmt_sel)
    pcb_sel.bind_document(board)
    by_net = pcb_sel.select_by_net(mid_net)
    assert t_end.uuid in by_net
    by_layer2 = pcb_sel.select_by_layer(int(PCB_LayerId.BOTTOM_LAYER))
    assert len(by_layer2) >= 2
    pcb_sel.clear()
    assert pcb_sel.get_selected_primitives() == []


# ---------------------------------------------------------------------------
# 3. PCB DRC (DRC001 - DRC009)
# ---------------------------------------------------------------------------


def _make_clean_routed_board() -> PCB_Document:
    lib = LIB_LibrariesList()
    r_fp = lib.get_footprint("std-fp-0603")
    board = PCB_Document(name="CleanPCB", copper_layers=2)
    board.set_board_outline([(0.0, 0.0), (50.0, 0.0), (50.0, 40.0), (0.0, 40.0)], auto_close=True)

    r1 = board.place_component("R1", r_fp, x=15.0, y=20.0, value="10k", lcsc_part="C25804")
    r2 = board.place_component("R2", r_fp, x=30.0, y=20.0, value="10k", lcsc_part="C25804")
    r1.get_pad("1").net_name = "VCC"
    r1.get_pad("2").net_name = "SIG"
    r2.get_pad("1").net_name = "SIG"
    r2.get_pad("2").net_name = "GND"

    p1 = r1.world_pad_position("2")
    p2 = r2.world_pad_position("1")
    board.create_track(p1, p2, width=0.25, layer=1, net_name="SIG")
    return board


def test_pcb_drc_clean_board_passes() -> None:
    board = _make_clean_routed_board()
    report = PCB_DRC().check(board, raise_on_error=True)
    assert report.passed is True
    assert report.error_count == 0
    assert report.warning_count == 0
    assert report.violations == []


def test_pcb_drc_triggers_all_rules_drc001_through_drc009() -> None:
    drc = PCB_DRC()
    rules = DrcRules()

    # DRC001: missing board outline
    b1 = PCB_Document(name="NoOutline")
    r1 = drc.check(b1, rules=rules)
    assert "DRC001" in {v.rule_id for v in r1.violations}

    # DRC002: thin track width
    b2 = _make_clean_routed_board()
    b2.create_track((10.0, 10.0), (20.0, 10.0), width=0.05, layer=1, net_name="VCC")
    r2 = drc.check(b2, rules=rules)
    assert "DRC002" in {v.rule_id for v in r2.violations}

    # DRC003: small via / drill / annular ring
    b3 = _make_clean_routed_board()
    b3.create_via(10.0, 10.0, diameter=0.35, drill_diameter=0.25, net_name="VCC")
    r3 = drc.check(b3, rules=rules)
    assert "DRC003" in {v.rule_id for v in r3.violations}

    # DRC004: copper clearance violation between different nets (including MULTI_LAYER THT vs bottom track)
    b4 = _make_clean_routed_board()
    b4.create_pad(
        PCB_PrimitivePad(
            pad_number="T1",
            shape=PadShape.ROUND,
            pad_type=PadType.THT,
            layer=int(PCB_LayerId.MULTI_LAYER),
            x=20.0,
            y=10.0,
            width=1.6,
            height=1.6,
            drill_diameter=0.8,
            net_name="VCC",
        )
    )
    # Bottom-layer track passing 0.05 mm from THT pad edge (radius 0.8 + track half 0.1 = 0.9; offset 0.95 -> 0.05 < 0.15)
    b4.create_track((15.0, 10.95), (25.0, 10.95), width=0.2, layer=2, net_name="GND")
    r4 = drc.check(b4, rules=rules)
    assert "DRC004" in {v.rule_id for v in r4.violations}

    # DRC005: copper outside board outline / edge clearance < 0.30 mm
    b5 = _make_clean_routed_board()
    b5.create_track((5.0, 0.1), (15.0, 0.1), width=0.2, layer=1, net_name="VCC")
    r5 = drc.check(b5, rules=rules)
    assert "DRC005" in {v.rule_id for v in r5.violations}

    # DRC006: copper intersecting KEEPOUT region
    b6 = _make_clean_routed_board()
    b6.create_region([(20.0, 18.0), (26.0, 18.0), (26.0, 22.0), (20.0, 22.0)], region_type="KEEPOUT", layer=47)
    r6 = drc.check(b6, rules=rules)
    assert "DRC006" in {v.rule_id for v in r6.violations}

    # DRC007: unrouted net remaining
    b7 = _make_clean_routed_board()
    b7.create_pad(
        PCB_PrimitivePad(
            pad_number="X1",
            shape=PadShape.RECT,
            pad_type=PadType.SMD,
            layer=1,
            x=40.0,
            y=30.0,
            width=1.0,
            height=1.0,
            net_name="SIG",
        )
    )
    r7 = drc.check(b7, rules=rules)
    assert "DRC007" in {v.rule_id for v in r7.violations}

    # DRC008: hole-to-hole clearance violation
    b8 = _make_clean_routed_board()
    b8.create_hole(10.0, 30.0, diameter=1.0, plated=False)
    b8.create_hole(11.1, 30.0, diameter=1.0, plated=False)  # edge gap = 0.1 < 0.25
    r8 = drc.check(b8, rules=rules)
    assert "DRC008" in {v.rule_id for v in r8.violations}

    with pytest.raises(RuleCheckError):
        drc.check(b8, rules=rules, raise_on_error=True)

    # DRC009: silkscreen over pad (WARNING only; raise_on_error=True should NOT raise)
    b9 = _make_clean_routed_board()
    r1_pos = b9.list_primitives(kind="component")[0].world_pad_position("1")
    b9.create_text("U_SILK", r1_pos.x, r1_pos.y, layer=int(PCB_LayerId.TOP_SILK))
    r9 = drc.check(b9, rules=rules, raise_on_error=True)
    drc009 = [v for v in r9.violations if v.rule_id == "DRC009"]
    assert len(drc009) >= 1
    assert drc009[0].severity == DrcSeverity.WARNING
    assert r9.passed is True


# ---------------------------------------------------------------------------
# 4. PCB Manufacturing Exports (Gerber, Excellon, CPL, BOM, IPC Netlist)
# ---------------------------------------------------------------------------


def test_pcb_manufacture_exports_multilayer_and_error_handling(tmp_path: Path) -> None:
    mfg = PCB_ManufactureData()

    # Missing outline -> ExportError on export_all
    no_outline_board = PCB_Document(name="NoOutlineMfg")
    with pytest.raises(ExportError):
        mfg.export_all(no_outline_board, tmp_path / "fail_out")

    # 4-layer board with mixed SMD/THT/NPTH component + via + track
    board = PCB_Document(name="MfgBoard", copper_layers=4)
    board.set_board_outline([(0.0, 0.0), (50.0, 0.0), (50.0, 40.0), (0.0, 40.0)], auto_close=True)
    fp = _make_mixed_tht_smd_footprint()
    comp = board.place_component("J1", fp, x=20.0, y=20.0, value="CONN_3P", lcsc_part="C492401")
    comp.get_pad("1").net_name = "SIG1"
    comp.get_pad("2").net_name = "GND"
    board.create_track((18.0, 20.0), (25.0, 20.0), width=0.25, layer=1, net_name="SIG1")
    board.create_via(25.0, 20.0, diameter=0.6, drill_diameter=0.3, net_name="SIG1", start_layer=1, end_layer=2)

    # THT pad (pad 2 at world 22, 20) must appear in Top, Bottom, Inner1 copper and both solder masks
    g_top = mfg.export_gerber_layer(board, PCB_LayerId.TOP_LAYER)
    g_bot = mfg.export_gerber_layer(board, PCB_LayerId.BOTTOM_LAYER)
    g_in1 = mfg.export_gerber_layer(board, PCB_LayerId.INNER_1)
    g_mask_top = mfg.export_gerber_layer(board, PCB_LayerId.TOP_SOLDER_MASK)
    g_mask_bot = mfg.export_gerber_layer(board, PCB_LayerId.BOTTOM_SOLDER_MASK)
    for g in (g_top, g_bot, g_in1, g_mask_top, g_mask_bot):
        assert "%MOMM*%" in g
        assert "M02*" in g
        assert "X22000000Y20000000D03*" in g  # THT pad at (22, 20) in 1e6 scale

    # NPTH pad (at 20, 23) must NOT be flashed on copper layers, but MUST be in Excellon drill
    assert "X20000000Y23000000D03*" not in g_top
    assert "X20000000Y23000000D03*" not in g_bot

    drl = mfg.export_excellon_drill(board)
    assert "M48" in drl
    assert "METRIC" in drl
    assert "PLATED" in drl
    assert "NON_PLATED" in drl
    assert "X20.0000Y23.0000" in drl
    assert "X22.0000Y20.0000" in drl

    bundle = mfg.export_gerber_bundle(board)
    assert len(bundle) >= 6

    cpl_text = mfg.export_cpl_csv(board)
    cpl_rows = list(csv.DictReader(io.StringIO(cpl_text)))
    assert len(cpl_rows) == 1
    assert cpl_rows[0]["Designator"] == "J1"

    bom_text = mfg.export_bom_csv(board)
    bom_rows = list(csv.DictReader(io.StringIO(bom_text)))
    assert len(bom_rows) == 1

    ipc = mfg.export_ipc_netlist_report(board)
    assert "nets" in ipc

    out_dir = tmp_path / "制造输出_UTF8"
    outputs = mfg.export_all(board, out_dir)
    assert (out_dir / "BOM.csv").exists()
    assert (out_dir / "CPL.csv").exists()
    assert (out_dir / "netlist_report.json").exists()
    assert any(p.suffix == ".drl" for p in outputs.values())
    parsed_ipc = json.loads((out_dir / "netlist_report.json").read_text(encoding="utf-8"))
    assert "nets" in parsed_ipc
