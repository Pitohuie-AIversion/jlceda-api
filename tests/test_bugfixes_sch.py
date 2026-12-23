"""Targeted regression tests for schematic bugfixes."""

from __future__ import annotations

import pytest

from jlceda.core import ValidationError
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
from jlceda.sch import SCH_DRC, SCH_Document, SCH_ManufactureData, SCH_Netlist


def test_power_rail_heuristic_suppresses_erc006() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)

    rails = ["1V8", "2V5", "3V3", "5V", "12V", "VBUS", "VBAT", "VCC_IO", "VDDA", "VSS", "AGND", "GND_DIG"]
    doc = SCH_Document(name="PowerRails")
    for idx, rail in enumerate(rails):
        r = doc.place_device(r_dev, r_sym, f"R{idx + 1}", x=0.0, y=idx * 10.0)
        p1 = r.world_pin_position("1")
        p2 = r.world_pin_position("2")
        doc.create_net_flag(rail, p1.x, p1.y, flag_type="NET_LABEL")
        doc.create_net_flag("GND", p2.x, p2.y, flag_type="GND")

    nl = SCH_Netlist().extract(doc, lib_registry=lib)
    by_name = {n.net_name: n for n in nl.nets}
    for rail in rails:
        assert by_name[rail].is_power is True, f"Expected {rail!r} to be marked is_power=True"

    report = SCH_DRC().check(doc, lib_registry=lib, netlist=nl)
    assert [v for v in report.violations if v.rule_id == "ERC006"] == []

    # Non-power signal label must still trigger ERC006
    sig_r = doc.place_device(r_dev, r_sym, "R99", x=40.0, y=0.0)
    p1 = sig_r.world_pin_position("1")
    p2 = sig_r.world_pin_position("2")
    doc.create_net_flag("SPI_MOSI", p1.x, p1.y, flag_type="NET_LABEL")
    doc.create_net_flag("GND", p2.x, p2.y, flag_type="GND")
    report_sig = SCH_DRC().check(doc, lib_registry=lib)
    erc006_nets = [v.net_name for v in report_sig.violations if v.rule_id == "ERC006"]
    assert erc006_nets == ["SPI_MOSI"]


def test_to_spice_omits_raw_ibis_and_maps_gnd_to_zero() -> None:
    lib = LIB_LibrariesList()
    sym = LIB_Symbol(
        uuid="sym-ibis-test",
        name="SYM_IBIS",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="IO", x=-5.0, y=0.0),
            LIB_SymbolPin(pin_number="2", pin_name="GND", x=5.0, y=0.0),
        ],
    )
    fp = LIB_Footprint(
        uuid="fp-ibis-test",
        name="FP_IBIS",
        pads=[
            LIB_FootprintPad(pad_number="1", x=-1.0, y=0.0, width=0.8, height=0.8),
            LIB_FootprintPad(pad_number="2", x=1.0, y=0.0, width=0.8, height=0.8),
        ],
    )
    ibis = LIB_SimulationModel(
        uuid="sim-ibis-test",
        name="IBIS_BUFFER",
        model_type="IBIS",
        spice_text="[IBIS Ver] 5.0\n[Component] TEST_BUF",
        pin_order=["1", "2"],
    )
    lib.register_symbol(sym)
    lib.register_footprint(fp)
    lib.register_simulation_model(ibis)
    dev = LIB_Device(
        uuid="dev-ibis-test",
        name="IBIS_DEV",
        classification=LIB_Classification.IC,
        symbol_uuid=sym.uuid,
        footprint_uuid=fp.uuid,
        pin_map={"1": "1", "2": "2"},
        simulation_model_uuid=ibis.uuid,
        attributes={"value": "IBIS_DEV"},
    )
    lib.register_device(dev)

    doc = SCH_Document(name="IbisSpice")
    u1 = doc.place_device(dev, sym, "U1", x=0.0, y=0.0)
    gnd = u1.world_pin_position("2")
    doc.create_net_flag("GND", gnd.x, gnd.y, flag_type="GND")

    extractor = SCH_Netlist()
    nl = extractor.extract(doc, lib_registry=lib)
    spice = extractor.to_spice(nl, lib_registry=lib)
    assert "* IBIS model omitted: IBIS_BUFFER" in spice
    assert "[IBIS Ver]" not in spice
    assert "[Component]" not in spice
    assert " 0 " in spice
    assert spice.strip().endswith(".END")


def test_erc007_checks_overridden_footprint_uuid() -> None:
    lib = LIB_LibrariesList()
    sym = LIB_Symbol(
        uuid="sym-4p-ov",
        name="SYM_4P_OV",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(pin_number=str(i), pin_name=f"P{i}", electrical_type=PinElectricalType.PASSIVE, x=float(i * 5), y=0.0)
            for i in range(1, 5)
        ],
    )
    fp_4p = LIB_Footprint(
        uuid="fp-4p-ov",
        name="FP_4P_OV",
        pads=[LIB_FootprintPad(pad_number=str(i), x=float(i), y=0.0, width=0.5, height=0.5) for i in range(1, 5)],
    )
    lib.register_symbol(sym)
    lib.register_footprint(fp_4p)
    dev = LIB_Device(
        uuid="dev-4p-ov",
        name="DEV_4P_OV",
        classification=LIB_Classification.IC,
        symbol_uuid=sym.uuid,
        footprint_uuid=fp_4p.uuid,
        pin_map={str(i): str(i) for i in range(1, 5)},
    )
    lib.register_device(dev)

    doc = SCH_Document(name="OverrideSheet")
    u1 = doc.place_device(dev, sym, "U1", x=0.0, y=0.0)
    # Override to incompatible 2-pad footprint (0603_SMD)
    u1.footprint_uuid = lib.get_footprint("0603_SMD").uuid
    report = SCH_DRC().check(doc, lib_registry=lib)
    erc007 = [v for v in report.violations if v.rule_id == "ERC007"]
    assert len(erc007) == 1
    assert "0603_SMD" in erc007[0].message
    assert "U1" in erc007[0].designators

    # Override to unregistered footprint_uuid
    u1.footprint_uuid = "unregistered-override-fp"
    report_missing = SCH_DRC().check(doc, lib_registry=lib)
    erc007_missing = [v for v in report_missing.violations if v.rule_id == "ERC007"]
    assert len(erc007_missing) == 1
    assert "unregistered-override-fp" in erc007_missing[0].message

    # Restore original footprint -> no ERC007
    u1.footprint_uuid = fp_4p.uuid
    report_ok = SCH_DRC().check(doc, lib_registry=lib)
    assert [v for v in report_ok.violations if v.rule_id == "ERC007"] == []


def test_place_device_rejects_mismatched_symbol_and_auto_annotate_multipart() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)
    ldo_dev = lib.get_device("AMS1117-3.3")
    ldo_sym = lib.get_symbol(ldo_dev.symbol_uuid)

    doc = SCH_Document(name="PlaceAndAnnotate")
    with pytest.raises(ValidationError):
        doc.place_device(r_dev, ldo_sym, "R1", x=0.0, y=0.0)

    u1a = doc.place_device(ldo_dev, ldo_sym, "U1A", x=0.0, y=0.0)
    u2b = doc.place_device(ldo_dev, ldo_sym, "U2B", x=20.0, y=0.0)
    uq = doc.place_device(ldo_dev, ldo_sym, "U?", x=40.0, y=0.0)
    rq = doc.place_device(r_dev, r_sym, "R?", x=60.0, y=0.0)

    assigned = doc.auto_annotate()
    assert u1a.designator == "U1A"
    assert u2b.designator == "U2B"
    assert assigned == {uq.uuid: "U3", rq.uuid: "R1"}
    assert uq.designator == "U3"
    assert rq.designator == "R1"


def test_extract_bom_separates_mpn_and_natural_sorts_designators() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)

    doc = SCH_Document(name="BomBugfix")
    doc.place_device(r_dev, r_sym, "R10", x=0.0, y=0.0, value="10k", attributes={"mpn": "MPN_A"})
    doc.place_device(r_dev, r_sym, "R2", x=0.0, y=10.0, value="10k", attributes={"mpn": "MPN_A"})
    doc.place_device(r_dev, r_sym, "R3", x=0.0, y=20.0, value="10k", attributes={"mpn": "MPN_B"})

    rows = SCH_ManufactureData().extract_bom(doc, lib_registry=lib)
    assert len(rows) == 2
    assert rows[0]["designators"] == ["R2", "R10"]
    assert rows[0]["designator"] == "R2, R10"
    assert rows[0]["mpn"] == "MPN_A"
    assert rows[0]["quantity"] == 2
    assert rows[1]["designators"] == ["R3"]
    assert rows[1]["mpn"] == "MPN_B"
    assert rows[1]["quantity"] == 1
