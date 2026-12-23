"""Unit and boundary tests for jlceda.sch."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jlceda.core import ConflictError, NotFoundError, Point2D, RuleCheckError, StateError, ValidationError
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


def _wire_pin_to(doc: SCH_Document, comp: SCH_PrimitiveComponent, pin_num: str, target: tuple[float, float]) -> None:
    p = comp.world_pin_position(pin_num)
    doc.create_wire([(p.x, p.y), target])


def test_primitives_crud_transform_annotation_and_roundtrip() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)

    doc = SCH_Document(name="MainSheet", sheet_number=1)
    # Place unannotated and duplicate designators without failing placement
    r_q1 = doc.place_device(r_dev, r_sym, "R?", x=10.0, y=20.0, rotation=90.0, mirrored=False, value="4.7k")
    r_q2 = doc.place_device(r_dev, r_sym, "R?", x=30.0, y=20.0, rotation=0.0, mirrored=True)
    r_1 = doc.place_device(r_dev, r_sym, "R1", x=50.0, y=20.0)
    r_1_dup = doc.place_device(r_dev, r_sym, "R1", x=70.0, y=20.0)
    assert r_1_dup.designator == "R1"

    # Pin 1 is (-5.08, 0.0). Rotated 90 CCW -> (0.0, -5.08), translated by (10, 20) -> (10.0, 14.92)
    p1_rot = r_q1.world_pin_position("1")
    assert p1_rot.x == pytest.approx(10.0)
    assert p1_rot.y == pytest.approx(14.92)
    # Mirrored across vertical axis -> (+5.08, 0.0), translated by (30, 20) -> (35.08, 20.0)
    p1_mir = r_q2.world_pin_position("1")
    assert p1_mir.x == pytest.approx(35.08)
    assert p1_mir.y == pytest.approx(20.0)

    # Duplicate uuid rejected with ConflictError
    with pytest.raises(ConflictError):
        doc.create_component(r_1.model_copy())

    # Other primitive types
    w = doc.create_wire([(0.0, 0.0), (10.0, 0.0)])
    doc.create_bus([(0.0, 5.0), (10.0, 5.0)], "DATA[0..3]", ["DATA0", "DATA1"])
    doc.create_net_flag("SIG", 0.0, 0.0)
    doc.create_net_port("PORT_A", 10.0, 0.0)
    doc.create_junction(5.0, 0.0)
    doc.create_text("标题文本", 0.0, 10.0)
    doc.create_line((0.0, 12.0), (10.0, 12.0))
    doc.create_arc((5.0, 5.0), 2.0, 0.0, 180.0)
    doc.create_circle((5.0, 5.0), 1.5, filled=True)
    doc.create_rectangle(0.0, 0.0, 20.0, 10.0)
    doc.create_polygon([(0.0, 0.0), (5.0, 0.0), (2.5, 4.0)])

    assert len(doc.list_primitives("component")) == 4
    assert len(doc.list_primitives("wire")) == 1
    assert doc.get_primitive(w.uuid).uuid == w.uuid
    assert doc.delete_primitive(w.uuid) is True
    assert doc.delete_primitive(w.uuid) is False

    # Auto-annotate assigns R2, R3 while preserving existing R1
    annotated = doc.auto_annotate()
    assert annotated == {r_q1.uuid: "R2", r_q2.uuid: "R3"}
    assert r_1.designator == "R1"

    # Serialization roundtrip and empty dict handling
    restored = SCH_Document.from_dict(doc.to_dict())
    assert restored.name == "MainSheet"
    assert len(restored.list_primitives()) == len(doc.list_primitives())
    assert SCH_Document.from_dict({}).name == "Sheet1"

    # Validation errors
    with pytest.raises(ValidationError):
        doc.create_wire([(0.0, 0.0), (0.0, 0.0)])
    with pytest.raises(ValidationError):
        doc.create_wire([(0.0, 0.0)])
    with pytest.raises(ValidationError):
        doc.create_net_flag("BAD", 0.0, 0.0, flag_type="INVALID")
    with pytest.raises(NotFoundError):
        doc.get_primitive("missing-uuid")


def test_sch_select_control() -> None:
    dmt_sel = DMT_SelectControl()
    sel = SCH_SelectControl(dmt_sel)
    with pytest.raises(StateError):
        sel.select_components()

    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)
    doc = SCH_Document(name="Sheet1")
    r1 = doc.place_device(r_dev, r_sym, "R1", 0.0, 0.0)
    r2 = doc.place_device(r_dev, r_sym, "R2", 20.0, 0.0)
    w = doc.create_wire([(0.0, 0.0), (10.0, 0.0)])

    sel.bind_document(doc)
    assert dmt_sel.get_active_document_uuid() == doc.doc_uuid
    assert sel.select_primitives([r1.uuid]) == [r1.uuid]
    assert sel.select_primitives([w.uuid], append=True) == [r1.uuid, w.uuid]
    assert len(sel.get_selected_primitives()) == 2

    assert sel.select_components(["R2"]) == [r2.uuid]
    assert sel.select_components() == [r1.uuid, r2.uuid]
    sel.clear()
    assert sel.get_selected_primitives() == []

    with pytest.raises(NotFoundError):
        sel.select_primitives(["unknown-uuid"])


def test_t_junction_vs_non_junction_crossing_and_multisheet_netlist() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)

    # Sheet 1: crossing perpendicular wires WITHOUT junction must stay isolated
    s1 = SCH_Document(name="Sheet1", sheet_number=1)
    r1 = s1.place_device(r_dev, r_sym, "R1", x=0.0, y=5.0)   # pin1=(-5.08,5), pin2=(5.08,5)
    r2 = s1.place_device(r_dev, r_sym, "R2", x=20.0, y=5.0)  # pin1=(14.92,5), pin2=(25.08,5)
    r3 = s1.place_device(r_dev, r_sym, "R3", x=10.0, y=0.0, rotation=90.0)   # pin1=(10,-5.08), pin2=(10,5.08)
    r4 = s1.place_device(r_dev, r_sym, "R4", x=10.0, y=15.0, rotation=90.0)  # pin1=(10,9.92), pin2=(10,20.08)

    # Horizontal wire connects R1.2 (5.08, 5) to R2.1 (14.92, 5) passing through (10, 5)
    s1.create_wire([(5.08, 5.0), (14.92, 5.0)])
    # Vertical wire crosses at (10, 5) WITHOUT endpoint or junction: R3.2 (10, 5.08) — wait, put R3 lower so crossing is interior
    s1.delete_primitive(r3.uuid)
    r3 = s1.place_device(r_dev, r_sym, "R3", x=10.0, y=-5.0, rotation=90.0)  # pin2=(10, 0.08)
    s1.create_wire([(10.0, 0.08), (10.0, 9.92)])

    netlist_no_junc = SCH_Netlist().extract(s1, lib)
    nets_map_no_junc = {n.net_name: {(nd.designator, nd.pin_number) for nd in n.nodes} for n in netlist_no_junc.nets}
    assert ("R1", "2") in nets_map_no_junc["NET_R1_2"]
    assert ("R2", "1") in nets_map_no_junc["NET_R1_2"]
    assert ("R3", "2") not in nets_map_no_junc["NET_R1_2"]
    assert ("R4", "1") not in nets_map_no_junc["NET_R1_2"]

    # Add explicit junction at (10, 5) -> now they MUST merge
    junc = s1.create_junction(10.0, 5.0)
    netlist_with_junc = SCH_Netlist().extract(s1, lib)
    nets_map_junc = {n.net_name: {(nd.designator, nd.pin_number) for nd in n.nodes} for n in netlist_with_junc.nets}
    assert nets_map_junc["NET_R1_2"] == {("R1", "2"), ("R2", "1"), ("R3", "2"), ("R4", "1")}

    # Remove junction and test T-junction: wire endpoint landing on horizontal segment
    s1.delete_primitive(junc.uuid)
    # Create a new doc with T-junction (endpoint on segment) + multi-sheet NetPort + PWR_VCC_3V3/GND + local label isolation
    sheet_a = SCH_Document(name="PowerSheet", sheet_number=1)
    sheet_b = SCH_Document(name="LoadSheet", sheet_number=2)

    ldo_dev = lib.get_device("AMS1117-3.3")
    ldo_sym = lib.get_symbol(ldo_dev.symbol_uuid)
    c_dev = lib.get_device("C_0603")
    c_sym = lib.get_symbol(c_dev.symbol_uuid)
    vcc_dev = lib.get_device("PWR_VCC_3V3")
    vcc_sym = lib.get_symbol(vcc_dev.symbol_uuid)
    gnd_dev = lib.get_device("PWR_GND")
    gnd_sym = lib.get_symbol(gnd_dev.symbol_uuid)

    u1 = sheet_a.place_device(ldo_dev, ldo_sym, "U1", x=20.0, y=20.0)
    c1 = sheet_a.place_device(c_dev, c_sym, "C1", x=40.0, y=10.0)
    # U1.VOUT=(27.62, 20), wire to (40, 20), T-junction from C1.1=(34.92, 10) up to (34.92, 20)
    sheet_a.create_wire([(27.62, 20.0), (45.0, 20.0)])
    sheet_a.create_wire([(34.92, 10.0), (34.92, 20.0)])  # T-junction on horizontal wire!
    sheet_a.place_device(vcc_dev, vcc_sym, "PWR1", x=45.0, y=20.0)
    sheet_a.place_device(gnd_dev, gnd_sym, "PWR2", x=20.0, y=14.92)  # U1.GND
    sheet_a.create_wire([(45.08, 10.0), (50.0, 10.0)])
    sheet_a.place_device(gnd_dev, gnd_sym, "PWR3", x=50.0, y=10.0)
    # U1.VIN=(12.38, 20.0) connected via NetPort VIN_5V
    sheet_a.create_net_port("VIN_5V", 12.38, 20.0, direction="INPUT")
    # Local label SIG_LOCAL on Sheet 1
    ra = sheet_a.place_device(r_dev, r_sym, "R10", x=0.0, y=0.0)
    sheet_a.create_net_flag("SIG_LOCAL", ra.world_pin_position("1").x, ra.world_pin_position("1").y)
    sheet_a.create_net_flag("SIG_LOCAL", ra.world_pin_position("2").x, ra.world_pin_position("2").y)

    # Sheet 2: R11 connected to PWR_VCC_3V3 and PWR_GND, plus NetPort VIN_5V, plus same-named local label SIG_LOCAL (must NOT merge across sheets)
    r11 = sheet_b.place_device(r_dev, r_sym, "R11", x=20.0, y=20.0)
    sheet_b.place_device(vcc_dev, vcc_sym, "PWR4", x=r11.world_pin_position("1").x, y=r11.world_pin_position("1").y)
    sheet_b.place_device(gnd_dev, gnd_sym, "PWR5", x=r11.world_pin_position("2").x, y=r11.world_pin_position("2").y)

    r12 = sheet_b.place_device(r_dev, r_sym, "R12", x=20.0, y=40.0)
    sheet_b.create_net_port("VIN_5V", r12.world_pin_position("1").x, r12.world_pin_position("1").y, direction="OUTPUT")
    sheet_b.create_net_flag("SIG_LOCAL", r12.world_pin_position("2").x, r12.world_pin_position("2").y)

    r13 = sheet_b.place_device(r_dev, r_sym, "R13", x=50.0, y=40.0)
    sheet_b.create_net_flag("SIG_LOCAL", r13.world_pin_position("1").x, r13.world_pin_position("1").y)
    sheet_b.place_device(gnd_dev, gnd_sym, "PWR6", x=r13.world_pin_position("2").x, y=r13.world_pin_position("2").y)

    netlist = SCH_Netlist().extract([sheet_a, sheet_b], lib, schematic_name="PowerDemo")
    by_name = {n.net_name: n for n in netlist.nets}

    assert "VCC_3V3" in by_name
    assert by_name["VCC_3V3"].is_power is True
    assert {(n.designator, n.pin_number) for n in by_name["VCC_3V3"].nodes} == {
        ("U1", "2"),
        ("C1", "1"),
        ("R11", "1"),
    }

    assert "GND" in by_name
    assert by_name["GND"].is_power is True
    assert {(n.designator, n.pin_number) for n in by_name["GND"].nodes} == {
        ("U1", "1"),
        ("C1", "2"),
        ("R11", "2"),
        ("R13", "2"),
    }

    assert {(n.designator, n.pin_number) for n in by_name["VIN_5V"].nodes} == {
        ("U1", "3"),
        ("R12", "1"),
    }

    # Same-sheet local labels did NOT merge across Sheet 1 and Sheet 2
    sig_nets = [n for n in netlist.nets if n.net_name == "SIG_LOCAL"]
    assert len(sig_nets) == 2

    # ERC passes cleanly on this design!
    erc = SCH_DRC().check([sheet_a, sheet_b], lib_registry=lib, raise_on_error=True)
    assert erc.passed is True
    assert erc.error_count == 0
    assert erc.warning_count == 0


def test_spice_json_and_bom_exports(tmp_path: Path) -> None:
    lib = LIB_LibrariesList()
    sim = LIB_SimulationModel(
        name="R_SUB",
        model_type="SPICE_SUBCKT",
        spice_text=".SUBCKT R_SUB 1 2\nRINT 1 2 10k\n.ENDS",
        pin_order=["1", "2"],
    )
    lib.register_simulation_model(sim)
    r_sym = lib.get_symbol("std-sym-r-0603")
    fp_0603 = lib.get_footprint("std-fp-0603")
    r_sub_dev = LIB_Device(
        name="R_SIM",
        lcsc_part="C99999",
        classification=LIB_Classification.RESISTOR,
        symbol_uuid=r_sym.uuid,
        footprint_uuid=fp_0603.uuid,
        pin_map={"1": "1", "2": "2"},
        simulation_model_uuid=sim.uuid,
        attributes={"value": "10k"},
    )
    lib.register_device(r_sub_dev)

    r_std = lib.get_device("R_0603")
    vcc_dev = lib.get_device("PWR_VCC_3V3")
    vcc_sym = lib.get_symbol(vcc_dev.symbol_uuid)
    gnd_dev = lib.get_device("PWR_GND")
    gnd_sym = lib.get_symbol(gnd_dev.symbol_uuid)

    doc = SCH_Document(name="ExportSheet")
    r1 = doc.place_device(r_std, r_sym, "R1", x=0.0, y=0.0, value="10k")
    r2 = doc.place_device(r_std, r_sym, "R2", x=0.0, y=10.0, value="10k")
    r3 = doc.place_device(r_sub_dev, r_sym, "R3", x=0.0, y=20.0, value="10k")
    r_excl = doc.place_device(r_std, r_sym, "R4", x=0.0, y=30.0, attributes={"bom_exclude": True})
    doc.place_device(vcc_dev, vcc_sym, "PWR1", x=r1.world_pin_position("1").x, y=r1.world_pin_position("1").y)
    doc.place_device(vcc_dev, vcc_sym, "PWR2", x=r2.world_pin_position("1").x, y=r2.world_pin_position("1").y)
    doc.place_device(vcc_dev, vcc_sym, "PWR3", x=r3.world_pin_position("1").x, y=r3.world_pin_position("1").y)
    doc.place_device(gnd_dev, gnd_sym, "PWR4", x=r1.world_pin_position("2").x, y=r1.world_pin_position("2").y)
    doc.place_device(gnd_dev, gnd_sym, "PWR5", x=r2.world_pin_position("2").x, y=r2.world_pin_position("2").y)
    doc.place_device(gnd_dev, gnd_sym, "PWR6", x=r3.world_pin_position("2").x, y=r3.world_pin_position("2").y)
    doc.place_device(gnd_dev, gnd_sym, "PWR7", x=r_excl.world_pin_position("1").x, y=r_excl.world_pin_position("1").y)
    doc.place_device(gnd_dev, gnd_sym, "PWR8", x=r_excl.world_pin_position("2").x, y=r_excl.world_pin_position("2").y)

    mfg = SCH_ManufactureData()
    bom = mfg.extract_bom(doc, lib)
    # Virtual power symbols and bom_exclude=True excluded; R1 and R2 grouped together; R3 separate due to lcsc_part
    assert len(bom) == 2
    assert bom[0]["designators"] == ["R1", "R2"]
    assert bom[0]["quantity"] == 2
    assert bom[1]["designators"] == ["R3"]

    csv_path = tmp_path / "bom.csv"
    csv_text = mfg.export_bom_csv(doc, lib, output_path=csv_path)
    assert csv_path.read_text(encoding="utf-8") == csv_text
    assert "R1, R2" in csv_text
    assert "PWR" not in csv_text
    assert "R4" not in csv_text

    json_text = mfg.export_netlist(doc, lib, fmt="json")
    parsed = json.loads(json_text)
    assert len(parsed["nets"]) == 2

    spice_text = mfg.export_netlist(doc, lib, fmt="spice")
    assert ".SUBCKT R_SUB 1 2" in spice_text
    assert "R1 VCC_3V3 0 10k" in spice_text
    assert "X_R3 VCC_3V3 0 R_SUB" in spice_text
    assert spice_text.strip().endswith(".END")

    with pytest.raises(ValidationError):
        mfg.export_netlist(doc, lib, fmt="xml")


def test_erc_rules_001_through_008() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)
    drc = SCH_DRC()

    # Custom IC symbol with OUTPUT, POWER_OUT, POWER_IN, INPUT, NC
    ic_sym = LIB_Symbol(
        name="TEST_IC_SYM",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="OUT1", electrical_type=PinElectricalType.OUTPUT, x=0.0, y=0.0),
            LIB_SymbolPin(pin_number="2", pin_name="OUT2", electrical_type=PinElectricalType.OUTPUT, x=10.0, y=0.0),
            LIB_SymbolPin(pin_number="3", pin_name="POUT", electrical_type=PinElectricalType.POWER_OUT, x=20.0, y=0.0),
            LIB_SymbolPin(pin_number="4", pin_name="VCC", electrical_type=PinElectricalType.POWER_IN, x=30.0, y=0.0),
            LIB_SymbolPin(pin_number="5", pin_name="IN1", electrical_type=PinElectricalType.INPUT, x=40.0, y=0.0),
            LIB_SymbolPin(pin_number="6", pin_name="NC_PIN", electrical_type=PinElectricalType.NC, x=50.0, y=0.0),
        ],
    )
    ic_fp = LIB_Footprint(
        name="TEST_IC_FP",
        pads=[LIB_FootprintPad(pad_number=str(i), x=float(i), y=0.0, width=0.5, height=0.5) for i in range(1, 7)],
    )
    lib.register_symbol(ic_sym)
    lib.register_footprint(ic_fp)
    ic_dev = LIB_Device(
        name="TEST_IC",
        classification=LIB_Classification.IC,
        symbol_uuid=ic_sym.uuid,
        footprint_uuid=ic_fp.uuid,
        pin_map={str(i): str(i) for i in range(1, 7)},
    )
    lib.register_device(ic_dev)

    # ERC001 + ERC002 + ERC003 + ERC004 + ERC005 + ERC006 + ERC007 + ERC008
    doc = SCH_Document(name="FaultySheet")
    # ERC001: duplicate R1
    r1a = doc.place_device(r_dev, r_sym, "R1", x=0.0, y=0.0)
    r1b = doc.place_device(r_dev, r_sym, "R1", x=0.0, y=10.0)
    # ERC002: unannotated R?
    rq = doc.place_device(r_dev, r_sym, "R?", x=0.0, y=20.0)
    # Connect R1a.1 -> R1b.1 with conflicting net labels (ERC003)
    p1a = r1a.world_pin_position("1")
    p1b = r1b.world_pin_position("1")
    doc.create_wire([(p1a.x, p1a.y), (p1b.x, p1b.y)])
    doc.create_net_flag("NET_A", p1a.x, p1a.y)
    doc.create_net_flag("NET_B", p1b.x, p1b.y)
    # Connect R1a.2, R1b.2, Rq.1, Rq.2 so only specific single-node net triggers ERC006
    r_single = doc.place_device(r_dev, r_sym, "R9", x=80.0, y=80.0)
    doc.create_wire([(r_single.world_pin_position("1").x, r_single.world_pin_position("1").y), (60.0, 80.0)])  # ERC008 dangling + ERC006 single-node

    # Place TEST_IC: short OUT1 and OUT2 (ERC004), leave VCC (ERC005 ERROR), IN1 (ERC005 WARNING), NC_PIN (ignored)
    u1 = doc.place_device(ic_dev, ic_sym, "U1", x=0.0, y=50.0)
    _wire_pin_to(doc, u1, "1", (10.0, 50.0))  # OUT1 to OUT2 -> ERC004
    # Connect POUT (pin 3) to Rq.1 so POUT isn't single-node
    doc.create_wire([(20.0, 50.0), (rq.world_pin_position("1").x, rq.world_pin_position("1").y)])
    doc.create_wire([(rq.world_pin_position("2").x, rq.world_pin_position("2").y), (r1a.world_pin_position("2").x, r1a.world_pin_position("2").y)])
    doc.create_wire([(r1a.world_pin_position("2").x, r1a.world_pin_position("2").y), (r1b.world_pin_position("2").x, r1b.world_pin_position("2").y)])

    # ERC007: physical component with footprint_uuid=None
    no_fp_comp = SCH_PrimitiveComponent(
        designator="U2",
        device_uuid=ic_dev.uuid,
        symbol_uuid=ic_sym.uuid,
        footprint_uuid=None,
        is_virtual=False,
        name="NO_FP_PART",
        x=120.0,
        y=0.0,
        pins=[
            SCH_PrimitivePin(
                pin_number="1",
                pin_name="P1",
                electrical_type=PinElectricalType.NC,
                x=0.0,
                y=0.0,
            )
        ],
    )
    doc.create_component(no_fp_comp)

    # Virtual power symbol placed standalone -> exempt from ERC005, ERC006, ERC007
    vcc_dev = lib.get_device("PWR_VCC_3V3")
    vcc_sym = lib.get_symbol(vcc_dev.symbol_uuid)
    doc.place_device(vcc_dev, vcc_sym, "PWR1", x=200.0, y=200.0)

    report = drc.check(doc, lib_registry=lib)
    assert report.passed is False
    rule_ids = {v.rule_id for v in report.violations}
    assert {"ERC001", "ERC002", "ERC003", "ERC004", "ERC005", "ERC006", "ERC007", "ERC008"} <= rule_ids

    erc005_violations = [v for v in report.violations if v.rule_id == "ERC005"]
    assert any(v.severity == ErcSeverity.ERROR and "VCC" in v.message for v in erc005_violations)
    assert any(v.severity == ErcSeverity.WARNING and "IN1" in v.message for v in erc005_violations)
    assert not any("NC_PIN" in v.message for v in erc005_violations)
    assert not any("PWR1" in v.designators for v in report.violations)
    assert not any(v.rule_id == "ERC007" and "PWR1" in v.designators for v in report.violations)

    with pytest.raises(RuleCheckError):
        drc.check(doc, lib_registry=lib, raise_on_error=True)

    # Also verify OUTPUT + POWER_OUT conflict
    doc2 = SCH_Document(name="DriverConflict")
    u_drv = doc2.place_device(ic_dev, ic_sym, "U10", x=0.0, y=0.0)
    doc2.create_wire([(0.0, 0.0), (20.0, 0.0)])  # OUT1 (0,0) + OUT2 (10,0) + POUT (20,0)
    rep2 = drc.check(doc2, lib_registry=lib)
    assert any(v.rule_id == "ERC004" for v in rep2.violations)
