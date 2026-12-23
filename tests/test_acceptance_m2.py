"""Independent black-box acceptance tests for Milestone M2 (lib, sch).

Verified against SPEC.md §5.2 and §6 observable contracts.
"""

from __future__ import annotations

import csv
import io
import json
import math
from pathlib import Path

import pytest

from jlceda.core import ConflictError, NotFoundError, Point2D, RuleCheckError, ValidationError
from jlceda.dmt import DMT_SelectControl
from jlceda.lib import (
    LIB_Classification,
    LIB_Device,
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_LibrariesList,
    LIB_SimulationModel,
    LIB_Symbol,
    LIB_SymbolPin,
    PadShape,
    PadType,
    PinElectricalType,
)
from jlceda.sch import (
    ErcSeverity,
    SCH_DRC,
    SCH_Document,
    SCH_ManufactureData,
    SCH_Netlist,
    SCH_PrimitiveComponent,
    SCH_PrimitivePin,
    SCH_SelectControl,
)


def _make_two_pin_symbol(
    uuid: str = "sym-custom-2p",
    name: str = "CustomTwoPin",
    prefix: str = "U",
    p1_type: PinElectricalType = PinElectricalType.PASSIVE,
    p2_type: PinElectricalType = PinElectricalType.PASSIVE,
) -> LIB_Symbol:
    return LIB_Symbol(
        uuid=uuid,
        name=name,
        designator_prefix=prefix,
        pins=[
            LIB_SymbolPin(
                pin_number="1",
                pin_name="P1",
                electrical_type=p1_type,
                x=-5.0,
                y=0.0,
            ),
            LIB_SymbolPin(
                pin_number="2",
                pin_name="P2",
                electrical_type=p2_type,
                x=5.0,
                y=0.0,
            ),
        ],
    )


def _make_two_pad_footprint(
    uuid: str = "fp-custom-2p",
    name: str = "CustomFP2P",
) -> LIB_Footprint:
    return LIB_Footprint(
        uuid=uuid,
        name=name,
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=-1.0,
                y=0.0,
                width=0.8,
                height=1.0,
            ),
            LIB_FootprintPad(
                pad_number="2",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=1.0,
                y=0.0,
                width=0.8,
                height=1.0,
            ),
        ],
    )


# ---------------------------------------------------------------------------
# 1. Library Domain (jlceda.lib)
# ---------------------------------------------------------------------------


def test_lib_all_ten_standard_parts_and_empty_registry() -> None:
    empty = LIB_LibrariesList(include_standard_parts=False)
    with pytest.raises(NotFoundError):
        empty.get_device("R_0603")

    lib = LIB_LibrariesList(include_standard_parts=True)
    standard_names = [
        "R_0603",
        "C_0603",
        "L_0603",
        "LED_0603",
        "D_SOD123",
        "AMS1117-3.3",
        "HDR_1x4",
        "USB_C_16P",
        "PWR_VCC_3V3",
        "PWR_GND",
    ]
    for name in standard_names:
        dev = lib.get_device(name)
        assert dev.name == name
        sym = lib.get_symbol(dev.symbol_uuid)
        assert len(sym.pins) >= 1
        assert lib.validate_device_mapping(dev.uuid) == []
        if dev.is_virtual:
            assert dev.classification == LIB_Classification.POWER
            assert dev.footprint_uuid is None
            assert sym.pins[0].net_override in {"VCC_3V3", "GND"}
        else:
            assert dev.footprint_uuid is not None
            fp = lib.get_footprint(dev.footprint_uuid)
            assert len(fp.pads) >= len(sym.pins)


def test_lib_custom_registration_validation_conflicts_search_and_roundtrip() -> None:
    lib = LIB_LibrariesList(include_standard_parts=False)
    sym = _make_two_pin_symbol("sym-op", "DualPort", prefix="U")
    fp = _make_two_pad_footprint("fp-op", "FP_2P")
    sim = LIB_SimulationModel(
        uuid="sim-op",
        name="SUBCKT_2P",
        model_type="SPICE_SUBCKT",
        spice_text=".SUBCKT SUBCKT_2P 1 2\nR1 1 2 1k\n.ENDS",
        pin_order=["1", "2"],
    )

    lib.register_symbol(sym)
    lib.register_footprint(fp)
    lib.register_simulation_model(sim)

    # Duplicate without overwrite -> ConflictError; with overwrite=True -> succeeds
    with pytest.raises(ConflictError):
        lib.register_symbol(sym, overwrite=False)
    with pytest.raises(ConflictError):
        lib.register_footprint(fp, overwrite=False)
    with pytest.raises(ConflictError):
        lib.register_simulation_model(sim, overwrite=False)

    lib.register_symbol(sym, overwrite=True)
    lib.register_footprint(fp, overwrite=True)
    lib.register_simulation_model(sim, overwrite=True)

    # THT/NPTH pad validation errors
    with pytest.raises(ValidationError):
        LIB_FootprintPad(
            pad_number="1",
            pad_type=PadType.THT,
            x=0.0,
            y=0.0,
            width=1.5,
            height=1.5,
            drill_diameter=0.0,
        )
    with pytest.raises(ValidationError):
        LIB_FootprintPad(
            pad_number="1",
            pad_type=PadType.THT,
            x=0.0,
            y=0.0,
            width=1.0,
            height=1.2,
            drill_diameter=1.0,  # >= min(width, height)
        )
    with pytest.raises(ValidationError):
        LIB_FootprintPad(
            pad_number="1",
            pad_type=PadType.NPTH,
            x=0.0,
            y=0.0,
            width=1.0,
            height=1.0,
            drill_diameter=0.0,
        )

    # Incomplete or invalid pin_map / missing footprint -> ValidationError
    bad_no_fp = LIB_Device(
        uuid="dev-bad-fp",
        name="BadNoFP",
        symbol_uuid=sym.uuid,
        footprint_uuid=None,
        is_virtual=False,
        pin_map={"1": "1", "2": "2"},
    )
    with pytest.raises(ValidationError):
        lib.register_device(bad_no_fp)

    bad_incomplete_map = LIB_Device(
        uuid="dev-bad-map",
        name="BadMap",
        symbol_uuid=sym.uuid,
        footprint_uuid=fp.uuid,
        pin_map={"1": "1"},  # missing pin 2
    )
    with pytest.raises(ValidationError):
        lib.register_device(bad_incomplete_map)

    bad_pad_target = LIB_Device(
        uuid="dev-bad-pad",
        name="BadPad",
        symbol_uuid=sym.uuid,
        footprint_uuid=fp.uuid,
        pin_map={"1": "1", "2": "99"},
    )
    with pytest.raises(ValidationError):
        lib.register_device(bad_pad_target)

    valid_dev = LIB_Device(
        uuid="dev-valid",
        name="PrecisionRes_测试",
        lcsc_part="C999999",
        mpn="MPN-1K-01",
        manufacturer="YAGEO",
        classification=LIB_Classification.RESISTOR,
        symbol_uuid=sym.uuid,
        footprint_uuid=fp.uuid,
        pin_map={"1": "1", "2": "2"},
        simulation_model_uuid=sim.uuid,
        attributes={"Tolerance": "0.1%"},
    )
    lib.register_device(valid_dev)
    with pytest.raises(ConflictError):
        lib.register_device(valid_dev, overwrite=False)

    assert lib.validate_device_mapping(valid_dev.uuid) == []
    assert [d.uuid for d in lib.search(query="Precision")] == [valid_dev.uuid]
    assert [d.uuid for d in lib.search(classification=LIB_Classification.RESISTOR)] == [valid_dev.uuid]
    assert [d.uuid for d in lib.search(lcsc_part="C999999")] == [valid_dev.uuid]
    assert lib.search(classification=LIB_Classification.IC) == []

    exported = lib.export_library()
    lib2 = LIB_LibrariesList(include_standard_parts=False)
    imported_count = lib2.import_library(exported)
    assert imported_count >= 1
    assert lib2.get_device("PrecisionRes_测试").lcsc_part == "C999999"
    assert lib2.get_simulation_model(sim.uuid).name == "SUBCKT_2P"
    assert lib2.remove_device(valid_dev.uuid) is True
    assert lib2.remove_device(valid_dev.uuid) is False


# ---------------------------------------------------------------------------
# 2. Schematic Document & Selection Control (jlceda.sch)
# ---------------------------------------------------------------------------


def test_sch_document_primitives_transforms_annotate_and_dict_roundtrip() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)

    doc = SCH_Document(name="主原理图_Sheet1", sheet_number=1)
    # R_0603 local pins: pin 1 at (-5.08, 0.0), pin 2 at (5.08, 0.0)
    # Placed at (10, 20), mirrored=True, rotation=90 CCW:
    # pin 1: dx=-5.08 -> mirror dx=+5.08, dy=0 -> CCW 90 -> (0, +5.08) -> world (10, 25.08)
    # pin 2: dx=+5.08 -> mirror dx=-5.08, dy=0 -> CCW 90 -> (0, -5.08) -> world (10, 14.92)
    r_comp = doc.place_device(
        r_dev,
        r_sym,
        designator="R?",
        x=10.0,
        y=20.0,
        rotation=90.0,
        mirrored=True,
        value="10k",
    )
    p1_world = r_comp.world_pin_position("1")
    p2_world = r_comp.world_pin_position("2")
    assert p1_world.x == pytest.approx(10.0, abs=1e-9)
    assert p1_world.y == pytest.approx(25.08, abs=1e-9)
    assert p2_world.x == pytest.approx(10.0, abs=1e-9)
    assert p2_world.y == pytest.approx(14.92, abs=1e-9)
    assert math.isclose(r_comp.pins[0].x, -5.08, abs_tol=1e-9)

    # Duplicate designator and unannotated ? designators must be allowed at placement time
    r_dup = doc.place_device(r_dev, r_sym, designator="R10", x=40.0, y=0.0, value="1k")
    r_dup2 = doc.place_device(r_dev, r_sym, designator="R10", x=60.0, y=0.0, value="2k")
    r_q2 = doc.place_device(r_dev, r_sym, designator="R?", x=80.0, y=0.0, value="4.7k")
    assert r_dup.designator == "R10" and r_dup2.designator == "R10"

    # Reject duplicate UUID on create_component
    with pytest.raises(ConflictError):
        doc.create_component(
            SCH_PrimitiveComponent(
                uuid=r_comp.uuid,
                designator="R99",
                device_uuid=r_dev.uuid,
                symbol_uuid=r_sym.uuid,
                name="dup",
                x=0.0,
                y=0.0,
                pins=[],
            )
        )

    mapping = doc.auto_annotate()
    assert r_comp.uuid in mapping and r_q2.uuid in mapping
    assert r_comp.designator != "R?" and r_q2.designator != "R?"
    assert r_comp.designator != r_q2.designator
    assert r_comp.designator != "R10" and r_q2.designator != "R10"
    assert r_dup.designator == "R10"

    # All graphic & connectivity primitives CRUD
    w = doc.create_wire([(0.0, 0.0), (10.0, 0.0)], net_name="N1")
    b = doc.create_bus([(0.0, 5.0), (10.0, 5.0)], bus_name="DATA[0..3]", members=["DATA0", "DATA1"])
    nf = doc.create_net_flag("N1", 10.0, 0.0, flag_type="NET_LABEL")
    np_ = doc.create_net_port("PORT_A", 0.0, 0.0, direction="BIDIRECTIONAL")
    j = doc.create_junction(5.0, 0.0)
    t = doc.create_text("注释文字", 2.0, 2.0)
    ln = doc.create_line((0.0, 10.0), (10.0, 10.0))
    arc = doc.create_arc((5.0, 5.0), 3.0, 0.0, 180.0)
    cir = doc.create_circle((5.0, 5.0), 2.0, filled=True)
    rect = doc.create_rectangle(0.0, 0.0, 20.0, 10.0)
    poly = doc.create_polygon([(0.0, 0.0), (4.0, 0.0), (2.0, 3.0)], filled=False)

    assert len(doc.list_primitives()) == 15
    assert doc.get_primitive(b.uuid).bus_name == "DATA[0..3]"
    assert doc.delete_primitive(poly.uuid) is True
    assert doc.delete_primitive(poly.uuid) is False
    with pytest.raises(NotFoundError):
        doc.get_primitive(poly.uuid)

    # SelectControl integration
    dmt_sel = DMT_SelectControl()
    sch_sel = SCH_SelectControl(dmt_select=dmt_sel)
    sch_sel.bind_document(doc)
    assert sch_sel.select_primitives([w.uuid, nf.uuid]) == [w.uuid, nf.uuid]
    assert sch_sel.select_primitives([np_.uuid], append=True) == [w.uuid, nf.uuid, np_.uuid]
    assert len(sch_sel.get_selected_primitives()) == 3
    selected_r10 = sch_sel.select_components(["R10"])
    assert set(selected_r10) == {r_dup.uuid, r_dup2.uuid}
    sch_sel.clear()
    assert sch_sel.get_selected_primitives() == []

    # Serialization roundtrip & empty dict handling
    raw = doc.to_dict()
    restored = SCH_Document.from_dict(raw)
    assert restored.name == "主原理图_Sheet1"
    assert len(restored.list_primitives()) == len(doc.list_primitives())
    assert restored.get_primitive(j.uuid).x == pytest.approx(5.0)
    assert restored.get_primitive(t.uuid).text == "注释文字"
    assert restored.get_primitive(ln.uuid).start == Point2D(x=0.0, y=10.0)
    assert restored.get_primitive(arc.uuid).radius == pytest.approx(3.0)
    assert restored.get_primitive(cir.uuid).filled is True
    assert restored.get_primitive(rect.uuid).width == pytest.approx(20.0)

    empty_doc = SCH_Document.from_dict({})
    assert empty_doc.list_primitives() == []


# ---------------------------------------------------------------------------
# 3. Schematic Netlist Extraction (jlceda.sch.netlist)
# ---------------------------------------------------------------------------


def test_sch_netlist_crossing_isolation_tjunction_multisheet_and_spice() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)
    vcc_dev = lib.get_device("PWR_VCC_3V3")
    vcc_sym = lib.get_symbol(vcc_dev.symbol_uuid)
    gnd_dev = lib.get_device("PWR_GND")
    gnd_sym = lib.get_symbol(gnd_dev.symbol_uuid)

    # Sheet 1: test crossing wires WITHOUT junction vs T-junction
    s1 = SCH_Document(name="Sheet1", sheet_number=1)
    # R1 pins at (-5.08, 0) and (5.08, 0) when placed at (0, 0)
    r1 = s1.place_device(r_dev, r_sym, designator="R1", x=0.0, y=0.0, value="10k")
    # R2 placed at (0, 20): pins (-5.08, 20) and (5.08, 20)
    r2 = s1.place_device(r_dev, r_sym, designator="R2", x=0.0, y=20.0, value="4.7k")

    # Wire A (horizontal): from R1 pin 2 (5.08, 0) to (25.08, 0)
    s1.create_wire([(5.08, 0.0), (25.08, 0.0)])
    # Wire B (vertical) crosses Wire A perpendicularly at (15.08, 0) WITHOUT a junction!
    # Connects R2 pin 2 (5.08, 20) -> (15.08, 20) -> (15.08, -10)
    s1.create_wire([(5.08, 20.0), (15.08, 20.0), (15.08, -10.0)])

    # T-junction test on R1 pin 1 (-5.08, 0): wire (-15, 0) -> (-5.08, 0) -> (-5.08, -10)
    # and another wire starting at T-junction (-10.0, 0) -> (-10.0, 10.0) to VCC_3V3
    s1.create_wire([(-15.0, 0.0), (-5.08, 0.0)])
    s1.create_wire([(-10.0, 0.0), (-10.0, 10.0)])
    s1.place_device(vcc_dev, vcc_sym, designator="#PWR1", x=-10.0, y=10.0)

    # Sheet-local NET_LABEL on Sheet 1
    s1.create_wire([(-5.08, 20.0), (-15.0, 20.0)])
    s1.create_net_flag("LOCAL_SIG", -15.0, 20.0, flag_type="NET_LABEL")

    # Sheet 1 NetPort for cross-sheet link + GND
    s1.create_net_port("BUS_LINK", 25.08, 0.0, direction="OUTPUT")
    s1.place_device(gnd_dev, gnd_sym, designator="#PWR2", x=15.08, y=-10.0)

    # Sheet 2: shares VCC_3V3, GND, and BUS_LINK NetPort, while LOCAL_SIG stays isolated!
    s2 = SCH_Document(name="Sheet2", sheet_number=2)
    r3 = s2.place_device(r_dev, r_sym, designator="R3", x=0.0, y=0.0, value="1k")
    # Connect R3 pin 1 (-5.08, 0) to BUS_LINK NetPort
    s2.create_wire([(-5.08, 0.0), (-15.0, 0.0)])
    s2.create_net_port("BUS_LINK", -15.0, 0.0, direction="INPUT")
    # Connect R3 pin 2 (5.08, 0) to sheet-local LOCAL_SIG (must NOT merge with Sheet1's LOCAL_SIG)
    s2.create_wire([(5.08, 0.0), (15.0, 0.0)])
    s2.create_net_flag("LOCAL_SIG", 15.0, 0.0, flag_type="NET_LABEL")

    r4 = s2.place_device(r_dev, r_sym, designator="R4", x=0.0, y=20.0, value="2.2k")
    s2.place_device(vcc_dev, vcc_sym, designator="#PWR3", x=-5.08, y=20.0)
    s2.place_device(gnd_dev, gnd_sym, designator="#PWR4", x=5.08, y=20.0)

    extractor = SCH_Netlist()
    netlist = extractor.extract([s1, s2], lib_registry=lib, schematic_name="MultiSheetDesign")

    net_map = {n.net_name: {(nd.sheet_name, nd.designator, nd.pin_number) for nd in n.nodes} for n in netlist.nets}

    # Crossing wires WITHOUT junction: R1.2 is on BUS_LINK; R2.2 is on GND — MUST NOT merge!
    assert ("Sheet1", "R1", "2") in net_map["BUS_LINK"]
    assert ("Sheet2", "R3", "1") in net_map["BUS_LINK"]
    assert ("Sheet1", "R2", "2") not in net_map["BUS_LINK"]
    assert ("Sheet1", "R2", "2") in net_map["GND"]
    assert ("Sheet2", "R4", "2") in net_map["GND"]

    # T-junction + cross-sheet VCC_3V3 merge
    assert ("Sheet1", "R1", "1") in net_map["VCC_3V3"]
    assert ("Sheet2", "R4", "1") in net_map["VCC_3V3"]

    # Sheet-local NET_LABEL isolation: R2.1 (Sheet1) and R3.2 (Sheet2) must be in separate nets
    nets_with_r2_1 = [n for n in netlist.nets if any((nd.sheet_name, nd.designator, nd.pin_number) == ("Sheet1", "R2", "1") for nd in n.nodes)]
    nets_with_r3_2 = [n for n in netlist.nets if any((nd.sheet_name, nd.designator, nd.pin_number) == ("Sheet2", "R3", "2") for nd in n.nodes)]
    assert len(nets_with_r2_1) == 1 and len(nets_with_r3_2) == 1
    assert nets_with_r2_1[0] is not nets_with_r3_2[0]
    assert ("Sheet2", "R3", "2") not in {(nd.sheet_name, nd.designator, nd.pin_number) for nd in nets_with_r2_1[0].nodes}

    # Now add explicit junction at crossing (15.08, 0) on Sheet1 -> BUS_LINK and GND must merge!
    s1_joined = SCH_Document.from_dict(s1.to_dict())
    s1_joined.create_junction(15.08, 0.0)
    joined_nl = extractor.extract([s1_joined, s2], lib_registry=lib)
    joined_pairs = [
        {(nd.sheet_name, nd.designator, nd.pin_number) for nd in n.nodes}
        for n in joined_nl.nets
    ]
    assert any(
        ("Sheet1", "R1", "2") in nodes and ("Sheet1", "R2", "2") in nodes
        for nodes in joined_pairs
    )

    # JSON & SPICE export checks
    json_str = extractor.to_json(netlist)
    parsed_json = json.loads(json_str)
    assert parsed_json["schematic_name"] == "MultiSheetDesign"

    spice_str = extractor.to_spice(netlist, lib_registry=lib)
    assert ".END" in spice_str
    # GND mapped to SPICE reference node 0
    assert " 0 " in spice_str or spice_str.splitlines()[-2].endswith(" 0")


def test_sch_netlist_conflict_detection() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)

    doc = SCH_Document(name="ConflictSheet")
    doc.place_device(r_dev, r_sym, designator="R1", x=0.0, y=0.0)
    doc.create_wire([(-5.08, 0.0), (-20.0, 0.0)])
    doc.create_net_flag("NET_ALPHA", -10.0, 0.0, flag_type="NET_LABEL")
    doc.create_net_flag("NET_BETA", -20.0, 0.0, flag_type="NET_LABEL")

    nl = SCH_Netlist().extract(doc, lib_registry=lib)
    assert len(nl.conflicts) == 1
    assert set(nl.conflicts[0].names) == {"NET_ALPHA", "NET_BETA"}


# ---------------------------------------------------------------------------
# 4. Schematic ERC (SCH_DRC)
# ---------------------------------------------------------------------------


def test_sch_erc_clean_schematic_and_nc_virtual_exclusions() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)
    vcc_dev = lib.get_device("PWR_VCC_3V3")
    vcc_sym = lib.get_symbol(vcc_dev.symbol_uuid)
    gnd_dev = lib.get_device("PWR_GND")
    gnd_sym = lib.get_symbol(gnd_dev.symbol_uuid)

    # Custom IC with INPUT, OUTPUT, POWER_IN, and NC pins
    ic_sym = LIB_Symbol(
        uuid="sym-ic-erc",
        name="TestIC",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="VCC", electrical_type=PinElectricalType.POWER_IN, x=-10.0, y=5.0),
            LIB_SymbolPin(pin_number="2", pin_name="IN", electrical_type=PinElectricalType.INPUT, x=-10.0, y=-5.0),
            LIB_SymbolPin(pin_number="3", pin_name="OUT", electrical_type=PinElectricalType.OUTPUT, x=10.0, y=5.0),
            LIB_SymbolPin(pin_number="4", pin_name="NC", electrical_type=PinElectricalType.NC, x=10.0, y=-5.0),
        ],
    )
    ic_fp = LIB_Footprint(
        uuid="fp-ic-erc",
        name="SOIC4",
        pads=[
            LIB_FootprintPad(pad_number=str(i), x=float(i * 2), y=0.0, width=0.8, height=1.2)
            for i in range(1, 5)
        ],
    )
    ic_dev = LIB_Device(
        uuid="dev-ic-erc",
        name="TestIC_Dev",
        symbol_uuid=ic_sym.uuid,
        footprint_uuid=ic_fp.uuid,
        pin_map={"1": "1", "2": "2", "3": "3", "4": "4"},
    )
    lib.register_symbol(ic_sym)
    lib.register_footprint(ic_fp)
    lib.register_device(ic_dev)

    doc = SCH_Document(name="CleanSheet")
    doc.place_device(ic_dev, ic_sym, designator="U1", x=0.0, y=0.0)
    # Connect VCC (pin 1 at -10, 5) to VCC_3V3
    doc.place_device(vcc_dev, vcc_sym, designator="#PWR1", x=-10.0, y=5.0)
    # Connect IN (pin 2 at -10, -5) and OUT (pin 3 at 10, 5) via resistors R1, R2 to GND
    doc.place_device(r_dev, r_sym, designator="R1", x=-15.08, y=-5.0)
    doc.place_device(gnd_dev, gnd_sym, designator="#PWR2", x=-20.16, y=-5.0)
    doc.place_device(r_dev, r_sym, designator="R2", x=15.08, y=5.0)
    doc.place_device(gnd_dev, gnd_sym, designator="#PWR3", x=20.16, y=5.0)
    # Note: Pin 4 (NC) is unconnected, and #PWR1..3 are virtual — neither may trigger ERC005/006/007!

    report = SCH_DRC().check(doc, lib_registry=lib, raise_on_error=True)
    assert report.passed is True
    assert report.error_count == 0
    assert report.warning_count == 0
    assert report.violations == []


def test_sch_erc_triggers_all_rules_erc001_through_erc008() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)

    # Custom symbol with OUTPUT, POWER_IN, INPUT
    sym_drv = LIB_Symbol(
        uuid="sym-drv",
        name="Driver",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="OUT", electrical_type=PinElectricalType.OUTPUT, x=0.0, y=0.0),
            LIB_SymbolPin(pin_number="2", pin_name="VDD", electrical_type=PinElectricalType.POWER_IN, x=10.0, y=0.0),
            LIB_SymbolPin(pin_number="3", pin_name="IN", electrical_type=PinElectricalType.INPUT, x=20.0, y=0.0),
        ],
    )
    fp_drv = LIB_Footprint(
        uuid="fp-drv",
        name="FP_DRV",
        pads=[
            LIB_FootprintPad(pad_number=str(i), x=float(i * 2), y=0.0, width=0.8, height=1.2)
            for i in range(1, 4)
        ],
    )
    dev_drv = LIB_Device(
        uuid="dev-drv",
        name="DrvDev",
        symbol_uuid=sym_drv.uuid,
        footprint_uuid=fp_drv.uuid,
        pin_map={"1": "1", "2": "2", "3": "3"},
    )
    lib.register_symbol(sym_drv)
    lib.register_footprint(fp_drv)
    lib.register_device(dev_drv)

    doc = SCH_Document(name="FaultySheet")
    # ERC001: duplicate designator R1
    doc.place_device(r_dev, r_sym, designator="R1", x=0.0, y=0.0)
    doc.place_device(r_dev, r_sym, designator="R1", x=0.0, y=10.0)
    # Connect R1(1) (-5.08, 0) and R1(2) (5.08, 0) to two different flags -> ERC003
    doc.create_wire([(-5.08, 0.0), (-15.0, 0.0)])
    doc.create_net_flag("FLAG_A", -10.0, 0.0, flag_type="NET_LABEL")
    doc.create_net_flag("FLAG_B", -15.0, 0.0, flag_type="NET_LABEL")

    # ERC002: unannotated ? designator
    doc.place_device(r_dev, r_sym, designator="R?", x=0.0, y=20.0)

    # ERC004: OUTPUT-OUTPUT conflict (U1.OUT and U2.OUT wired together)
    # ERC005: U1.VDD (POWER_IN) floating (ERROR), U1.IN (INPUT) floating (WARNING)
    # ERC006: single-node net on U2.VDD/U2.IN or R? pins
    doc.place_device(dev_drv, sym_drv, designator="U1", x=0.0, y=40.0)
    doc.place_device(dev_drv, sym_drv, designator="U2", x=0.0, y=50.0)
    doc.create_wire([(0.0, 40.0), (0.0, 50.0)])

    # ERC007: missing footprint on non-virtual component
    doc.create_component(
        SCH_PrimitiveComponent(
            designator="U3",
            device_uuid="missing-dev",
            symbol_uuid=r_sym.uuid,
            footprint_uuid=None,
            is_virtual=False,
            name="NoFP",
            x=100.0,
            y=0.0,
            pins=[
                SCH_PrimitivePin(
                    pin_number="1",
                    pin_name="P1",
                    electrical_type=PinElectricalType.PASSIVE,
                    x=0.0,
                    y=0.0,
                )
            ],
        )
    )

    # ERC008: dangling wire endpoint not connected to anything
    doc.create_wire([(200.0, 200.0), (220.0, 200.0)])

    erc = SCH_DRC()
    report = erc.check(doc, lib_registry=lib, raise_on_error=False)
    rule_ids = {v.rule_id for v in report.violations}
    for expected_rule in ("ERC001", "ERC002", "ERC003", "ERC004", "ERC005", "ERC006", "ERC007", "ERC008"):
        assert expected_rule in rule_ids, f"Missing expected ERC rule {expected_rule}, got {rule_ids}"

    assert report.passed is False
    assert report.error_count > 0
    assert report.warning_count > 0

    with pytest.raises(RuleCheckError):
        erc.check(doc, lib_registry=lib, raise_on_error=True)

    # Warning-only schematic should NOT raise RuleCheckError when raise_on_error=True
    warn_doc = SCH_Document(name="WarnOnly")
    warn_doc.create_wire([(50.0, 50.0), (60.0, 50.0)])  # ERC008 WARNING only
    warn_report = erc.check(warn_doc, lib_registry=lib, raise_on_error=True)
    assert warn_report.error_count == 0
    assert warn_report.warning_count >= 1
    assert warn_report.passed is True


# ---------------------------------------------------------------------------
# 5. Schematic Manufacture Data (BOM & Netlist Export)
# ---------------------------------------------------------------------------


def test_sch_manufacture_bom_grouping_exclusions_and_exports(tmp_path: Path) -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)
    vcc_dev = lib.get_device("PWR_VCC_3V3")
    vcc_sym = lib.get_symbol(vcc_dev.symbol_uuid)

    doc = SCH_Document(name="BOMSheet")
    doc.place_device(r_dev, r_sym, designator="R1", x=0.0, y=0.0, value="10kΩ")
    doc.place_device(r_dev, r_sym, designator="R2", x=0.0, y=10.0, value="10kΩ")
    doc.place_device(r_dev, r_sym, designator="R3", x=0.0, y=20.0, value="4.7kΩ")
    r_excl = doc.place_device(r_dev, r_sym, designator="R4", x=0.0, y=30.0, value="0Ω")
    r_excl.bom_exclude = True
    doc.place_device(vcc_dev, vcc_sym, designator="#PWR1", x=20.0, y=0.0)

    mfg = SCH_ManufactureData()
    bom = mfg.extract_bom(doc, lib_registry=lib)
    # Two BOM groups: 10kΩ (qty 2: R1, R2) and 4.7kΩ (qty 1: R3). R4 & #PWR1 excluded.
    assert len(bom) == 2
    by_val = {row["value"]: row for row in bom}
    assert by_val["10kΩ"]["quantity"] == 2
    assert set(by_val["10kΩ"]["designators"]) == {"R1", "R2"}
    assert by_val["4.7kΩ"]["quantity"] == 1
    assert "0Ω" not in by_val

    csv_out = tmp_path / "导出目录" / "物料清单_BOM.csv"
    csv_text = mfg.export_bom_csv(doc, lib_registry=lib, output_path=csv_out)
    assert csv_out.exists()
    assert csv_out.read_text(encoding="utf-8") == csv_text
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(rows) == 2

    json_nl = mfg.export_netlist(doc, lib_registry=lib, fmt="json")
    assert "nets" in json.loads(json_nl)
    spice_nl = mfg.export_netlist(doc, lib_registry=lib, fmt="spice")
    assert ".END" in spice_nl

    with pytest.raises(ValidationError):
        mfg.export_netlist(doc, lib_registry=lib, fmt="xml")
