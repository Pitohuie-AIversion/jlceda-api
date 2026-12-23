"""Unit and boundary tests for jlceda.pcb (layers, primitives, document, ECO, ratsnest, controls)."""

from __future__ import annotations

import math

import pytest

from jlceda.core.errors import ConflictError, NotFoundError, StateError, ValidationError
from jlceda.core.geometry import Point2D
from jlceda.dmt.controls import DMT_SelectControl
from jlceda.lib.models import LIB_Footprint, LIB_FootprintPad, PadShape, PadType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb import (
    PCB_Document,
    PCB_Layer,
    PCB_LayerId,
    PCB_Net,
    PCB_PrimitivePad,
    PCB_SelectControl,
)
from jlceda.sch.document import SCH_Document
from jlceda.sch.netlist import SCH_Netlist


def test_pcb_layer_stackup_2_4_6_and_validation() -> None:
    stack2 = PCB_Layer(copper_layers=2)
    assert stack2.copper_layers == 2
    assert stack2.is_copper_layer(PCB_LayerId.TOP_LAYER)
    assert stack2.is_copper_layer(PCB_LayerId.BOTTOM_LAYER)
    assert not stack2.is_copper_layer(PCB_LayerId.INNER_1)
    assert not stack2.is_copper_layer(PCB_LayerId.MULTI_LAYER)
    assert stack2.is_valid_layer(PCB_LayerId.MULTI_LAYER)
    assert not stack2.is_valid_layer(PCB_LayerId.INNER_1)
    assert len(stack2.list_layers(copper_only=True)) == 2

    with pytest.raises(NotFoundError):
        stack2.get_layer(PCB_LayerId.INNER_1)

    stack2.set_copper_layers(4)
    assert stack2.copper_layers == 4
    assert stack2.is_copper_layer(PCB_LayerId.INNER_1)
    assert stack2.is_copper_layer(PCB_LayerId.INNER_2)
    assert not stack2.is_copper_layer(PCB_LayerId.INNER_3)
    assert len(stack2.list_layers(copper_only=True)) == 4
    assert stack2.get_layer(PCB_LayerId.INNER_1).name == "Inner1"

    stack2.set_copper_layers(6)
    assert len(stack2.list_layers(copper_only=True)) == 6
    assert stack2.copper_layers_between(1, 2) == {1, 15, 16, 17, 18, 2}

    for bad_count in (0, 1, 3, 5, 8, -2, True):
        with pytest.raises(ValidationError):
            PCB_Layer(copper_layers=bad_count)  # type: ignore[arg-type]


def test_pcb_net_and_outline_validation() -> None:
    net = PCB_Net(name="VCC_3V3", min_trace_width_mm=0.25, via_diameter_mm=0.5, via_drill_mm=0.25)
    assert net.name == "VCC_3V3"

    with pytest.raises(ValidationError):
        PCB_Net(name="BAD_VIA", via_diameter_mm=0.3, via_drill_mm=0.3)

    board = PCB_Document(name="OutlineTest")
    # Unclosed outline must fail when auto_close=False
    with pytest.raises(ValidationError):
        board.set_board_outline([(0, 0), (50, 0), (50, 40), (0, 40)], auto_close=False)

    # auto_close=True closes automatically
    closed = board.set_board_outline([(0, 0), (50, 0), (50, 40), (0, 40)], auto_close=True)
    assert len(closed) == 5
    assert closed[0] == closed[-1]

    # Self-intersecting bowtie must fail even with auto_close=True
    with pytest.raises(ValidationError):
        board.set_board_outline([(0, 0), (10, 10), (10, 0), (0, 10)], auto_close=True)

    # Collinear zero-area outline must fail
    with pytest.raises(ValidationError):
        board.set_board_outline([(0, 0), (10, 0), (20, 0), (0, 0)], auto_close=False)


def test_component_placement_bottom_mirroring_flip_and_lock() -> None:
    board = PCB_Document(name="FlipBoard")
    fp_mixed = LIB_Footprint(
        name="MIXED_FP",
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=-2.0,
                y=1.0,
                width=1.0,
                height=1.0,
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
                layer=1,
            ),
            LIB_FootprintPad(
                pad_number="3",
                shape=PadShape.ROUND,
                pad_type=PadType.NPTH,
                x=0.0,
                y=-2.0,
                width=1.2,
                height=1.2,
                drill_diameter=1.2,
                layer=1,
            ),
        ],
    )

    comp = board.place_component("U1", fp_mixed, x=10.0, y=20.0, rotation=90.0, layer=1)
    assert comp.get_pad("1").layer == int(PCB_LayerId.TOP_LAYER)
    assert comp.get_pad("2").layer == int(PCB_LayerId.MULTI_LAYER)
    assert comp.get_pad("3").layer == int(PCB_LayerId.MULTI_LAYER)

    # Top layer: (-2, 1) rotated 90 deg CCW -> (-1, -2) + (10, 20) = (9, 18)
    p1_top = comp.world_pad_position("1")
    assert math.isclose(p1_top.x, 9.0, abs_tol=1e-9)
    assert math.isclose(p1_top.y, 18.0, abs_tol=1e-9)

    # Flip to BottomLayer: SMD pad layer 1 -> 2, THT/NPTH stay 12, local coords untouched
    board.flip_component("U1")
    assert comp.layer == int(PCB_LayerId.BOTTOM_LAYER)
    assert comp.get_pad("1").layer == int(PCB_LayerId.BOTTOM_LAYER)
    assert comp.get_pad("2").layer == int(PCB_LayerId.MULTI_LAYER)
    assert comp.get_pad("3").layer == int(PCB_LayerId.MULTI_LAYER)
    assert comp.get_pad("1").x == -2.0
    assert comp.get_pad("1").y == 1.0

    # Bottom layer mirrors X first: (-2, 1) -> (2, 1), then rot 90 CCW -> (-1, 2) + (10, 20) = (9, 22)
    p1_bot = comp.world_pad_position("1")
    assert math.isclose(p1_bot.x, 9.0, abs_tol=1e-9)
    assert math.isclose(p1_bot.y, 22.0, abs_tol=1e-9)

    # Duplicate designator raises ConflictError
    with pytest.raises(ConflictError):
        board.place_component("U1", fp_mixed, x=30.0, y=20.0)

    # Locked component raises StateError on move and flip
    comp.locked = True
    with pytest.raises(StateError):
        board.move_component("U1", x=15.0, y=25.0)
    with pytest.raises(StateError):
        board.flip_component("U1")


def test_eco_import_netlist_skips_virtual_and_updates_nets() -> None:
    lib = LIB_LibrariesList()
    sch = SCH_Document(name="Main")

    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)
    c_dev = lib.get_device("C_0603")
    c_sym = lib.get_symbol(c_dev.symbol_uuid)
    vcc_dev = lib.get_device("PWR_VCC_3V3")
    vcc_sym = lib.get_symbol(vcc_dev.symbol_uuid)
    gnd_dev = lib.get_device("PWR_GND")
    gnd_sym = lib.get_symbol(gnd_dev.symbol_uuid)

    r1 = sch.place_device(r_dev, r_sym, "R1", x=0.0, y=0.0, value="10k")
    c1 = sch.place_device(c_dev, c_sym, "C1", x=20.0, y=0.0, value="100nF")
    sch.place_device(vcc_dev, vcc_sym, "PWR1", x=r1.world_pin_position("1").x, y=r1.world_pin_position("1").y)
    sch.place_device(gnd_dev, gnd_sym, "PWR2", x=c1.world_pin_position("2").x, y=c1.world_pin_position("2").y)
    sch.create_wire([r1.world_pin_position("2"), c1.world_pin_position("1")], net_name="SIG_MID")

    netlist = SCH_Netlist().extract(sch, lib_registry=lib)
    board = PCB_Document(name="MainPCB")
    board.set_board_outline([(0, 0), (60, 0), (60, 40), (0, 40)], auto_close=True)

    summary = board.import_netlist(netlist, lib_registry=lib, auto_place_missing=True)
    assert summary["added"] == ["R1", "C1"]
    assert summary["updated"] == []
    assert set(summary["skipped_virtual"]) == {"PWR1", "PWR2"}
    assert len(board.list_primitives("component")) == 2

    pcb_r1 = board._find_component("R1")
    pcb_c1 = board._find_component("C1")
    assert pcb_r1.get_pad("1").net_name == "VCC_3V3"
    assert pcb_r1.get_pad("2").net_name == "SIG_MID"
    assert pcb_c1.get_pad("1").net_name == "SIG_MID"
    assert pcb_c1.get_pad("2").net_name == "GND"
    assert board.get_net("SIG_MID").nodes == [("C1", "1"), ("R1", "2")]

    # Second ECO import updates metadata without re-adding
    r1.value = "4.7k"
    netlist2 = SCH_Netlist().extract(sch, lib_registry=lib)
    summary2 = board.import_netlist(netlist2, lib_registry=lib)
    assert summary2["added"] == []
    assert summary2["updated"] == ["R1", "C1"]
    assert board._find_component("R1").value == "4.7k"


def test_copper_island_mst_ratsnest_reduction() -> None:
    lib = LIB_LibrariesList()
    fp_0603 = lib.get_footprint("0603_SMD")
    fp_hdr = lib.get_footprint("HDR_1x4_2.54MM")

    board = PCB_Document(name="RatsnestBoard")
    board.set_board_outline([(0, 0), (60, 0), (60, 40), (0, 40)], auto_close=True)

    r1 = board.place_component("R1", fp_0603, x=10.0, y=20.0)
    r2 = board.place_component("R2", fp_0603, x=20.0, y=20.0)
    j1 = board.place_component("J1", fp_hdr, x=30.0, y=20.0)

    r1.get_pad("1").net_name = "SIG"
    r2.get_pad("1").net_name = "SIG"
    j1.get_pad("1").net_name = "SIG"  # THT MULTI_LAYER (12) pad

    # 3 unrouted pads -> 2 MST airwires
    airwires_initial = board.compute_ratsnest("SIG")
    assert len(airwires_initial) == 2

    # Route R1.1 -> R2.1 on TopLayer -> drops to 1 airwire
    p_r1 = r1.world_pad_position("1")
    p_r2 = r2.world_pad_position("1")
    board.create_track(p_r1, p_r2, width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="SIG")
    airwires_mid = board.compute_ratsnest("SIG")
    assert len(airwires_mid) == 1

    # Route R2.1 -> via -> BottomLayer -> THT J1.1 (MULTI_LAYER 12) -> 0 airwires!
    p_j1 = j1.world_pad_position("1")
    mid_pt = Point2D(x=24.0, y=20.0)
    board.create_track(p_r2, mid_pt, width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="SIG")
    board.create_via(mid_pt.x, mid_pt.y, diameter=0.5, drill_diameter=0.25, net_name="SIG")
    board.create_track(mid_pt, p_j1, width=0.25, layer=PCB_LayerId.BOTTOM_LAYER, net_name="SIG")
    assert board.compute_ratsnest("SIG") == []

    # Copper pour also connects islands on matching net & layer
    r1.get_pad("2").net_name = "GND"
    r2.get_pad("2").net_name = "GND"
    assert len(board.compute_ratsnest("GND")) == 1
    board.create_pour(
        [(2, 2), (58, 2), (58, 38), (2, 38)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
    )
    assert board.compute_ratsnest("GND") == []


def test_pcb_serialization_roundtrip_and_select_control() -> None:
    empty = PCB_Document.from_dict({})
    assert empty.name == "Board1"
    assert empty.copper_layers == 2
    assert empty.get_board_outline() == []

    lib = LIB_LibrariesList()
    fp = lib.get_footprint("0603_SMD")
    board = PCB_Document(name="SerBoard", copper_layers=4)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    r1 = board.place_component("R1", fp, x=10.0, y=15.0)
    r1.get_pad("1").net_name = "NET1"
    trk = board.create_track((9.2, 15.0), (18.0, 15.0), width=0.2, layer=PCB_LayerId.INNER_1, net_name="NET1")
    board.create_arc((20.0, 15.0), radius=2.0, start_angle=0.0, end_angle=90.0, width=0.2, layer=PCB_LayerId.TOP_LAYER)
    via = board.create_via(18.0, 15.0, diameter=0.5, drill_diameter=0.25, net_name="NET1", start_layer=1, end_layer=2)
    board.create_text("REV1", 5.0, 25.0, layer=PCB_LayerId.TOP_SILK)
    board.create_region([(30, 5), (35, 5), (35, 10), (30, 10)], region_type="KEEPOUT", layer=PCB_LayerId.KEEPOUT)
    board.create_hole(3.0, 3.0, diameter=2.0, plated=False)
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="TP1",
            shape=PadShape.ROUND,
            pad_type=PadType.SMD,
            layer=1,
            x=25.0,
            y=20.0,
            width=1.0,
            height=1.0,
            net_name="NET1",
        )
    )

    reloaded = PCB_Document.from_dict(board.to_dict())
    assert reloaded.doc_uuid == board.doc_uuid
    assert reloaded.copper_layers == 4
    assert len(reloaded.get_board_outline()) == 5
    assert len(reloaded.list_primitives()) == len(board.list_primitives())
    assert len(reloaded.list_primitives(kind="pad")) == 3

    dmt_sel = DMT_SelectControl()
    sel = PCB_SelectControl(dmt_select=dmt_sel)
    with pytest.raises(StateError):
        sel.select_by_net("NET1")

    sel.bind_document(reloaded)
    by_net = sel.select_by_net("NET1")
    assert trk.uuid in by_net
    assert len(sel.get_selected_primitives()) == len(by_net)

    by_layer = sel.select_by_layer(PCB_LayerId.INNER_1)
    assert set(by_layer) == {trk.uuid, via.uuid}
    sel.clear()
    assert sel.get_selected_primitives() == []
