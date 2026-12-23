"""Tests for EasyEDA Pro V2 and V3 schematic sheet mappers."""

from __future__ import annotations

import ast
import math
from pathlib import Path
from typing import Any

import pytest

from jlceda.core.geometry import BBox
from jlceda.dmt.native.jsonl import (
    parse_v2_jsonl,
    parse_v3_stream,
    serialize_v2_jsonl,
    serialize_v3_stream,
)
from jlceda.dmt.native.lib_mapper import import_native_library
from jlceda.dmt.native.models import (
    NativeConversionWarning,
    sch_to_mm,
)
from jlceda.dmt.native.sch_mapper import (
    export_v2_schematic_sheet,
    export_v3_schematic_sheet,
    import_v2_schematic_sheet,
    import_v3_schematic_sheet,
)
from jlceda.dmt.native.sqlite_reader import read_eprj2_sqlite
from jlceda.lib.models import (
    LIB_Classification,
    LIB_Device,
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_Symbol,
    LIB_SymbolPin,
    PadShape,
    PadType,
    PinElectricalType,
)
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.sch.document import SCH_Document
from jlceda.sch.netlist import SCH_Netlist
from jlceda.sch.primitives import (
    SCH_PrimitiveArc,
    SCH_PrimitiveBus,
    SCH_PrimitiveCircle,
    SCH_PrimitiveComponent,
    SCH_PrimitiveJunction,
    SCH_PrimitiveLine,
    SCH_PrimitiveNetFlag,
    SCH_PrimitiveNetPort,
    SCH_PrimitivePolygon,
    SCH_PrimitiveRectangle,
    SCH_PrimitiveText,
    SCH_PrimitiveWire,
)

EXAMPLE_PROJECTS_DIR = Path(r"X:\Users\Administrator\Documents\LCEDA-Pro\example-projects")
QUICKSTART_EPRJ2 = EXAMPLE_PROJECTS_DIR / "示例工程_快速入门.eprj2"
FPC_EPRJ2 = EXAMPLE_PROJECTS_DIR / "示例工程_FPC补强设计.eprj2"


def _build_test_library() -> tuple[LIB_LibrariesList, dict[str, str], dict[str, int]]:
    """Build a small deterministic library with a 2-pin resistor, power/gnd, netport, and frame."""
    reg = LIB_LibrariesList(include_standard_parts=False)

    fp_r = LIB_Footprint(
        uuid="fp_res_0603",
        name="R_0603",
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=-0.8,
                y=0.0,
                width=0.8,
                height=0.9,
                layer=1,
            ),
            LIB_FootprintPad(
                pad_number="2",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=0.8,
                y=0.0,
                width=0.8,
                height=0.9,
                layer=1,
            ),
        ],
        courtyard=BBox(min_x=-1.5, min_y=-0.8, max_x=1.5, max_y=0.8),
    )
    reg.register_footprint(fp_r)

    # Pin 1 at (-20, 0) * 0.254 = (-5.08, 0), Pin 2 at (20, 0) * 0.254 = (5.08, 0)
    sym_r = LIB_Symbol(
        uuid="sym_res_2p",
        name="RES_2P",
        designator_prefix="R",
        pins=[
            LIB_SymbolPin(
                pin_number="1",
                pin_name="1",
                electrical_type=PinElectricalType.PASSIVE,
                x=-5.08,
                y=0.0,
                rotation=0.0,
                length=2.54,
            ),
            LIB_SymbolPin(
                pin_number="2",
                pin_name="2",
                electrical_type=PinElectricalType.PASSIVE,
                x=5.08,
                y=0.0,
                rotation=180.0,
                length=2.54,
            ),
        ],
        properties={"symbolType": "2"},
    )
    reg.register_symbol(sym_r)

    dev_r = LIB_Device(
        uuid="dev_res_1k",
        name="RES_1K",
        lcsc_part="C25804",
        mpn="RC0603FR-071KL",
        manufacturer="YAGEO",
        classification=LIB_Classification.RESISTOR,
        symbol_uuid=sym_r.uuid,
        footprint_uuid=fp_r.uuid,
        pin_map={"1": "1", "2": "2"},
        attributes={"Value": "1k"},
    )
    reg.register_device(dev_r)

    sym_vcc = LIB_Symbol(
        uuid="sym_pwr_vcc",
        name="Power-VCC",
        designator_prefix="PWR",
        pins=[
            LIB_SymbolPin(
                pin_number="1",
                pin_name="Pin1",
                electrical_type=PinElectricalType.INPUT,
                x=0.0,
                y=0.0,
                rotation=90.0,
                length=1.27,
            )
        ],
        properties={"symbolType": "18", "Global Net Name": "VCC"},
    )
    sym_gnd = LIB_Symbol(
        uuid="sym_gnd",
        name="Ground-GND",
        designator_prefix="GND",
        pins=[
            LIB_SymbolPin(
                pin_number="1",
                pin_name="Pin1",
                electrical_type=PinElectricalType.INPUT,
                x=0.0,
                y=0.0,
                rotation=270.0,
                length=2.54,
            )
        ],
        properties={"symbolType": "18", "Global Net Name": "GND"},
    )
    sym_port_out = LIB_Symbol(
        uuid="sym_port_out",
        name="Netport-OUT",
        designator_prefix="PORT",
        pins=[
            LIB_SymbolPin(
                pin_number="1",
                pin_name="OUT",
                electrical_type=PinElectricalType.OUTPUT,
                x=0.0,
                y=0.0,
                rotation=0.0,
                length=2.54,
            )
        ],
        properties={"symbolType": "19"},
    )
    sym_frame = LIB_Symbol(
        uuid="sym_frame_a3",
        name="Sheet-Symbol_A3",
        designator_prefix="FRAME",
        pins=[],
        properties={"symbolType": "20"},
    )
    for sym in (sym_vcc, sym_gnd, sym_port_out, sym_frame):
        reg.register_symbol(sym)

    ids = {
        "fp_r": fp_r.uuid,
        "sym_r": sym_r.uuid,
        "dev_r": dev_r.uuid,
        "sym_vcc": sym_vcc.uuid,
        "sym_gnd": sym_gnd.uuid,
        "sym_port_out": sym_port_out.uuid,
        "sym_frame": sym_frame.uuid,
    }
    sym_types = {
        sym_r.uuid: 2,
        sym_vcc.uuid: 18,
        sym_gnd.uuid: 18,
        sym_port_out.uuid: 19,
        sym_frame.uuid: 20,
    }
    return (reg, ids, sym_types)


def _sample_v2_records(ids: dict[str, str]) -> list[list[Any]]:
    """Build a rich V2 schematic sheet covering all primitives, flags, ports, frame, and unmapped records."""
    return [
        ["DOCTYPE", "SCH", "1.1"],
        ["HEAD", {"originX": 0, "originY": 0, "version": "2.1.20.89e71804", "maxId": 500}],
        ["LINESTYLE", "st1", None, None, None, None],
        ["LINESTYLE", "st_fill", "#000000", "SOLID", "#FF0000", 2, "SOLID"],
        ["FONTSTYLE", "st2", None, None, None, "10", None, None, None, None, 0, 0],
        # Sheet frame (symbolType=20)
        ["COMPONENT", "e1", "", 0, 0, 0, 0, {}, 0],
        ["ATTR", "e2", "e1", "Symbol", ids["sym_frame"], 0, 0, None, None, 0, "st2", 0],
        ["ATTR", "e3", "e1", "Page Size", "A3", 0, 1, 100, 10, 0, "st2", 0],
        # R1 at (100, 100), rot=0 -> pin1=(80,100), pin2=(120,100)
        ["COMPONENT", "e10", "RES_2P.1", 100, 100, 0, 0, {"CustomTag": "A"}, 0],
        ["ATTR", "e11", "e10", "Symbol", ids["sym_r"], 0, 0, None, None, 0, "st2", 0],
        ["ATTR", "e12", "e10", "Device", ids["dev_r"], 0, 0, None, None, 0, "st2", 0],
        ["ATTR", "e13", "e10", "Footprint", ids["fp_r"], 0, 0, None, None, 0, "st2", 0],
        ["ATTR", "e14", "e10", "Designator", "R1", 0, 1, 95, 110, 0, "st2", 0],
        ["ATTR", "e15", "e10", "Value", "10k", 0, 1, 95, 90, 0, "st2", 0],
        ["ATTR", "e16", "e10", "Tolerance", "1%", 0, 0, None, None, 0, "st2", 0],
        # R2 at (160, 100), rot=180, mirrored=1 -> pin1=(180,100), pin2=(140,100)
        # Wait: mirror negates x first (-20 -> +20), then rot 180 negates again (+20 -> -20) => pin1=(140,100), pin2=(180,100)
        ["COMPONENT", "e20", "RES_2P.1", 160, 100, 180, 1, {}, 0],
        ["ATTR", "e21", "e20", "Symbol", ids["sym_r"], 0, 0, None, None, 0, "st2", 0],
        ["ATTR", "e22", "e20", "Device", ids["dev_r"], 0, 0, None, None, 0, "st2", 0],
        ["ATTR", "e23", "e20", "Designator", "R?", 0, 1, 155, 110, 0, "st2", 0],
        ["ATTR", "e24", "e20", "Value", "2.2k", 0, 1, 155, 90, 0, "st2", 0],
        # Duplicate designator component (multi-part style)
        ["COMPONENT", "e25", "RES_2P.1", 260, 100, 90, 0, {}, 0],
        ["ATTR", "e26", "e25", "Symbol", ids["sym_r"], 0, 0, None, None, 0, "st2", 0],
        ["ATTR", "e27", "e25", "Device", ids["dev_r"], 0, 0, None, None, 0, "st2", 0],
        ["ATTR", "e28", "e25", "Designator", "R1", 0, 1, 265, 110, 0, "st2", 0],
        ["ATTR", "e29", "e25", "Add into BOM", "no", 0, 0, None, None, 0, "st2", 0],
        # VCC power flag at (60, 100)
        ["COMPONENT", "e30", "", 60, 100, 0, 0, {}, 0],
        ["ATTR", "e31", "e30", "Symbol", ids["sym_vcc"], 0, 0, None, None, 0, "st2", 0],
        ["ATTR", "e32", "e30", "Global Net Name", "VCC_3V3", 0, 1, 60, 115, 0, "st2", 0],
        # GND flag at (200, 100) using only Name="GND" + symbolType=18 (matches Quickstart!)
        ["COMPONENT", "e35", "", 200, 100, 0, 0, {}, 0],
        ["ATTR", "e36", "e35", "Symbol", ids["sym_gnd"], 0, 0, None, None, 0, "st2", 0],
        ["ATTR", "e37", "e35", "Name", "GND", 0, 0, None, None, 0, "st2", 0],
        # NetPort OUT at (130, 140)
        ["COMPONENT", "e40", "", 130, 140, 0, 0, {}, 0],
        ["ATTR", "e41", "e40", "Symbol", ids["sym_port_out"], 0, 0, None, None, 0, "st2", 0],
        ["ATTR", "e42", "e40", "Name", "VOUT", 0, 1, 145, 140, 0, "st2", 0],
        # Wire: VCC_3V3 (60,100) -> R1.1 (80,100)
        ["WIRE", "e50", [[60, 100, 80, 100]], "st1", 0],
        ["ATTR", "e51", "e50", "NET", "VCC_3V3", 0, 0, 70, 100, 0, "st2", 0],
        # Branching T-junction wire: R1.2 (120,100) -- (130,100) -- R2.1 (140,100) and branch up to VOUT port (130,140)
        [
            "WIRE",
            "e52",
            [[120, 100, 130, 100], [130, 100, 140, 100], [130, 100, 130, 140]],
            "st1",
            0,
        ],
        ["ATTR", "e53", "e52", "NET", "VOUT", 0, 1, 130, 120, 90, "st2", 0],
        # Wire: R2.2 (180,100) -> GND (200,100)
        ["WIRE", "e54", [[180, 100, 200, 100]], "st1", 0],
        # Floating net label
        ["ATTR", "e56", "", "_NETLABEL_", "TEST_SIG", 0, 1, 260, 80, 0, "st2", 0],
        # Bus + BUSENTRY
        ["BUS", "e60", [[300, 100, 350, 100], [350, 100, 350, 150]], "st1", 0],
        ["ATTR", "e61", "e60", "NET", "DATA[0:3]", 0, 1, 325, 105, 0, "st2", 0],
        ["BUSENTRY", "e62", "e60", 0, 310, 100, 0],
        # Graphic POLY (2-pt open -> Line), POLY (closed triangle -> Polygon), RECT, CIRCLE, ARC, TEXT, OBJ
        ["POLY", "e70", [10, 10, 50, 10], False, "st1", 0],
        ["POLY", "e71", [10, 20, 30, 20, 20, 40], True, "st_fill", 0],
        ["RECT", "e72", 40, 20, 80, 50, 2, 2, 0, "st_fill", 0],
        ["CIRCLE", "e73", 100, 30, -15, "st1", 0],
        # 3-point quarter-circle arc: center=(150, 30), r=10: start=(160,30), mid=(150+7.071068, 30+7.071068), end=(150,40)
        ["ARC", "e74", 160, 30, 150 + 10 * math.cos(math.pi / 4), 30 + 10 * math.sin(math.pi / 4), 150, 40, "st1", 0],
        ["TEXT", "e75", 10, 60, 90, "Voltage Divider", "st2", 0],
        ["OBJ", "e80", "logo.png", 10, 80, 30, 20, 0, 0, "blob:deadbeef", 0],
    ]


def test_v2_import_classification_netlist_and_roundtrip() -> None:
    reg, ids, sym_types = _build_test_library()
    raw_records = _sample_v2_records(ids)
    warnings: list[NativeConversionWarning] = []

    doc, meta = import_v2_schematic_sheet(
        raw_records,
        doc_uuid="sheet_001",
        name="DividerSheet",
        sheet_number=1,
        lib_registry=reg,
        symbol_types=sym_types,
        warnings=warnings,
    )

    # Frame stashed verbatim, OBJ stashed with warning
    assert len(meta["frame_records"]) == 1
    assert any(rec[0] == "OBJ" for rec in meta["unmapped_records"])
    assert any(w.code == "SCH_UNMAPPED_RECORD" and w.record_tag == "OBJ" for w in warnings)
    assert len(meta["bus_entries"]) == 1

    # Components: R1, R?, duplicate R1 (bom_exclude=True)
    comps = doc.list_primitives("component")
    assert len(comps) == 3
    by_raw = {meta["id_map"][c.uuid]: c for c in comps}
    r1 = by_raw["e10"]
    assert isinstance(r1, SCH_PrimitiveComponent)
    assert r1.designator == "R1"
    assert r1.value == "10k"
    assert r1.footprint_uuid == ids["fp_r"]
    assert r1.attributes["Tolerance"] == "1%"
    assert r1.attributes["CustomTag"] == "A"
    assert r1.attributes["lcsc_part"] == "C25804"
    assert len(r1.pins) == 2

    r_unannotated = by_raw["e20"]
    assert r_unannotated.designator == "R?"
    assert r_unannotated.mirrored is True
    assert r_unannotated.rotation == pytest.approx(180.0)

    r_dup = by_raw["e25"]
    assert r_dup.designator == "R1"
    assert r_dup.bom_exclude is True

    # Net flags: VCC_3V3 (POWER), GND (GND), TEST_SIG (NET_LABEL)
    flags = doc.list_primitives("net_flag")
    flag_map = {f.net_name: f for f in flags if isinstance(f, SCH_PrimitiveNetFlag)}
    assert set(flag_map.keys()) == {"VCC_3V3", "GND", "TEST_SIG"}
    assert flag_map["VCC_3V3"].flag_type == "POWER"
    assert flag_map["GND"].flag_type == "GND"
    assert flag_map["TEST_SIG"].flag_type == "NET_LABEL"

    # Net port: VOUT (OUTPUT)
    ports = doc.list_primitives("net_port")
    assert len(ports) == 1
    assert isinstance(ports[0], SCH_PrimitiveNetPort)
    assert ports[0].net_name == "VOUT"
    assert ports[0].direction == "OUTPUT"

    # Wires & explicit inferred junction at (130, 100) * 0.254
    wires = doc.list_primitives("wire")
    assert len(wires) == 5  # e50 (1) + e52 T-junction split into 3 branches + e54 (1)
    junctions = doc.list_primitives("junction")
    assert len(junctions) == 1
    assert isinstance(junctions[0], SCH_PrimitiveJunction)
    assert junctions[0].x == pytest.approx(sch_to_mm(130.0))
    assert junctions[0].y == pytest.approx(sch_to_mm(100.0))

    # Bus with parsed range members
    buses = doc.list_primitives("bus")
    assert len(buses) == 1
    assert isinstance(buses[0], SCH_PrimitiveBus)
    assert buses[0].bus_name == "DATA[0:3]"
    assert buses[0].members == ["DATA0", "DATA1", "DATA2", "DATA3"]

    # Graphics: line, polygon, rect, circle (abs radius!), arc, text (string fontSize "10")
    lines = doc.list_primitives("line")
    polys = doc.list_primitives("polygon")
    rects = doc.list_primitives("rectangle")
    circles = doc.list_primitives("circle")
    arcs = doc.list_primitives("arc")
    texts = doc.list_primitives("text")
    assert len(lines) == 1
    assert len(polys) == 1
    assert isinstance(polys[0], SCH_PrimitivePolygon) and polys[0].filled is True
    assert len(rects) == 1
    assert isinstance(rects[0], SCH_PrimitiveRectangle)
    assert rects[0].width == pytest.approx(sch_to_mm(40.0))
    assert rects[0].height == pytest.approx(sch_to_mm(30.0))
    assert rects[0].filled is True
    assert len(circles) == 1
    assert isinstance(circles[0], SCH_PrimitiveCircle)
    assert circles[0].radius == pytest.approx(sch_to_mm(15.0))
    assert len(arcs) == 1
    assert isinstance(arcs[0], SCH_PrimitiveArc)
    assert arcs[0].center.x == pytest.approx(sch_to_mm(150.0), abs=1e-4)
    assert arcs[0].center.y == pytest.approx(sch_to_mm(30.0), abs=1e-4)
    assert arcs[0].radius == pytest.approx(sch_to_mm(10.0), abs=1e-4)
    assert len(texts) == 1
    assert isinstance(texts[0], SCH_PrimitiveText)
    assert texts[0].text == "Voltage Divider"
    assert texts[0].font_size == pytest.approx(sch_to_mm(10.0))
    assert texts[0].rotation == pytest.approx(90.0)

    # Verify SCH_Netlist connectivity on imported sheet!
    netlist = SCH_Netlist().extract(doc, lib_registry=reg, schematic_name="Divider")
    nets_by_name = {n.net_name: n for n in netlist.nets}
    assert "VCC_3V3" in nets_by_name
    assert "VOUT" in nets_by_name
    assert "GND" in nets_by_name
    assert {(n.designator, n.pin_number) for n in nets_by_name["VCC_3V3"].nodes} == {("R1", "1")}
    assert {(n.designator, n.pin_number) for n in nets_by_name["VOUT"].nodes} == {("R1", "2"), ("R?", "1")}
    assert {(n.designator, n.pin_number) for n in nets_by_name["GND"].nodes} == {("R?", "2")}

    # Edit component value & designator before roundtrip export
    r_unannotated.designator = "R2"
    r_unannotated.value = "4.7k"

    exported = export_v2_schematic_sheet(doc, lib_registry=reg, sheet_native_meta=meta)
    jsonl_text = serialize_v2_jsonl(exported)
    reparsed = parse_v2_jsonl(jsonl_text)

    # Re-import exported V2 JSONL
    warnings2: list[NativeConversionWarning] = []
    doc2, meta2 = import_v2_schematic_sheet(
        reparsed,
        doc_uuid="sheet_001",
        name="DividerSheet",
        sheet_number=1,
        lib_registry=reg,
        symbol_types=sym_types,
        warnings=warnings2,
    )

    assert len(meta2["frame_records"]) == 1
    assert any(rec[0] == "OBJ" for rec in meta2["unmapped_records"])
    assert len(meta2["bus_entries"]) == 1

    comps2 = {meta2["id_map"][c.uuid]: c for c in doc2.list_primitives("component")}
    assert comps2["e20"].designator == "R2"
    assert comps2["e20"].value == "4.7k"
    assert comps2["e10"].value == "10k"

    # Re-imported arc & circle & rect & text match geometry
    arc2 = doc2.list_primitives("arc")[0]
    assert isinstance(arc2, SCH_PrimitiveArc)
    assert arc2.center.x == pytest.approx(arcs[0].center.x, abs=1e-4)
    assert arc2.center.y == pytest.approx(arcs[0].center.y, abs=1e-4)
    assert arc2.radius == pytest.approx(arcs[0].radius, abs=1e-4)

    # Netlist on roundtripped sheet matches with updated designator R2!
    netlist2 = SCH_Netlist().extract(doc2, lib_registry=reg, schematic_name="Divider2")
    nets2 = {n.net_name: n for n in netlist2.nets}
    assert {(n.designator, n.pin_number) for n in nets2["VOUT"].nodes} == {("R1", "2"), ("R2", "1")}
    assert {(n.designator, n.pin_number) for n in nets2["GND"].nodes} == {("R2", "2")}


def test_v2_netport_and_netflag_classification_without_symbol_types() -> None:
    """When symbol_types is omitted, Global Net Name -> NetFlag and Name without Device -> NetPort."""
    reg = LIB_LibrariesList(include_standard_parts=False)
    records: list[list[Any]] = [
        ["DOCTYPE", "SCH", "1.1"],
        ["HEAD", {"originX": 0, "originY": 0, "version": "2.1.20.89e71804", "maxId": 50}],
        ["FONTSTYLE", "st1", None, None, None, 10, None, None, None, None, 0, 0],
        # Power flag with Global Net Name (no symbol_types)
        ["COMPONENT", "e1", "", 10, 20, 0, 0, {}, 0],
        ["ATTR", "e2", "e1", "Global Net Name", "+5V", 0, 1, 10, 30, 0, "st1", 0],
        # NetPort with Name and NO Device (no symbol_types)
        ["COMPONENT", "e3", "", 40, 20, 0, 0, {}, 0],
        ["ATTR", "e4", "e3", "Name", "CLK_IN", 0, 1, 45, 20, 0, "st1", 0],
        ["ATTR", "e5", "e3", "Direction", "INPUT", 0, 0, None, None, 0, "st1", 0],
    ]
    warnings: list[NativeConversionWarning] = []
    doc, _ = import_v2_schematic_sheet(
        records,
        doc_uuid="sheet_heuristic",
        name="Heuristics",
        sheet_number=1,
        lib_registry=reg,
        symbol_types=None,
        warnings=warnings,
    )
    flags = doc.list_primitives("net_flag")
    ports = doc.list_primitives("net_port")
    assert len(flags) == 1
    assert isinstance(flags[0], SCH_PrimitiveNetFlag)
    assert flags[0].net_name == "+5V"
    assert flags[0].flag_type == "POWER"
    assert len(ports) == 1
    assert isinstance(ports[0], SCH_PrimitiveNetPort)
    assert ports[0].net_name == "CLK_IN"
    assert ports[0].direction == "INPUT"


def test_v2_degenerate_primitives_skipped_with_warnings_and_stashed() -> None:
    reg = LIB_LibrariesList(include_standard_parts=False)
    records: list[list[Any]] = [
        ["DOCTYPE", "SCH", "1.1"],
        ["HEAD", {"originX": 0, "originY": 0, "version": "2.1.20.89e71804", "maxId": 50}],
        ["LINESTYLE", "st1", None, None, None, None],
        ["FONTSTYLE", "st2", None, None, None, None, None, None, None, None, 0, 0],
        ["WIRE", "e1", [[10, 10, 10, 10]], "st1", 0],
        ["BUS", "e2", [[20, 20, 20, 20]], "st1", 0],
        ["TEXT", "e3", 10, 10, 0, "   ", "st2", 0],
        ["TEXT", "e4", 10, 10, 0, "", "st2", 0],
        ["POLY", "e5", [0, 0, 10, 0], True, "st1", 0],
        ["POLY", "e6", [0, 0], False, "st1", 0],
        ["RECT", "e7", 10, 10, 10, 30, 0, 0, 0, "st1", 0],
        ["CIRCLE", "e8", 10, 10, 0, "st1", 0],
        ["ARC", "e9", 0, 0, 10, 0, 20, 0, "st1", 0],  # collinear
    ]
    warnings: list[NativeConversionWarning] = []
    doc, meta = import_v2_schematic_sheet(
        records,
        doc_uuid="sheet_degen",
        name="Degenerate",
        sheet_number=1,
        lib_registry=reg,
        warnings=warnings,
    )
    assert doc.list_primitives() == []
    codes = {w.code for w in warnings}
    assert {
        "SCH_DEGENERATE_WIRE",
        "SCH_DEGENERATE_BUS",
        "SCH_EMPTY_TEXT",
        "SCH_DEGENERATE_POLY",
        "SCH_DEGENERATE_RECT",
        "SCH_DEGENERATE_CIRCLE",
        "SCH_DEGENERATE_ARC",
    }.issubset(codes)
    assert len(meta["skipped_records"]) == 9

    # Export preserves skipped records verbatim for lossless roundtrip
    exported = export_v2_schematic_sheet(doc, sheet_native_meta=meta)
    exported_ids = {rec[1] for rec in exported if len(rec) > 1 and isinstance(rec[1], str)}
    for raw_id in ("e1", "e2", "e3", "e4", "e5", "e6", "e7", "e8", "e9"):
        assert raw_id in exported_ids


def test_v3_y_down_flip_stream_roundtrip_and_y_up_conversion() -> None:
    """Verify V3 Y-DOWN flips Y coords (not rotation/mirror/radius) and roundtrips via V3 stream."""
    reg, ids, _ = _build_test_library()
    doc = SCH_Document(doc_uuid="v3_sheet_1", name="MainPage", sheet_number=1)
    dev_r = reg.get_device(ids["dev_r"])
    sym_r = reg.get_symbol(ids["sym_r"])

    # Place R1 at (25.4mm, 50.8mm) = (100, 200) in 10-mil Y-UP -> (100, -200) in V3 Y-DOWN
    doc.place_device(dev_r, sym_r, "R1", x=25.4, y=50.8, rotation=90.0, mirrored=True, value="4.7k")
    doc.create_net_flag("VCC", x=25.4, y=55.88, flag_type="POWER", rotation=0.0)
    doc.create_net_flag("LOCAL_SIG", x=30.48, y=50.8, flag_type="NET_LABEL", rotation=45.0)
    doc.create_net_port("OUT_A", x=25.4, y=45.72, direction="OUTPUT")
    doc.create_wire([(25.4, 55.88), (25.4, 60.96), (35.56, 60.96)], net_name="VCC")
    doc.create_bus([(10.16, 20.32), (30.48, 20.32)], bus_name="BUS[0:3]", members=["BUS0", "BUS1", "BUS2", "BUS3"])
    doc.create_line((0.0, 2.54), (10.16, 2.54), width=0.508)
    doc.create_polygon([(0.0, 10.16), (10.16, 10.16), (5.08, 20.32)], stroke_width=0.254, filled=True)
    doc.create_rectangle(2.54, 5.08, 7.62, 10.16, stroke_width=0.254, filled=True)
    doc.create_circle((12.7, 25.4), radius=2.54, width=0.254, filled=False)
    doc.create_arc((25.4, 25.4), radius=5.08, start_angle=0.0, end_angle=90.0, width=0.254)
    doc.create_text("Hello V3", x=5.08, y=15.24, font_size=2.54, rotation=180.0)

    v3_exported = export_v3_schematic_sheet(
        doc,
        sheet_uuid="1122334455667788",
        sch_uuid="8877665544332211",
        y_down=True,
        lib_registry=reg,
    )

    # Check raw V3 Y-DOWN coordinates directly: Y must be negated, rotation/mirror/radius unchanged!
    assert isinstance(v3_exported["records"], dict)
    assert ("META", "META") in v3_exported["records"]
    assert v3_exported["records"][("META", "META")]["schematic"] == "8877665544332211"

    comp_rec = next(
        r for r in v3_exported["ordered_records"]
        if r["type"] == "COMPONENT" and r["data"].get("partId")
    )
    assert comp_rec["data"]["x"] == pytest.approx(100.0)
    assert comp_rec["data"]["y"] == pytest.approx(-200.0)
    assert comp_rec["data"]["rotation"] == pytest.approx(90.0)
    assert comp_rec["data"]["isMirror"] is True
    assert "yAxisDirection" not in comp_rec["data"]

    circ_rec = next(r for r in v3_exported["ordered_records"] if r["type"] == "CIRCLE")
    assert circ_rec["data"]["centerX"] == pytest.approx(50.0)
    assert circ_rec["data"]["centerY"] == pytest.approx(-100.0)
    assert circ_rec["data"]["radius"] == pytest.approx(10.0)

    txt_rec = next(r for r in v3_exported["ordered_records"] if r["type"] == "TEXT")
    assert txt_rec["data"]["x"] == pytest.approx(20.0)
    assert txt_rec["data"]["y"] == pytest.approx(-60.0)
    assert txt_rec["data"]["rotation"] == pytest.approx(180.0)

    # Serialize through V3 || stream and parse back!
    stream_text = serialize_v3_stream([v3_exported])
    parsed_docs = parse_v3_stream(stream_text)
    assert len(parsed_docs) == 1

    warnings: list[NativeConversionWarning] = []
    doc_rt, meta_rt = import_v3_schematic_sheet(
        parsed_docs[0],
        doc_uuid="v3_sheet_1",
        name="MainPage",
        sheet_number=1,
        lib_registry=reg,
        y_down=True,
        warnings=warnings,
    )
    assert warnings == []

    comps_rt = doc_rt.list_primitives("component")
    assert len(comps_rt) == 1
    assert comps_rt[0].designator == "R1"
    assert comps_rt[0].value == "4.7k"
    assert comps_rt[0].x == pytest.approx(25.4, abs=1e-4)
    assert comps_rt[0].y == pytest.approx(50.8, abs=1e-4)
    assert comps_rt[0].rotation == pytest.approx(90.0)
    assert comps_rt[0].mirrored is True

    flags_rt = {f.net_name: f for f in doc_rt.list_primitives("net_flag")}
    assert flags_rt["VCC"].flag_type == "POWER"
    assert flags_rt["VCC"].y == pytest.approx(55.88, abs=1e-4)
    assert flags_rt["LOCAL_SIG"].flag_type == "NET_LABEL"
    assert flags_rt["LOCAL_SIG"].rotation == pytest.approx(45.0)

    ports_rt = doc_rt.list_primitives("net_port")
    assert len(ports_rt) == 1
    assert ports_rt[0].net_name == "OUT_A"
    assert ports_rt[0].direction == "OUTPUT"
    assert ports_rt[0].y == pytest.approx(45.72, abs=1e-4)

    wires_rt = doc_rt.list_primitives("wire")
    assert len(wires_rt) == 1
    assert wires_rt[0].net_name == "VCC"
    assert len(wires_rt[0].points) == 3
    assert wires_rt[0].points[1].y == pytest.approx(60.96, abs=1e-4)

    buses_rt = doc_rt.list_primitives("bus")
    assert len(buses_rt) == 1
    assert buses_rt[0].bus_name == "BUS[0:3]"
    assert buses_rt[0].members == ["BUS0", "BUS1", "BUS2", "BUS3"]

    rect_rt = doc_rt.list_primitives("rectangle")[0]
    assert rect_rt.x == pytest.approx(2.54, abs=1e-4)
    assert rect_rt.y == pytest.approx(5.08, abs=1e-4)
    assert rect_rt.width == pytest.approx(7.62, abs=1e-4)
    assert rect_rt.height == pytest.approx(10.16, abs=1e-4)
    assert rect_rt.filled is True

    arc_rt = doc_rt.list_primitives("arc")[0]
    assert arc_rt.center.x == pytest.approx(25.4, abs=1e-4)
    assert arc_rt.center.y == pytest.approx(25.4, abs=1e-4)
    assert arc_rt.radius == pytest.approx(5.08, abs=1e-4)

    txt_rt = doc_rt.list_primitives("text")[0]
    assert txt_rt.text == "Hello V3"
    assert txt_rt.y == pytest.approx(15.24, abs=1e-4)
    assert txt_rt.font_size == pytest.approx(2.54, abs=1e-4)
    assert txt_rt.rotation == pytest.approx(180.0)

    # Also test V4 .eprj3 mode (y_down=False, yAxisDirection="up")
    v3_yup = export_v3_schematic_sheet(
        doc_rt,
        sheet_uuid="1122334455667788",
        sch_uuid="8877665544332211",
        y_down=False,
        lib_registry=reg,
        sheet_native_meta=meta_rt,
    )
    comp_yup = next(
        r for r in v3_yup["ordered_records"]
        if r["type"] == "COMPONENT" and r["data"].get("partId")
    )
    assert comp_yup["data"]["y"] == pytest.approx(200.0)
    assert comp_yup["data"]["yAxisDirection"] == "up"

    warnings_yup: list[NativeConversionWarning] = []
    doc_yup, _ = import_v3_schematic_sheet(
        v3_yup,
        doc_uuid="v3_sheet_1",
        name="MainPage",
        sheet_number=1,
        lib_registry=reg,
        y_down=False,
        warnings=warnings_yup,
    )
    assert doc_yup.list_primitives("component")[0].y == pytest.approx(50.8, abs=1e-4)

    # Also verify records-only V3 dict (without ordered_records) imports identically
    v3_records_only = {
        "doc_head": v3_yup["doc_head"],
        "records": v3_yup["records"],
    }
    warnings_ro: list[NativeConversionWarning] = []
    doc_ro, _ = import_v3_schematic_sheet(
        v3_records_only,
        doc_uuid="v3_sheet_1",
        name="MainPage",
        sheet_number=1,
        lib_registry=reg,
        y_down=False,
        warnings=warnings_ro,
    )
    assert len(doc_ro.list_primitives("component")) == 1
    assert len(doc_ro.list_primitives("wire")) == 1
    assert len(doc_ro.list_primitives("bus")) == 1


def test_v3_degenerate_primitives_guarded() -> None:
    reg = LIB_LibrariesList(include_standard_parts=False)
    v3_doc: dict[str, Any] = {
        "doc_head": {"docType": "SCH_PAGE", "uuid": "abcd1234abcd1234", "client": "0000000000000001"},
        "records": {},
        "ordered_records": [
            {"type": "WIRE", "id": "w_empty", "ticket": 1, "data": {"locked": False, "zIndex": 1}},
            {"type": "LINE", "id": "l_zero", "ticket": 2, "data": {"lineGroup": "w_empty", "startX": 5, "startY": 5, "endX": 5, "endY": 5}},
            {"type": "TEXT", "id": "t_empty", "ticket": 3, "data": {"x": 0, "y": 0, "rotation": 0, "value": "  "}},
            {"type": "POLY", "id": "p_bad", "ticket": 4, "data": {"points": [{"x": 0, "y": 0}, {"x": 10, "y": 0}], "closed": True}},
            {"type": "CIRCLE", "id": "c_zero", "ticket": 5, "data": {"centerX": 0, "centerY": 0, "radius": 0}},
            {"type": "ARC", "id": "a_col", "ticket": 6, "data": {"startX": 0, "startY": 0, "referX": 5, "referY": 0, "endX": 10, "endY": 0}},
        ],
    }
    warnings: list[NativeConversionWarning] = []
    doc, meta = import_v3_schematic_sheet(
        v3_doc,
        doc_uuid="v3_degen",
        name="V3Degen",
        sheet_number=1,
        lib_registry=reg,
        y_down=True,
        warnings=warnings,
    )
    assert doc.list_primitives() == []
    codes = {w.code for w in warnings}
    assert {
        "SCH_DEGENERATE_WIRE",
        "SCH_EMPTY_TEXT",
        "SCH_DEGENERATE_POLY",
        "SCH_DEGENERATE_CIRCLE",
        "SCH_DEGENERATE_ARC",
    }.issubset(codes)
    assert len(meta["skipped_records"]) >= 5


def _load_real_eprj2_sheet(
    eprj2_path: Path,
) -> tuple[SCH_Document, dict[str, Any], LIB_LibrariesList, dict[str, int], list[NativeConversionWarning]]:
    bundle = read_eprj2_sqlite(eprj2_path)
    warnings: list[NativeConversionWarning] = []
    sym_records = {
        uid: parse_v2_jsonl(txt) for uid, txt in bundle.get("symbol_texts", {}).items()
    }
    fp_records = {
        uid: parse_v2_jsonl(txt) for uid, txt in bundle.get("footprint_texts", {}).items()
    }
    lib_reg, _ = import_native_library(
        bundle.get("devices", {}),
        bundle.get("symbols", {}),
        bundle.get("footprints", {}),
        sym_records,
        fp_records,
        warnings=warnings,
    )
    symbol_types: dict[str, int] = {}
    for uid, smeta in bundle.get("symbols", {}).items():
        if isinstance(smeta, dict) and smeta.get("type") is not None:
            symbol_types[uid] = int(smeta["type"])

    sheet_texts: dict[str, str] = bundle.get("sheet_texts", {})
    assert sheet_texts, f"No schematic sheets found in {eprj2_path.name}"
    first_sheet_key, first_sheet_text = next(iter(sheet_texts.items()))
    records = parse_v2_jsonl(first_sheet_text)
    doc, meta = import_v2_schematic_sheet(
        records,
        doc_uuid=first_sheet_key,
        name="p1",
        sheet_number=1,
        lib_registry=lib_reg,
        symbol_types=symbol_types,
        warnings=warnings,
    )
    return (doc, meta, lib_reg, symbol_types, warnings)


@pytest.mark.skipif(not QUICKSTART_EPRJ2.exists(), reason="EasyEDA Pro Quickstart sample not installed")
def test_real_quickstart_schematic_import_netlist_and_roundtrip() -> None:
    doc, meta, lib_reg, symbol_types, warnings = _load_real_eprj2_sheet(QUICKSTART_EPRJ2)

    # Sheet frame & OBJ images stashed cleanly
    assert len(meta["frame_records"]) == 1
    assert sum(1 for rec in meta["unmapped_records"] if rec and rec[0] == "OBJ") == 3

    comps = doc.list_primitives("component")
    flags = doc.list_primitives("net_flag")
    ports = doc.list_primitives("net_port")
    wires = doc.list_primitives("wire")
    junctions = doc.list_primitives("junction")
    texts = doc.list_primitives("text")
    polys = doc.list_primitives("polygon")

    assert len(comps) == 34
    assert len(flags) >= 15
    assert len(ports) >= 2
    assert len(wires) >= 34
    assert len(junctions) >= 10
    assert len(texts) == 11
    assert len(polys) == 5

    # Verify designators include multi-part U3 (with clean per-part pin isolation) and standard parts DC1, D1, R1
    designators = [c.designator for c in comps if isinstance(c, SCH_PrimitiveComponent)]
    assert "DC1" in designators
    assert "D1" in designators
    assert "R1" in designators
    assert designators.count("U3") == 2
    u3_parts = {
        c.attributes.get("_native_part_name"): [p.pin_number for p in c.pins]
        for c in comps
        if isinstance(c, SCH_PrimitiveComponent) and c.designator == "U3"
    }
    assert u3_parts["TL072CP.1"] == ["1", "2", "3", "4", "8"]
    assert u3_parts["TL072CP.2"] == ["5", "6", "7"]

    # Netlist extraction works cleanly on the real schematic with zero conflicts
    netlist = SCH_Netlist().extract(doc, lib_registry=lib_reg, schematic_name="Quickstart")
    assert netlist.conflicts == []
    net_names = {n.net_name for n in netlist.nets}
    assert {"VCC", "VCC_IN", "GND", "VO1", "VO2"}.issubset(net_names)
    assert len(netlist.nets) == 19
    nets_by_name = {
        n.net_name: {(nd.designator, nd.pin_number) for nd in n.nodes}
        for n in netlist.nets
    }
    assert ("U3", "1") in nets_by_name["NET_C7_1"]
    assert ("U3", "7") not in nets_by_name["NET_C7_1"]

    # V2 export -> re-import roundtrip preserves components, flags, ports, frame, and nets
    exported = export_v2_schematic_sheet(doc, lib_registry=lib_reg, sheet_native_meta=meta)
    reparsed = parse_v2_jsonl(serialize_v2_jsonl(exported))
    warnings2: list[NativeConversionWarning] = []
    doc2, meta2 = import_v2_schematic_sheet(
        reparsed,
        doc_uuid=doc.doc_uuid,
        name=doc.name,
        sheet_number=doc.sheet_number,
        lib_registry=lib_reg,
        symbol_types=symbol_types,
        warnings=warnings2,
    )
    assert len(doc2.list_primitives("component")) == len(comps)
    assert len(doc2.list_primitives("net_flag")) == len(flags)
    assert len(doc2.list_primitives("net_port")) == len(ports)
    assert len(doc2.list_primitives("text")) == len(texts)
    assert len(meta2["frame_records"]) == 1

    netlist2 = SCH_Netlist().extract(doc2, lib_registry=lib_reg, schematic_name="QuickstartRT")
    assert {n.net_name for n in netlist2.nets} == net_names

    # Cross-format V2 -> SCH_Document -> V3 (.epro2 y_down=True) -> SCH_Document preserves exact netlist!
    v3_doc = export_v3_schematic_sheet(
        doc,
        sheet_uuid="1111222233334444",
        sch_uuid="5555666677778888",
        y_down=True,
        lib_registry=lib_reg,
    )
    v3_parsed = parse_v3_stream(serialize_v3_stream([v3_doc]))
    warnings3: list[NativeConversionWarning] = []
    doc3, _ = import_v3_schematic_sheet(
        v3_parsed[0],
        doc_uuid=doc.doc_uuid,
        name=doc.name,
        sheet_number=doc.sheet_number,
        lib_registry=lib_reg,
        y_down=True,
        warnings=warnings3,
    )
    assert warnings3 == []
    netlist3 = SCH_Netlist().extract(doc3, lib_registry=lib_reg, schematic_name="QuickstartV3")
    nets3 = {
        n.net_name: {(nd.designator, nd.pin_number) for nd in n.nodes}
        for n in netlist3.nets
    }
    assert nets3 == nets_by_name
    _ = warnings


@pytest.mark.skipif(not FPC_EPRJ2.exists(), reason="EasyEDA Pro FPC sample not installed")
def test_real_fpc_schematic_import() -> None:
    doc, meta, lib_reg, _, _ = _load_real_eprj2_sheet(FPC_EPRJ2)
    assert len(meta["frame_records"]) == 1
    assert len(doc.list_primitives("component")) == 2
    assert len(doc.list_primitives("wire")) == 16
    netlist = SCH_Netlist().extract(doc, lib_registry=lib_reg, schematic_name="FPC")
    assert len(netlist.nets) >= 16


def test_sch_mapper_has_zero_ast_stubs() -> None:
    """Verify src/jlceda/dmt/native/sch_mapper.py passes the strict AST zero-stub policy."""
    target = Path(__file__).resolve().parents[1] / "src" / "jlceda" / "dmt" / "native" / "sch_mapper.py"
    source = target.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(target))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = list(node.body)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            body = body[1:]
        assert body, f"{node.name} has empty body"
        assert not all(
            isinstance(stmt, ast.Pass)
            or (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and stmt.value.value is Ellipsis
            )
            for stmt in body
        ), f"{node.name} has pass/ellipsis stub body"
        for stmt in ast.walk(node):
            if isinstance(stmt, ast.Raise) and stmt.exc is not None:
                exc_name = (
                    stmt.exc.func.id
                    if isinstance(stmt.exc, ast.Call) and isinstance(stmt.exc.func, ast.Name)
                    else (stmt.exc.id if isinstance(stmt.exc, ast.Name) else "")
                )
                assert exc_name != "NotImplementedError", f"{node.name} raises NotImplementedError"
