"""Tests for expanded standard library, built-in SPICE models, and bus member connectivity."""

from __future__ import annotations

from jlceda.lib.registry import LIB_LibrariesList
from jlceda.sch.document import SCH_Document
from jlceda.sch.netlist import SCH_Netlist


def test_expanded_standard_library_and_builtin_spice_models() -> None:
    lib = LIB_LibrariesList(include_standard_parts=True)
    expected_new = [
        "R_0402",
        "C_0402",
        "R_0805",
        "C_0805",
        "NMOS_2N7002",
        "NPN_S8050",
        "OPAMP_LM358",
        "SW_TACT_2P",
        "XTAL_3225",
        "PWR_VCC_5V",
    ]
    for name in expected_new:
        dev = lib.get_device(name)
        assert lib.validate_device_mapping(dev.uuid) == []

    # Built-in diode/LED/transistor/op-amp emit real SPICE .MODEL / .SUBCKT cards
    doc = SCH_Document(name="SpiceStd")
    led = lib.get_device("LED_0603")
    diode = lib.get_device("D_SOD123")
    nmos = lib.get_device("NMOS_2N7002")
    lm358 = lib.get_device("OPAMP_LM358")

    doc.place_device(led, lib.get_symbol(led.symbol_uuid), "D1", 0.0, 0.0)
    doc.place_device(diode, lib.get_symbol(diode.symbol_uuid), "D2", 20.0, 0.0)
    doc.place_device(nmos, lib.get_symbol(nmos.symbol_uuid), "Q1", 40.0, 0.0)
    doc.place_device(lm358, lib.get_symbol(lm358.symbol_uuid), "U1", 60.0, 0.0)

    nl = SCH_Netlist().extract(doc, lib_registry=lib)
    spice = SCH_Netlist().to_spice(nl, lib_registry=lib)
    assert ".MODEL LED_GREEN D(" in spice
    assert ".MODEL D1N5819W D(" in spice
    assert ".MODEL M2N7002 NMOS(" in spice
    assert ".SUBCKT LM358 " in spice
    assert "D1 " in spice and "LED_GREEN" in spice
    assert "Q1 " in spice and "M2N7002" in spice
    assert "X_U1 " in spice and "LM358" in spice


def test_sch_primitive_bus_connects_matching_members_without_shorting_distinct_nets() -> None:
    lib = LIB_LibrariesList(include_standard_parts=True)
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)

    doc = SCH_Document(name="BusSheet")
    # Two resistors on left/right connected only via separate bus trunks named DATA[0..1]
    r1 = doc.place_device(r_dev, r_sym, "R1", 5.08, 0.0)
    r2 = doc.place_device(r_dev, r_sym, "R2", 5.08, 20.0)
    r3 = doc.place_device(r_dev, r_sym, "R3", 35.08, 0.0)
    r4 = doc.place_device(r_dev, r_sym, "R4", 35.08, 20.0)

    doc.create_bus([(15.0, 0.0), (15.0, 20.0)], bus_name="DATA[0..1]", members=["D0", "D1"])
    doc.create_bus([(25.0, 0.0), (25.0, 20.0)], bus_name="DATA[0..1]", members=["D0", "D1"])

    # Connect R1.2 -> left bus as D0, R2.2 -> left bus as D1
    doc.create_wire([r1.world_pin_position("2"), (15.0, 0.0)], net_name="D0")
    doc.create_wire([r2.world_pin_position("2"), (15.0, 20.0)], net_name="D1")
    # Connect right bus -> R3.1 as D0, right bus -> R4.1 as D1
    doc.create_wire([(25.0, 0.0), r3.world_pin_position("1")], net_name="D0")
    doc.create_wire([(25.0, 20.0), r4.world_pin_position("1")], net_name="D1")

    nl = SCH_Netlist().extract(doc, lib_registry=lib)
    net_map = {n.net_name: {(nd.designator, nd.pin_number) for nd in n.nodes} for n in nl.nets}

    assert {("R1", "2"), ("R3", "1")} <= net_map["D0"]
    assert {("R2", "2"), ("R4", "1")} <= net_map["D1"]
    assert ("R2", "2") not in net_map["D0"]
    assert ("R1", "2") not in net_map["D1"]
