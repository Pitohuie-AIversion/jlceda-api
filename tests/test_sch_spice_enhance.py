"""Comprehensive unit tests for jlceda.sch.spice enhancements."""

from __future__ import annotations

import inspect

import pytest
from pydantic import ValidationError as PydanticValidationError

from jlceda.core.errors import ValidationError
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
    GroundTieMode,
    SCH_Document,
    SCH_Netlist,
    SpiceExportOptions,
    SpiceValidationIssue,
    SpiceValidationReport,
    export_spice_netlist,
    normalize_spice_value,
    validate_spice_netlist,
)


def _register_unbound_semiconductors(lib: LIB_LibrariesList) -> dict[str, tuple[LIB_Device, LIB_Symbol]]:
    """Register unbound diode, BJT, and MOSFET parts (no LIB_SimulationModel attached)."""
    fp_2p = lib.get_footprint("std-fp-0603")
    fp_sot23 = lib.get_footprint("std-fp-sot23")

    sym_d = LIB_Symbol(
        uuid="test-sym-unbound-d",
        name="SYM_UNBOUND_D",
        designator_prefix="D",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="A", electrical_type=PinElectricalType.PASSIVE, x=-5.0, y=0.0),
            LIB_SymbolPin(pin_number="2", pin_name="K", electrical_type=PinElectricalType.PASSIVE, x=5.0, y=0.0),
        ],
    )
    sym_q = LIB_Symbol(
        uuid="test-sym-unbound-q",
        name="SYM_UNBOUND_Q",
        designator_prefix="Q",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="C", electrical_type=PinElectricalType.PASSIVE, x=0.0, y=5.0),
            LIB_SymbolPin(pin_number="2", pin_name="B", electrical_type=PinElectricalType.INPUT, x=-5.0, y=0.0),
            LIB_SymbolPin(pin_number="3", pin_name="E", electrical_type=PinElectricalType.PASSIVE, x=0.0, y=-5.0),
        ],
    )
    sym_m = LIB_Symbol(
        uuid="test-sym-unbound-m",
        name="SYM_UNBOUND_M",
        designator_prefix="M",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="D", electrical_type=PinElectricalType.PASSIVE, x=0.0, y=5.0),
            LIB_SymbolPin(pin_number="2", pin_name="G", electrical_type=PinElectricalType.INPUT, x=-5.0, y=0.0),
            LIB_SymbolPin(pin_number="3", pin_name="S", electrical_type=PinElectricalType.PASSIVE, x=0.0, y=-5.0),
        ],
    )
    lib.register_symbol(sym_d)
    lib.register_symbol(sym_q)
    lib.register_symbol(sym_m)

    dev_d = LIB_Device(
        uuid="test-dev-unbound-d",
        name="DIODE_1N4148",
        classification=LIB_Classification.DIODE,
        symbol_uuid=sym_d.uuid,
        footprint_uuid=fp_2p.uuid,
        pin_map={"1": "1", "2": "2"},
        attributes={"value": "1N4148"},
    )
    dev_q = LIB_Device(
        uuid="test-dev-unbound-q",
        name="BJT_2N2222",
        classification=LIB_Classification.TRANSISTOR,
        symbol_uuid=sym_q.uuid,
        footprint_uuid=fp_sot23.uuid,
        pin_map={"1": "1", "2": "2", "3": "3"},
        attributes={"value": "Q2N2222"},
    )
    dev_m = LIB_Device(
        uuid="test-dev-unbound-m",
        name="MOS_BSS138",
        classification=LIB_Classification.TRANSISTOR,
        symbol_uuid=sym_m.uuid,
        footprint_uuid=fp_sot23.uuid,
        pin_map={"1": "1", "2": "2", "3": "3"},
        attributes={"value": "BSS138"},
    )
    lib.register_device(dev_d)
    lib.register_device(dev_q)
    lib.register_device(dev_m)
    return {
        "D": (dev_d, sym_d),
        "Q": (dev_q, sym_q),
        "M": (dev_m, sym_m),
    }


def test_models_validation_and_jlc_base_model_strictness() -> None:
    opts = SpiceExportOptions()
    assert opts.ground_mode == GroundTieMode.STRICT
    assert opts.star_tie_resistance_ohm == pytest.approx(0.001)
    assert opts.normalize_values is True
    assert opts.emit_default_models is True
    assert opts.analyses == []
    assert opts.title is None
    assert "AGND" in opts.ground_aliases and "DGND" in opts.ground_aliases

    # Extra fields forbidden & validate_assignment enabled
    with pytest.raises(PydanticValidationError):
        SpiceExportOptions(unknown_field=123)  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        SpiceExportOptions(star_tie_resistance_ohm=0.0)
    with pytest.raises(ValidationError):
        SpiceExportOptions(star_tie_resistance_ohm=-0.1)
    with pytest.raises(ValidationError):
        SpiceExportOptions(star_tie_resistance_ohm=float("inf"))
    with pytest.raises(ValidationError):
        SpiceExportOptions(star_tie_resistance_ohm=True)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        opts.star_tie_resistance_ohm = -5.0
    with pytest.raises(ValidationError):
        SpiceExportOptions(analyses=["   "])
    with pytest.raises(ValidationError):
        SpiceExportOptions(title="  ")

    issue = SpiceValidationIssue(code="SPICE001", severity="ERROR", message="Missing 0", line=3)
    assert issue.severity == "ERROR"
    with pytest.raises(ValidationError):
        SpiceValidationIssue(code="SPICE001", severity="INFO", message="Bad severity")
    with pytest.raises(ValidationError):
        SpiceValidationIssue(code="SPICE001", severity="ERROR", message="Bad line", line=0)
    with pytest.raises(PydanticValidationError):
        SpiceValidationIssue(code="SPICE001", severity="ERROR", message="Extra", foo="bar")  # type: ignore[call-arg]

    report = SpiceValidationReport(
        valid=True,
        has_ground_node=True,
        component_count=2,
        model_names=["LED_GREEN"],
        subckt_names=["LM358"],
        issues=[],
    )
    assert report.valid is True
    with pytest.raises(ValidationError):
        SpiceValidationReport(valid=True, has_ground_node=True, component_count=-1)


@pytest.mark.parametrize(
    ("raw", "prefix", "expected"),
    [
        # Resistors & Ohm variants + SPICE M->meg trap prevention
        ("10kΩ", "R", "10k"),
        ("10K", "R", "10k"),
        ("10 kΩ", "R", "10k"),
        ("4.7MΩ", "", "4.7meg"),
        ("4.7MΩ", "R", "4.7meg"),
        ("4.7M", "R", "4.7meg"),
        ("4.7M", "R12", "4.7meg"),
        ("4.7M", "", "4.7meg"),
        ("4.7Meg", "R", "4.7meg"),
        ("4.7MEGΩ", "R", "4.7meg"),
        ("10mΩ", "R", "10m"),
        ("10m", "R", "10m"),
        ("100Ω", "R", "100"),
        ("100Ω", "R", "100"),
        ("100 Ohm", "R", "100"),
        ("100R", "R", "100"),
        ("0Ω", "R", "0"),
        ("0R", "R", "0"),
        ("10GΩ", "R", "10g"),
        ("1TΩ", "R", "1t"),
        # RKM notation
        ("1k5", "R", "1.5k"),
        ("1K5", "", "1.5k"),
        ("4R7", "R", "4.7"),
        ("4r7", "", "4.7"),
        ("0R05", "R", "0.05"),
        ("2M2", "R", "2.2meg"),
        ("4n7", "C", "4.7n"),
        ("2p2", "C", "2.2p"),
        ("3u3", "L", "3.3u"),
        ("3µ3", "L", "3.3u"),
        # Capacitors & Inductors
        ("100nF", "C", "100n"),
        ("100nF", "", "100n"),
        ("22pF", "C", "22p"),
        ("4.7uF", "C", "4.7u"),
        ("4.7µF", "C", "4.7u"),
        ("4.7μF", "C", "4.7u"),
        ("100fF", "C", "100f"),
        ("10f", "C", "10f"),
        ("10F", "C", "10"),
        ("10mF", "C", "10m"),
        ("4.7M", "C", "4.7m"),
        ("10uH", "L", "10u"),
        ("10µH", "L", "10u"),
        ("10μH", "L", "10u"),
        ("4.7mH", "L", "4.7m"),
        ("100nH", "L", "100n"),
        ("1H", "L", "1"),
        ("4.7M", "L", "4.7m"),
        # Scientific notation
        ("1e3", "R", "1e3"),
        ("1e-6F", "C", "1e-6"),
        # Model names, JEDEC parts, non-passives remain untouched
        ("LED_GREEN", "", "LED_GREEN"),
        ("LED_GREEN", "D", "LED_GREEN"),
        ("M2N7002", "", "M2N7002"),
        ("M2N7002", "Q", "M2N7002"),
        ("LM358", "", "LM358"),
        ("LM358", "U", "LM358"),
        ("1N4148", "", "1N4148"),
        ("1N4148", "D", "1N4148"),
        ("2N7002", "", "2N7002"),
        ("12MHz", "", "12MHz"),
        ("10kΩ", "U", "10kΩ"),
        ("   ", "R", ""),
    ],
)
def test_normalize_spice_value(raw: str, prefix: str, expected: str) -> None:
    assert normalize_spice_value(raw, prefix) == expected


def test_normalize_spice_value_rejects_non_string() -> None:
    with pytest.raises(ValidationError):
        normalize_spice_value(100)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        normalize_spice_value("10k", 1)  # type: ignore[arg-type]


def test_ground_tie_modes_strict_merge_all_and_star_tie() -> None:
    lib = LIB_LibrariesList()
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)

    doc = SCH_Document(name="MixedGrounds")
    # R1: VIN -> GND, R2: VIN -> AGND, R3: VIN -> DGND, R4: VIN -> COM, R5: VIN -> SGND (custom alias)
    specs = [
        ("R1", "10kΩ", "GND"),
        ("R2", "4.7MΩ", "AGND"),
        ("R3", "1k5", "DGND"),
        ("R4", "4R7", "COM"),
        ("R5", "100Ω", "SGND"),
    ]
    for idx, (ref, val, gnd_name) in enumerate(specs):
        r = doc.place_device(r_dev, r_sym, ref, x=0.0, y=idx * 15.0, value=val)
        p1 = r.world_pin_position("1")
        p2 = r.world_pin_position("2")
        doc.create_net_flag("VIN", p1.x, p1.y, flag_type="NET_LABEL")
        doc.create_net_flag(gnd_name, p2.x, p2.y, flag_type="GND")

    nl = SCH_Netlist().extract(doc, lib_registry=lib, schematic_name="MixedGrounds")

    # 1. STRICT mode: only GND -> 0, all secondary ground domains remain distinct without tie resistors
    spice_strict = export_spice_netlist(
        nl,
        lib_registry=lib,
        options=SpiceExportOptions(ground_mode=GroundTieMode.STRICT, ground_aliases=["SGND"]),
    )
    assert "R1 VIN 0 10k" in spice_strict
    assert "R2 VIN AGND 4.7meg" in spice_strict
    assert "R3 VIN DGND 1.5k" in spice_strict
    assert "R4 VIN COM 4.7" in spice_strict
    assert "R5 VIN SGND 100" in spice_strict
    assert "R_TIE_" not in spice_strict

    # 2. MERGE_ALL mode: GND + built-in secondary grounds (AGND/DGND/COM) + custom SGND -> 0
    spice_merge = export_spice_netlist(
        nl,
        lib_registry=lib,
        options=SpiceExportOptions(
            ground_mode=GroundTieMode.MERGE_ALL,
            ground_aliases=["SGND"],
        ),
    )
    assert "R1 VIN 0 10k" in spice_merge
    assert "R2 VIN 0 4.7meg" in spice_merge
    assert "R3 VIN 0 1.5k" in spice_merge
    assert "R4 VIN 0 4.7" in spice_merge
    assert "R5 VIN 0 100" in spice_merge
    assert "R_TIE_" not in spice_merge
    assert validate_spice_netlist(spice_merge).valid is True

    # 3. STAR_TIE mode: GND -> 0, secondary grounds stay separated on pins + star tie resistors emitted
    spice_star = export_spice_netlist(
        nl,
        lib_registry=lib,
        options=SpiceExportOptions(
            ground_mode=GroundTieMode.STAR_TIE,
            ground_aliases=["SGND"],
            star_tie_resistance_ohm=0.001,
        ),
    )
    assert "R1 VIN 0 10k" in spice_star
    assert "R2 VIN AGND 4.7meg" in spice_star
    assert "R3 VIN DGND 1.5k" in spice_star
    assert "R_TIE_AGND AGND 0 1m" in spice_star
    assert "R_TIE_DGND DGND 0 1m" in spice_star
    assert "R_TIE_COM COM 0 1m" in spice_star
    assert "R_TIE_SGND SGND 0 1m" in spice_star
    # PGND/VSS are NOT present in the schematic, so no unused R_TIE_PGND / R_TIE_VSS
    assert "R_TIE_PGND" not in spice_star
    assert "R_TIE_VSS" not in spice_star
    assert "R_TIE_GND" not in spice_star

    star_report = validate_spice_netlist(spice_star)
    assert star_report.valid is True
    assert star_report.has_ground_node is True
    assert star_report.component_count == 9  # 5 resistors + 4 R_TIE_* resistors

    # Custom star_tie_resistance_ohm formatting (10m and 500u)
    spice_star_10m = export_spice_netlist(
        nl,
        lib_registry=lib,
        options=SpiceExportOptions(
            ground_mode=GroundTieMode.STAR_TIE,
            star_tie_resistance_ohm=0.01,
        ),
    )
    assert "R_TIE_AGND AGND 0 10m" in spice_star_10m

    # Schematic with ONLY AGND (no GND) in STAR_TIE still creates valid reference node 0
    doc_agnd_only = SCH_Document(name="AgndOnly")
    r_only = doc_agnd_only.place_device(r_dev, r_sym, "R1", x=0.0, y=0.0, value="10k")
    doc_agnd_only.create_net_flag("VIN", r_only.world_pin_position("1").x, r_only.world_pin_position("1").y)
    doc_agnd_only.create_net_flag("AGND", r_only.world_pin_position("2").x, r_only.world_pin_position("2").y, flag_type="GND")
    nl_agnd = SCH_Netlist().extract(doc_agnd_only, lib_registry=lib)
    spice_agnd_star = export_spice_netlist(
        nl_agnd,
        lib_registry=lib,
        options=SpiceExportOptions(ground_mode=GroundTieMode.STAR_TIE, star_tie_resistance_ohm=0.0005),
    )
    assert "R_TIE_AGND AGND 0 500u" in spice_agnd_star
    rep_agnd = validate_spice_netlist(spice_agnd_star)
    assert rep_agnd.valid is True
    assert rep_agnd.has_ground_node is True


def test_builtin_models_default_models_analyses_and_value_toggle() -> None:
    lib = LIB_LibrariesList()
    unbound = _register_unbound_semiconductors(lib)

    # Register an IBIS part too
    sym_ibis = LIB_Symbol(
        uuid="test-sym-ibis",
        name="SYM_IBIS_ENH",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="IO", x=-5.0, y=0.0),
            LIB_SymbolPin(pin_number="2", pin_name="GND", x=5.0, y=0.0),
        ],
    )
    fp_2p = lib.get_footprint("std-fp-0603")
    ibis_model = LIB_SimulationModel(
        uuid="test-sim-ibis",
        name="BUF_IBIS",
        model_type="IBIS",
        spice_text="[IBIS Ver] 5.0",
        pin_order=["1", "2"],
    )
    lib.register_symbol(sym_ibis)
    lib.register_simulation_model(ibis_model)
    dev_ibis = LIB_Device(
        uuid="test-dev-ibis",
        name="IBIS_PART",
        classification=LIB_Classification.IC,
        symbol_uuid=sym_ibis.uuid,
        footprint_uuid=fp_2p.uuid,
        pin_map={"1": "1", "2": "2"},
        simulation_model_uuid=ibis_model.uuid,
        attributes={"value": "IBIS_PART"},
    )
    lib.register_device(dev_ibis)

    doc = SCH_Document(name="SimDeck")
    c_dev = lib.get_device("C_0603")
    c_sym = lib.get_symbol(c_dev.symbol_uuid)
    l_dev = lib.get_device("L_0603")
    l_sym = lib.get_symbol(l_dev.symbol_uuid)
    led_dev = lib.get_device("LED_0603")
    led_sym = lib.get_symbol(led_dev.symbol_uuid)
    lm358_dev = lib.get_device("OPAMP_LM358")
    lm358_sym = lib.get_symbol(lm358_dev.symbol_uuid)

    # Passives with human units
    c1 = doc.place_device(c_dev, c_sym, "C1", x=0.0, y=0.0, value="100nF")
    l1 = doc.place_device(l_dev, l_sym, "L1", x=0.0, y=15.0, value="10µH")
    # Built-in modeled LED & LM358
    d_led = doc.place_device(led_dev, led_sym, "D1", x=0.0, y=30.0)
    u1 = doc.place_device(lm358_dev, lm358_sym, "U1", x=30.0, y=30.0)
    # Unbound diode (x2 sharing same value to test deduplication), unbound LED, unbound NPN & PNP, unbound NMOS & PMOS
    d_dev, d_sym = unbound["D"]
    q_dev, q_sym = unbound["Q"]
    m_dev, m_sym = unbound["M"]
    d2 = doc.place_device(d_dev, d_sym, "D2", x=0.0, y=45.0, value="1N4148")
    d3 = doc.place_device(d_dev, d_sym, "D3", x=0.0, y=60.0, value="1N4148")
    d4 = doc.place_device(d_dev, d_sym, "D4", x=0.0, y=75.0, value="LED_RED")
    q1 = doc.place_device(q_dev, q_sym, "Q1", x=0.0, y=90.0, value="Q2N2222")
    q2 = doc.place_device(q_dev, q_sym, "Q2", x=0.0, y=105.0, value="PNP_2N3906")
    m1 = doc.place_device(m_dev, m_sym, "M1", x=0.0, y=120.0, value="BSS138")
    m2 = doc.place_device(m_dev, m_sym, "M2", x=0.0, y=135.0, value="PMOS_AO3401")
    u_ibis = doc.place_device(dev_ibis, sym_ibis, "U2", x=60.0, y=0.0)

    # Connect all component pins cleanly so no dangling NC_* pins appear
    for comp in (c1, l1, d_led, d2, d3, d4, u_ibis):
        p1 = comp.world_pin_position("1")
        p2 = comp.world_pin_position("2")
        doc.create_net_flag("VCC", p1.x, p1.y, flag_type="POWER")
        doc.create_net_flag("GND", p2.x, p2.y, flag_type="GND")
    for comp in (q1, q2, m1, m2):
        p1 = comp.world_pin_position("1")
        p2 = comp.world_pin_position("2")
        p3 = comp.world_pin_position("3")
        doc.create_net_flag("VCC", p1.x, p1.y, flag_type="POWER")
        doc.create_net_flag("CTRL", p2.x, p2.y, flag_type="NET_LABEL")
        doc.create_net_flag("GND", p3.x, p3.y, flag_type="GND")
    for pin_num in [str(i) for i in range(1, 9)]:
        pt = u1.world_pin_position(pin_num)
        net = "GND" if pin_num == "4" else ("VCC" if pin_num == "8" else f"OP_{pin_num}")
        doc.create_net_flag(net, pt.x, pt.y, flag_type="GND" if net == "GND" else "NET_LABEL")

    nl = SCH_Netlist().extract(doc, lib_registry=lib, schematic_name="SimDeck")

    spice_full = export_spice_netlist(
        nl,
        lib_registry=lib,
        options=SpiceExportOptions(
            ground_mode=GroundTieMode.STRICT,
            normalize_values=True,
            emit_default_models=True,
            analyses=[".OP", ".TRAN 1u 10m"],
            title="Custom Simulation Title",
        ),
    )

    lines = spice_full.splitlines()
    assert lines[0] == "* Custom Simulation Title"
    assert lines[-3] == ".OP"
    assert lines[-2] == ".TRAN 1u 10m"
    assert lines[-1] == ".END"

    # Normalized passive values
    assert "C1 VCC 0 100n" in spice_full
    assert "L1 VCC 0 10u" in spice_full
    # Built-in models & omitted IBIS
    assert ".MODEL LED_GREEN D(" in spice_full
    assert ".SUBCKT LM358 1 2 3 4 5 6 7 8" in spice_full
    assert "* IBIS model omitted: BUF_IBIS" in spice_full
    assert "[IBIS Ver]" not in spice_full
    # Default models emitted once per unique model name
    assert spice_full.count(".MODEL 1N4148 D(") == 1
    assert ".MODEL LED_RED D(" in spice_full
    assert ".MODEL Q2N2222 NPN(" in spice_full
    assert ".MODEL PNP_2N3906 PNP(" in spice_full
    assert ".MODEL BSS138 NMOS(" in spice_full
    assert ".MODEL PMOS_AO3401 PMOS(" in spice_full

    # Validation: only U2 (IBIS part with no .SUBCKT) triggers SPICE003; ZERO SPICE004 errors!
    rep_full = validate_spice_netlist(spice_full)
    assert rep_full.has_ground_node is True
    assert "1N4148" in rep_full.model_names
    assert "Q2N2222" in rep_full.model_names
    assert "BSS138" in rep_full.model_names
    assert "LM358" in rep_full.subckt_names
    assert [i for i in rep_full.issues if i.code == "SPICE004"] == []
    assert [i for i in rep_full.issues if i.code == "SPICE005"] == []
    assert [i.code for i in rep_full.issues] == ["SPICE003"]

    # With normalize_values=False and emit_default_models=False
    spice_raw = export_spice_netlist(
        nl,
        lib_registry=lib,
        options=SpiceExportOptions(
            normalize_values=False,
            emit_default_models=False,
        ),
    )
    assert "C1 VCC 0 100nF" in spice_raw
    assert "L1 VCC 0 10µH" in spice_raw
    assert ".MODEL 1N4148" not in spice_raw
    assert ".MODEL Q2N2222" not in spice_raw
    assert ".MODEL BSS138" not in spice_raw
    rep_raw = validate_spice_netlist(spice_raw)
    spice004 = [i for i in rep_raw.issues if i.code == "SPICE004"]
    assert len(spice004) == 7  # D2, D3, D4, Q1, Q2, M1, M2 lack .MODEL


def test_sch_netlist_to_spice_signature_and_delegation() -> None:
    sig = inspect.signature(SCH_Netlist.to_spice)
    assert list(sig.parameters.keys()) == ["self", "netlist", "lib_registry"]

    lib = LIB_LibrariesList()
    unbound = _register_unbound_semiconductors(lib)
    r_dev = lib.get_device("R_0603")
    r_sym = lib.get_symbol(r_dev.symbol_uuid)
    d_dev, d_sym = unbound["D"]

    doc = SCH_Document(name="DelegateTest")
    r1 = doc.place_device(r_dev, r_sym, "R1", x=0.0, y=0.0, value="4.7MΩ")
    d1 = doc.place_device(d_dev, d_sym, "D1", x=0.0, y=20.0, value="1N4148")
    doc.create_net_flag("VIN", r1.world_pin_position("1").x, r1.world_pin_position("1").y)
    doc.create_net_flag("AGND", r1.world_pin_position("2").x, r1.world_pin_position("2").y, flag_type="GND")
    doc.create_net_flag("VIN", d1.world_pin_position("1").x, d1.world_pin_position("1").y)
    doc.create_net_flag("GND", d1.world_pin_position("2").x, d1.world_pin_position("2").y, flag_type="GND")

    nl = SCH_Netlist().extract(doc, lib_registry=lib)
    spice = SCH_Netlist().to_spice(nl, lib_registry=lib)
    # STRICT ground (AGND stays AGND, GND -> 0), normalize_values=True, emit_default_models=False
    assert "R1 VIN AGND 4.7meg" in spice
    assert "D1 VIN 0 1N4148" in spice
    assert ".MODEL 1N4148" not in spice
    assert "R_TIE_" not in spice


def test_validate_spice_netlist_clean_deck_and_all_diagnostic_codes() -> None:
    # 1. Clean deck with forward references, continuation lines, comments, and scoped local R1 inside .SUBCKT
    clean_deck = """* Clean Amplifier Deck
V1 VIN 0 DC 5 ; supply source
R1 VIN N1 10k
C1 N1 0 100n
D1 N1 0 D_GEN
Q1 VCC N1 0 Q_NPN
M1 OUT N1 0 0 M_NMOS L=1u W=10u
X_U1 N1 OUT 0 MY_BUF
.SUBCKT MY_BUF IN OUT GND_PIN
* Internal R1 shares name with top-level R1 -> must NOT trigger SPICE002
R1 IN OUT 1k
R2 OUT GND_PIN 100k
.ENDS MY_BUF
.MODEL D_GEN D(IS=1e-14
+ N=1.0 RS=0.5)
.MODEL Q_NPN NPN(BF=200)
.MODEL M_NMOS NMOS(VTO=2.0)
.OP
.END
"""
    clean_report = validate_spice_netlist(clean_deck)
    assert clean_report.valid is True
    assert clean_report.has_ground_node is True
    assert clean_report.component_count == 7
    assert clean_report.model_names == ["D_GEN", "Q_NPN", "M_NMOS"]
    assert clean_report.subckt_names == ["MY_BUF"]
    assert clean_report.issues == []

    # 2. SPICE001: missing reference ground node '0'
    no_gnd_deck = "* No Ground\nR1 VIN VOUT 10k\n.END\n"
    rep_001 = validate_spice_netlist(no_gnd_deck)
    assert rep_001.valid is False
    assert rep_001.has_ground_node is False
    assert [i.code for i in rep_001.issues] == ["SPICE001"]
    assert rep_001.issues[0].severity == "ERROR"

    # 3. SPICE002: duplicate component designators (case-insensitive at top-level and inside .SUBCKT)
    dup_deck = """* Duplicate Designators
R1 VIN 0 10k
r1 VIN 0 4.7k
.SUBCKT S1 1 2
R9 1 2 1k
R9 1 2 2k
.ENDS S1
X1 VIN 0 S1
.END
"""
    rep_002 = validate_spice_netlist(dup_deck)
    assert rep_002.valid is False
    dup_issues = [i for i in rep_002.issues if i.code == "SPICE002"]
    assert len(dup_issues) == 2
    assert all(i.severity == "ERROR" for i in dup_issues)
    assert [i.line for i in dup_issues] == [3, 6]

    # 4. SPICE003: unresolved .SUBCKT reference on X*
    bad_subckt_deck = "* Missing Subckt\nX_U1 VIN 0 MISSING_OPAMP\n.END\n"
    rep_003 = validate_spice_netlist(bad_subckt_deck)
    assert rep_003.valid is False
    assert [i.code for i in rep_003.issues] == ["SPICE003"]
    assert rep_003.issues[0].severity == "ERROR"
    assert rep_003.issues[0].line == 2

    # 5. SPICE004: unresolved .MODEL reference on D/Q/M cards
    bad_model_deck = """* Missing Models
D1 VIN 0 UNDEF_D
Q1 VCC B 0 UNDEF_Q
M1 D G 0 UNDEF_M3
M2 D G S 0 UNDEF_M4 L=1u W=10u
.END
"""
    rep_004 = validate_spice_netlist(bad_model_deck)
    assert rep_004.valid is False
    m_issues = [i for i in rep_004.issues if i.code == "SPICE004"]
    assert len(m_issues) == 4
    assert [i.line for i in m_issues] == [2, 3, 4, 5]

    # 6. SPICE005: dangling NC_* unconnected pin (WARNING only -> deck remains valid=True!)
    nc_deck = "* Dangling Pin\nR1 NC_R1_1 0 10k\n.END\n"
    rep_005 = validate_spice_netlist(nc_deck)
    assert rep_005.valid is True
    assert rep_005.has_ground_node is True
    assert len(rep_005.issues) == 1
    assert rep_005.issues[0].code == "SPICE005"
    assert rep_005.issues[0].severity == "WARNING"
    assert rep_005.issues[0].line == 2

    # 7. Structural checks: missing/directive title (SPICE006), missing .END (SPICE007), unbalanced .SUBCKT/.ENDS (SPICE008)
    bad_struct_deck = """.MODEL D1 D()
.SUBCKT OPEN_SUB 1 2
R1 1 2 1k
R2 VIN 0 10k
"""
    rep_struct = validate_spice_netlist(bad_struct_deck)
    assert rep_struct.valid is False
    struct_codes = {i.code for i in rep_struct.issues}
    assert {"SPICE006", "SPICE007", "SPICE008"} <= struct_codes

    stray_ends = "* Stray Ends\nR1 VIN 0 10k\n.ENDS EXTRA\n.END\n"
    rep_ends = validate_spice_netlist(stray_ends)
    assert rep_ends.valid is False
    assert [i.code for i in rep_ends.issues] == ["SPICE008"]

    mismatch_ends = "* Mismatch Ends\n.SUBCKT FOO 1 2\nR1 1 2 1k\n.ENDS BAR\nX1 VIN 0 FOO\n.END\n"
    rep_mismatch = validate_spice_netlist(mismatch_ends)
    assert rep_mismatch.valid is False
    assert [i.code for i in rep_mismatch.issues] == ["SPICE008"]

    # Non-string rejected
    with pytest.raises(ValidationError):
        validate_spice_netlist(123)  # type: ignore[arg-type]
