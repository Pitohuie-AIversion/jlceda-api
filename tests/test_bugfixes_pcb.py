"""Regression tests for PCB bug fixes discovered during runtime probing."""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from jlceda.core.errors import ExportError, ValidationError
from jlceda.lib.models import LIB_Footprint, LIB_FootprintPad, PadShape, PadType
from jlceda.pcb.controls import PCB_SelectControl
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.drc import DrcRules, PCB_DRC
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.pcb.primitives import PCB_PrimitivePad


def _parse_gerber_xy_mm(line: str) -> tuple[float, float]:
    m = re.match(r"X(-?\d+)Y(-?\d+)D0[123]\*", line)
    assert m is not None, f"Unexpected Gerber coord line: {line!r}"
    return int(m.group(1)) / 1_000_000.0, int(m.group(2)) / 1_000_000.0


def test_text_anchor_rotation_and_mirroring_aligned_between_drc009_and_gerber() -> None:
    board = PCB_Document(name="TextAlign", copper_layers=2)
    board.set_board_outline([(0, 0), (30, 0), (30, 20), (0, 20)], auto_close=True)
    # Centered text "ABCDEFGHIJ" (len=10, h=1.0 -> w=6.0) at (10, 10) spans x=[7, 13]
    board.create_pad(
        PCB_PrimitivePad(pad_number="P_LEFT", pad_type=PadType.SMD, layer=1, x=7.5, y=10.0, width=0.5, height=0.5)
    )
    board.create_pad(
        PCB_PrimitivePad(pad_number="P_RIGHT", pad_type=PadType.SMD, layer=1, x=14.5, y=10.0, width=0.5, height=0.5)
    )
    board.create_text("ABCDEFGHIJ", 10.0, 10.0, layer=PCB_LayerId.TOP_SILK, height=1.0, stroke_width=0.15, rotation=0.0)

    rep = PCB_DRC().check(board, rules=DrcRules(check_unrouted=False))
    hit_msgs = [v.message for v in rep.violations if v.rule_id == "DRC009"]
    assert len(hit_msgs) == 1
    assert "P_LEFT" in hit_msgs[0]

    gto = PCB_ManufactureData().export_gerber_layer(board, PCB_LayerId.TOP_SILK)
    stroke_lines = [ln for ln in gto.splitlines() if ln.endswith("D02*") or ln.endswith("D01*")]
    assert len(stroke_lines) > 10  # real multi-stroke vector glyphs
    xs = [_parse_gerber_xy_mm(ln)[0] for ln in stroke_lines]
    ys = [_parse_gerber_xy_mm(ln)[1] for ln in stroke_lines]
    assert min(xs) >= 7.0 - 1e-5
    assert max(xs) <= 13.0 + 1e-5
    assert (min(xs) + max(xs)) * 0.5 == pytest.approx(10.0, abs=0.05)
    assert min(ys) == pytest.approx(9.5, abs=1e-5)
    assert max(ys) == pytest.approx(10.5, abs=1e-5)

    # Rotation=90, mirrored=True reverses X before CCW 90 -> centered vertically within [10-half_w, 10+half_w]
    b_rot = PCB_Document(name="TextRotMirror", copper_layers=2)
    b_rot.set_board_outline([(0, 0), (30, 0), (30, 20), (0, 20)], auto_close=True)
    b_rot.create_text(
        "REV1", 10.0, 10.0, layer=PCB_LayerId.TOP_SILK, height=1.0, stroke_width=0.15, rotation=90.0, mirrored=True
    )
    gto_rot = PCB_ManufactureData().export_gerber_layer(b_rot, PCB_LayerId.TOP_SILK)
    rot_lines = [ln for ln in gto_rot.splitlines() if ln.endswith("D02*") or ln.endswith("D01*")]
    assert len(rot_lines) > 8
    r_xs = [_parse_gerber_xy_mm(ln)[0] for ln in rot_lines]
    r_ys = [_parse_gerber_xy_mm(ln)[1] for ln in rot_lines]
    half_w = 4 * 1.0 * 0.6 * 0.5
    assert min(r_xs) == pytest.approx(9.5, abs=1e-5)
    assert max(r_xs) == pytest.approx(10.5, abs=1e-5)
    assert min(r_ys) >= 10.0 - half_w - 1e-5
    assert max(r_ys) <= 10.0 + half_w + 1e-5
    # Verify mirrored order: first char 'R' sits near +half_w (top), last char '1' near -half_w (bottom)
    first_y = _parse_gerber_xy_mm(rot_lines[0])[1]
    last_y = _parse_gerber_xy_mm(rot_lines[-1])[1]
    assert first_y > last_y


def test_rotated_oval_pad_renders_as_rounded_capsule_in_gerber() -> None:
    board = PCB_Document(name="Oval45", copper_layers=2)
    board.set_board_outline([(0, 0), (30, 0), (30, 20), (0, 20)], auto_close=True)
    fp = LIB_Footprint(
        name="OVAL45",
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.OVAL,
                pad_type=PadType.SMD,
                layer=1,
                x=0.0,
                y=0.0,
                width=2.4,
                height=1.0,
                rotation=45.0,
            )
        ],
    )
    board.place_component("O1", fp, x=15.0, y=10.0, layer=1)

    gtl = PCB_ManufactureData().export_gerber_layer(board, PCB_LayerId.TOP_LAYER)
    lines = gtl.splitlines()
    start = lines.index("G36*")
    end = lines.index("G37*", start)
    poly_lines = lines[start + 1 : end]
    assert len(poly_lines) > 10  # rounded capsule polygon, not a 4-vertex rectangle
    # Every vertex must stay within exact capsule bounds around (15, 10): max dist <= half_span + r
    max_dist = max(math.hypot(x - 15.0, y - 10.0) for x, y in (_parse_gerber_xy_mm(ln) for ln in poly_lines))
    assert max_dist == pytest.approx(1.2, abs=1e-3)


def test_cutout_region_on_board_outline_exports_to_gko() -> None:
    board = PCB_Document(name="CutoutBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    board.create_region(
        [(10, 10), (16, 10), (16, 16), (10, 16)],
        region_type="CUTOUT",
        layer=PCB_LayerId.BOARD_OUTLINE,
    )
    gko = PCB_ManufactureData().export_gerber_layer(board, PCB_LayerId.BOARD_OUTLINE)
    assert "G04 BOARD_CUTOUT*" in gko
    assert "X10000000Y10000000D02*" in gko
    assert "X16000000Y16000000D01*" in gko
    assert "X10000000Y10000000D01*" in gko


def test_empty_outline_export_gerber_layer_raises_export_error() -> None:
    board = PCB_Document(name="NoOutline")
    with pytest.raises(ExportError):
        PCB_ManufactureData().export_gerber_layer(board, PCB_LayerId.BOARD_OUTLINE)


def test_blind_buried_vias_separated_from_drill_through_in_export_all(tmp_path: Path) -> None:
    board = PCB_Document(name="BlindViaBoard", copper_layers=4)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    board.create_via(10.0, 10.0, diameter=0.6, drill_diameter=0.3, net_name="GND", start_layer=1, end_layer=2)
    board.create_via(20.0, 10.0, diameter=0.5, drill_diameter=0.25, net_name="SIG", start_layer=1, end_layer=15)
    board.create_via(25.0, 10.0, diameter=0.5, drill_diameter=0.22, net_name="INT", start_layer=15, end_layer=16)

    written = PCB_ManufactureData().export_all(board, tmp_path / "out")
    assert "Drill_Through.drl" in written
    assert "Drill_Blind_1_15.drl" in written
    assert "Drill_Blind_15_16.drl" in written

    thru = written["Drill_Through.drl"].read_text(encoding="utf-8")
    blind = written["Drill_Blind_1_15.drl"].read_text(encoding="utf-8")
    buried = written["Drill_Blind_15_16.drl"].read_text(encoding="utf-8")

    assert "X10.0000Y10.0000" in thru
    assert "X20.0000Y10.0000" not in thru
    assert "X25.0000Y10.0000" not in thru

    assert "X20.0000Y10.0000" in blind
    assert "X10.0000Y10.0000" not in blind

    assert "X25.0000Y10.0000" in buried
    assert "X10.0000Y10.0000" not in buried


def test_list_primitives_layer_expands_multilayer_tht_pads_only() -> None:
    board = PCB_Document(name="MultiPadFilter", copper_layers=4)
    fp = LIB_Footprint(
        name="HDR_NPTH",
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.ROUND,
                pad_type=PadType.THT,
                layer=12,
                x=0.0,
                y=0.0,
                width=1.6,
                height=1.6,
                drill_diameter=0.8,
            ),
            LIB_FootprintPad(
                pad_number="MH1",
                shape=PadShape.ROUND,
                pad_type=PadType.NPTH,
                layer=12,
                x=5.0,
                y=0.0,
                width=2.2,
                height=2.2,
                drill_diameter=2.2,
            ),
        ],
    )
    comp = board.place_component("J1", fp, x=10.0, y=10.0, layer=1)
    stht = board.create_pad(
        PCB_PrimitivePad(
            pad_number="ST1",
            shape=PadShape.ROUND,
            pad_type=PadType.THT,
            layer=12,
            x=20.0,
            y=10.0,
            width=1.6,
            height=1.6,
            drill_diameter=0.8,
        )
    )
    tht_pad = comp.get_pad("1")
    npth_pad = comp.get_pad("MH1")

    l15_pads = board.list_primitives(kind="pad", layer=PCB_LayerId.INNER_1)
    l15_pad_uuids = {p.uuid for p in l15_pads}
    assert l15_pad_uuids == {tht_pad.uuid, stht.uuid}
    assert npth_pad.uuid not in l15_pad_uuids

    l15_all = board.list_primitives(layer=PCB_LayerId.INNER_1)
    assert {p.uuid for p in l15_all} == {tht_pad.uuid, stht.uuid}

    sel = PCB_SelectControl()
    sel.bind_document(board)
    assert set(sel.select_by_layer(PCB_LayerId.INNER_1)) == {tht_pad.uuid, stht.uuid}


def test_shrink_copper_layers_rejects_primitives_on_removed_inner_layers() -> None:
    b_via = PCB_Document(name="ShrinkVia", copper_layers=4)
    b_via.create_via(10.0, 10.0, 0.5, 0.25, start_layer=1, end_layer=15)
    with pytest.raises(ValidationError, match="Cannot shrink stackup"):
        b_via.layer_stack.set_copper_layers(2)
    assert b_via.copper_layers == 4

    b_trk = PCB_Document(name="ShrinkTrack", copper_layers=4)
    b_trk.create_track((1, 1), (5, 5), 0.2, layer=PCB_LayerId.INNER_2)
    with pytest.raises(ValidationError, match="Cannot shrink stackup"):
        b_trk.layer_stack.set_copper_layers(2)
    assert b_trk.copper_layers == 4

    # Empty inner layers allow shrinking cleanly
    b_ok = PCB_Document(name="ShrinkOk", copper_layers=4)
    b_ok.create_track((1, 1), (5, 5), 0.2, layer=PCB_LayerId.TOP_LAYER)
    b_ok.layer_stack.set_copper_layers(2)
    assert b_ok.copper_layers == 2


def test_drc004_flags_unclipped_pour_overlapping_foreign_pad() -> None:
    board = PCB_Document(name="PourOverlap", copper_layers=2)
    board.set_board_outline([(0, 0), (30, 0), (30, 20), (0, 20)], auto_close=True)
    board.create_pour([(2, 2), (20, 2), (20, 15), (2, 15)], net_name="GND", layer=1, clearance_mm=0.2)
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="HOT",
            pad_type=PadType.SMD,
            layer=1,
            x=10.0,
            y=8.0,
            width=1.0,
            height=1.0,
            net_name="VCC",
        )
    )
    rep = PCB_DRC().check(board, rules=DrcRules(min_clearance_mm=0.15, check_unrouted=False))
    drc004 = [v for v in rep.violations if v.rule_id == "DRC004"]
    assert len(drc004) == 1
    assert "overlaps foreign copper" in drc004[0].message


def test_drc006_flags_track_and_pour_intersecting_cutout_region() -> None:
    board = PCB_Document(name="CutoutDrcBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    board.create_region(
        [(15, 10), (25, 10), (25, 20), (15, 20)],
        region_type="CUTOUT",
        layer=PCB_LayerId.BOARD_OUTLINE,
    )

    # Clear track outside cutout passes DRC006
    clear_trk = board.create_track((4, 5), (36, 5), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="OK")
    rep_ok = PCB_DRC().check(board, rules=DrcRules(check_unrouted=False))
    assert not any(v.rule_id == "DRC006" for v in rep_ok.violations)

    # Track crossing cutout triggers DRC006
    bad_trk = board.create_track((10, 15), (30, 15), width=0.25, layer=PCB_LayerId.BOTTOM_LAYER, net_name="BAD")
    rep_trk = PCB_DRC().check(board, rules=DrcRules(check_unrouted=False))
    cutout_hits = [v for v in rep_trk.violations if v.rule_id == "DRC006" and "CUTOUT" in v.message]
    assert len(cutout_hits) == 1
    assert bad_trk.uuid in cutout_hits[0].primitive_uuids
    board.delete_primitive(bad_trk.uuid)
    board.delete_primitive(clear_trk.uuid)

    # Copper pour covering cutout triggers DRC006
    bad_pour = board.create_pour(
        [(12, 8), (28, 8), (28, 22), (12, 22)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
    )
    rep_pour = PCB_DRC().check(board, rules=DrcRules(check_unrouted=False))
    pour_hits = [v for v in rep_pour.violations if v.rule_id == "DRC006" and "CUTOUT" in v.message]
    assert len(pour_hits) == 1
    assert bad_pour.uuid in pour_hits[0].primitive_uuids


def test_cutout_affects_internal_copper_but_layer_keepout_does_not() -> None:
    board = PCB_Document(name="InternalCopper", copper_layers=4)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    points = [(10, 10), (30, 10), (30, 20), (10, 20)]
    board.create_region(points, region_type="KEEPOUT", layer=1)
    cutout = board.create_region(points, region_type="CUTOUT", layer=PCB_LayerId.BOARD_OUTLINE)
    via = board.create_via(17, 14, diameter=0.6, drill_diameter=0.3, net_name="N", start_layer=15, end_layer=16)
    pad = board.create_pad(
        PCB_PrimitivePad(pad_number="P", pad_type=PadType.SMD, layer=2, x=20, y=13, width=1, height=1)
    )
    hits = [v for v in PCB_DRC().check(board).violations if v.rule_id == "DRC006"]
    assert len(hits) == 2
    assert {tuple(v.primitive_uuids) for v in hits} == {(via.uuid, cutout.uuid), (pad.uuid, cutout.uuid)}
    disabled = PCB_DRC().check(board, rules=DrcRules(check_keepout=False))
    assert not any(v.rule_id == "DRC006" for v in disabled.violations)
