"""Unit and boundary tests for jlceda.lib."""

from __future__ import annotations

import pytest
from pydantic import ValidationError as PydanticValidationError

from jlceda.core import ConflictError, NotFoundError, ValidationError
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


def test_standard_parts_and_virtual_power_symbols() -> None:
    lib = LIB_LibrariesList()
    expected_names = [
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
    for name in expected_names:
        dev = lib.get_device(name)
        assert dev.name == name
        assert lib.validate_device_mapping(dev.uuid) == []

    vcc = lib.get_device("PWR_VCC_3V3")
    assert vcc.is_virtual is True
    assert vcc.footprint_uuid is None
    assert vcc.classification == LIB_Classification.POWER
    vcc_sym = lib.get_symbol(vcc.symbol_uuid)
    assert len(vcc_sym.pins) == 1
    assert vcc_sym.pins[0].electrical_type == PinElectricalType.PASSIVE
    assert vcc_sym.pins[0].net_override == "VCC_3V3"

    gnd = lib.get_device("PWR_GND")
    assert gnd.is_virtual is True
    assert gnd.footprint_uuid is None
    gnd_sym = lib.get_symbol(gnd.symbol_uuid)
    assert gnd_sym.pins[0].electrical_type == PinElectricalType.PASSIVE
    assert gnd_sym.pins[0].net_override == "GND"

    hdr = lib.get_device("HDR_1x4")
    hdr_fp = lib.get_footprint(hdr.footprint_uuid or "")
    assert all(pad.pad_type == PadType.THT for pad in hdr_fp.pads)


def test_register_search_and_export_import_roundtrip() -> None:
    lib = LIB_LibrariesList(include_standard_parts=False)

    sym = LIB_Symbol(
        name="OPAMP_SINGLE",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="IN+", electrical_type=PinElectricalType.INPUT, x=-5.0, y=2.5),
            LIB_SymbolPin(pin_number="2", pin_name="IN-", electrical_type=PinElectricalType.INPUT, x=-5.0, y=-2.5),
            LIB_SymbolPin(pin_number="3", pin_name="OUT", electrical_type=PinElectricalType.OUTPUT, x=5.0, y=0.0),
        ],
    )
    fp = LIB_Footprint(
        name="SOT23_3",
        pads=[
            LIB_FootprintPad(pad_number="A", x=-1.0, y=-1.0, width=0.6, height=0.8),
            LIB_FootprintPad(pad_number="B", x=1.0, y=-1.0, width=0.6, height=0.8),
            LIB_FootprintPad(pad_number="C", x=0.0, y=1.0, width=0.6, height=0.8),
        ],
    )
    sim = LIB_SimulationModel(
        name="LM358_SUB",
        model_type="SPICE_SUBCKT",
        spice_text=".SUBCKT LM358_SUB 1 2 3\nE1 3 0 1 2 1e5\n.ENDS",
        pin_order=["1", "2", "3"],
    )

    lib.register_symbol(sym)
    lib.register_footprint(fp)
    lib.register_simulation_model(sim)

    dev = LIB_Device(
        name="LM358_CUSTOM",
        lcsc_part="C7950",
        mpn="LM358",
        manufacturer="TI",
        classification=LIB_Classification.IC,
        symbol_uuid=sym.uuid,
        footprint_uuid=fp.uuid,
        pin_map={"1": "A", "2": "B", "3": "C"},
        simulation_model_uuid=sim.uuid,
        attributes={"value": "LM358"},
    )
    lib.register_device(dev)

    assert lib.get_symbol(sym.uuid).get_pin("3").pin_name == "OUT"
    assert lib.get_footprint(fp.uuid).get_pad("B").x == pytest.approx(1.0)
    assert lib.get_simulation_model("LM358_SUB").uuid == sim.uuid
    assert lib.validate_device_mapping(dev.uuid) == []

    by_query = lib.search(query="lm358")
    assert len(by_query) == 1 and by_query[0].uuid == dev.uuid
    by_class = lib.search(classification=LIB_Classification.IC)
    assert len(by_class) == 1
    by_lcsc = lib.search(lcsc_part="c7950")
    assert len(by_lcsc) == 1
    assert lib.search(classification=LIB_Classification.RESISTOR) == []

    exported = lib.export_library()
    restored = LIB_LibrariesList(include_standard_parts=False)
    assert restored.import_library({}) == 0
    imported_count = restored.import_library(exported)
    assert imported_count == 4
    assert restored.get_device("LM358_CUSTOM").pin_map == {"1": "A", "2": "B", "3": "C"}

    with pytest.raises(ConflictError):
        restored.import_library(exported, overwrite=False)
    assert restored.import_library(exported, overwrite=True) == 4

    assert restored.remove_device("LM358_CUSTOM") is True
    assert restored.remove_device("LM358_CUSTOM") is False


def test_library_validation_and_conflict_errors() -> None:
    lib = LIB_LibrariesList()

    with pytest.raises(ConflictError):
        lib.register_device(lib.get_device("R_0603"), overwrite=False)
    with pytest.raises(ConflictError):
        lib.register_symbol(lib.get_symbol("std-sym-r-0603"), overwrite=False)
    with pytest.raises(ConflictError):
        lib.register_footprint(lib.get_footprint("std-fp-0603"), overwrite=False)

    # THT drill >= pad width/height -> ValidationError
    with pytest.raises(ValidationError):
        LIB_FootprintPad(
            pad_number="1",
            shape=PadShape.ROUND,
            pad_type=PadType.THT,
            x=0.0,
            y=0.0,
            width=1.5,
            height=1.5,
            drill_diameter=1.5,
        )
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
            pad_number="MH1",
            pad_type=PadType.NPTH,
            x=0.0,
            y=0.0,
            width=2.0,
            height=2.0,
            drill_diameter=0.0,
        )

    # Duplicate symbol pin numbers
    bad_sym = LIB_Symbol(
        name="BAD_SYM",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="A", x=0.0, y=0.0),
            LIB_SymbolPin(pin_number="1", pin_name="B", x=2.54, y=0.0),
        ],
    )
    assert len(bad_sym.validate_symbol()) == 1
    with pytest.raises(ValidationError):
        lib.register_symbol(bad_sym)

    # Duplicate footprint pad numbers
    bad_fp = LIB_Footprint(
        name="BAD_FP",
        pads=[
            LIB_FootprintPad(pad_number="1", x=0.0, y=0.0, width=1.0, height=1.0),
            LIB_FootprintPad(pad_number="1", x=2.0, y=0.0, width=1.0, height=1.0),
        ],
    )
    assert len(bad_fp.validate_footprint()) == 1
    with pytest.raises(ValidationError):
        lib.register_footprint(bad_fp)

    # Incomplete or invalid pin_map
    r_sym = lib.get_symbol("std-sym-r-0603")
    fp_0603 = lib.get_footprint("std-fp-0603")
    with pytest.raises(ValidationError):
        lib.register_device(
            LIB_Device(
                name="INCOMPLETE_PINMAP",
                symbol_uuid=r_sym.uuid,
                footprint_uuid=fp_0603.uuid,
                pin_map={"1": "1"},
            )
        )
    with pytest.raises(ValidationError):
        lib.register_device(
            LIB_Device(
                name="BAD_PAD_REF",
                symbol_uuid=r_sym.uuid,
                footprint_uuid=fp_0603.uuid,
                pin_map={"1": "1", "2": "99"},
            )
        )
    with pytest.raises(ValidationError):
        lib.register_device(
            LIB_Device(
                name="MISSING_FP",
                symbol_uuid=r_sym.uuid,
                footprint_uuid=None,
                is_virtual=False,
            )
        )
    with pytest.raises(NotFoundError):
        lib.register_device(
            LIB_Device(
                name="UNKNOWN_SYM",
                symbol_uuid="nonexistent-sym",
                footprint_uuid=fp_0603.uuid,
                pin_map={"1": "1", "2": "2"},
            )
        )
    with pytest.raises(ValidationError):
        LIB_SimulationModel(name="BAD", model_type="UNKNOWN", spice_text=".END")

    with pytest.raises(NotFoundError):
        lib.get_device("DOES_NOT_EXIST")
    with pytest.raises(NotFoundError):
        r_sym.get_pin("999")
    with pytest.raises(NotFoundError):
        fp_0603.get_pad("999")
    with pytest.raises(PydanticValidationError):
        LIB_Device(name="EXTRA", symbol_uuid=r_sym.uuid, unexpected_field=1)  # type: ignore[call-arg]
