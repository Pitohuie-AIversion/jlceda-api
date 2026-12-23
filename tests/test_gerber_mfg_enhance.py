"""Tests for manufacturing-grade Gerber vector glyphs, %LPC*% antipads, and thermal reliefs."""

from __future__ import annotations

from jlceda.lib.models import PadShape, PadType
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.pcb.primitives import PCB_PrimitivePad


def test_gerber_vector_text_and_designator_emit_multi_stroke_glyphs() -> None:
    board = PCB_Document(name="VectorSilk", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    board.create_text("JLC-2026!", 20.0, 15.0, layer=PCB_LayerId.TOP_SILK, height=1.2, stroke_width=0.15)
    board.create_text("板子", 20.0, 10.0, layer=PCB_LayerId.TOP_SILK, height=1.0, stroke_width=0.15)

    gto = PCB_ManufactureData().export_gerber_layer(board, PCB_LayerId.TOP_SILK)
    assert "G04 TEXT JLC-2026!*" in gto
    assert "G04 TEXT 板子*" in gto
    # Fallback box glyph + multi-stroke ASCII glyphs produce rich D02/D01 sequences
    assert gto.count("D02*") >= 10
    assert gto.count("D01*") >= 25
    assert gto.rstrip().endswith("M02*")


def test_gerber_pour_emits_lpc_antipads_for_foreign_copper_holes_and_keepout() -> None:
    board = PCB_Document(name="PourLPC", copper_layers=2)
    board.set_board_outline([(0, 0), (50, 0), (50, 40), (0, 40)], auto_close=True)
    board.create_pour([(2, 2), (48, 2), (48, 38), (2, 38)], net_name="GND", layer=PCB_LayerId.TOP_LAYER, clearance_mm=0.25, thermal_relief=False)
    board.create_pad(
        PCB_PrimitivePad(pad_number="V1", shape=PadShape.RECT, pad_type=PadType.SMD, layer=1, x=15.0, y=15.0, width=1.0, height=1.0, net_name="VCC")
    )
    board.create_track((20.0, 10.0), (20.0, 25.0), width=0.3, layer=1, net_name="SIG")
    board.create_via(25.0, 20.0, diameter=0.6, drill_diameter=0.3, net_name="SIG")
    board.create_hole(30.0, 20.0, diameter=2.0, plated=False)
    board.create_region([(35, 10), (42, 10), (42, 18), (35, 18)], region_type="KEEPOUT", layer=PCB_LayerId.KEEPOUT)

    gtl = PCB_ManufactureData().export_gerber_layer(board, PCB_LayerId.TOP_LAYER)
    assert "%LPC*%" in gtl
    assert "%LPD*%" in gtl
    # Ensure polarity is properly restored to dark after clear block
    assert gtl.rindex("%LPD*%") > gtl.rindex("%LPC*%")
    # Bloated foreign rect pad (1.0 + 2*0.25 = 1.5000), bloated track (0.3 + 0.5 = 0.8000),
    # bloated via (0.6 + 0.5 = 1.1000), bloated hole (2.0 + 0.5 = 2.5000)
    assert "R,1.5000X1.5000*%" in gtl
    assert "C,0.8000*%" in gtl
    assert "C,1.1000*%" in gtl
    assert "C,2.5000*%" in gtl
    assert "G04 THERMAL_RELIEFS*" not in gtl


def test_gerber_pour_emits_thermal_relief_spokes_for_same_net_pad() -> None:
    board = PCB_Document(name="ThermalPour", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    board.create_pour([(2, 2), (38, 2), (38, 28), (2, 28)], net_name="GND", layer=PCB_LayerId.TOP_LAYER, clearance_mm=0.2, thermal_relief=True)
    board.create_pad(
        PCB_PrimitivePad(pad_number="G1", shape=PadShape.RECT, pad_type=PadType.SMD, layer=1, x=20.0, y=15.0, width=1.6, height=1.2, net_name="GND")
    )

    gtl = PCB_ManufactureData().export_gerber_layer(board, PCB_LayerId.TOP_LAYER)
    assert "%LPC*%" in gtl
    assert "G04 THERMAL_RELIEFS*" in gtl
    # Expect 4 orthogonal spokes radiating from (20.0, 15.0)
    thermal_section = gtl.split("G04 THERMAL_RELIEFS*", 1)[1]
    assert thermal_section.count("X20000000Y15000000D02*") == 4
    assert thermal_section.count("D01*") == 4
