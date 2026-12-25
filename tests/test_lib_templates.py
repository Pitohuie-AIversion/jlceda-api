"""Comprehensive unit and DRC/serialization tests for jlceda.lib.templates."""

from __future__ import annotations

import math
from typing import Any

import pytest

from jlceda.core.errors import NotFoundError, ValidationError
from jlceda.core.geometry import Point2D
from jlceda.dmt.native.jsonl import parse_v3_stream, serialize_v3_stream
from jlceda.dmt.native.lib_mapper import (
    export_v2_footprint,
    export_v3_footprint_doc,
    export_v3_symbol_doc,
    import_v2_footprint,
    import_v3_footprint_doc,
    import_v3_symbol_doc,
)
from jlceda.dmt.native.models import NativeConversionWarning
from jlceda.lib.models import (
    LIB_Classification,
    LIB_Device,
    LIB_Footprint,
    PadType,
    PinElectricalType,
)
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.lib.templates import (
    FOOTPRINT_TEMPLATES,
    SCH_GRID_MM,
    build_footprint_from_template,
    build_grid_symbol,
    list_footprint_templates,
    normalize_template_name,
)
from jlceda.pcb.autoroute import AutoRouteConfig, auto_route_board
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.drc import PCB_DRC, DrcRules
from jlceda.pcb.primitives import PCB_PrimitivePad, distance_between_shapes, pad_to_shape
from jlceda.sch.document import SCH_Document
from jlceda.sch.netlist import SCH_Netlist

REQUIRED_TEMPLATES = (
    "0402_SMD",
    "0603_SMD",
    "0805_SMD",
    "1206_SMD",
    "SOT-23",
    "SOT-23-5",
    "SOT-23-6",
    "SOT-223",
    "SOIC-8",
    "SOIC-16",
    "TSSOP-16",
    "TSSOP-20",
    "QFN-16",
    "QFN-24",
    "QFN-32",
    "LQFP-32",
    "LQFP-48",
    "LQFP-64",
    "DIP-8",
    "DIP-16",
    "HDR-1x2",
    "HDR-1x4",
    "HDR-1x6",
    "HDR-1x8",
    "HDR-2x5",
)

EXPECTED_PAD_COUNTS: dict[str, int] = {
    "0402_SMD": 2,
    "0603_SMD": 2,
    "0805_SMD": 2,
    "1206_SMD": 2,
    "SOT-23": 3,
    "SOT-23-5": 5,
    "SOT-23-6": 6,
    "SOT-223": 4,
    "SOIC-8": 8,
    "SOIC-16": 16,
    "TSSOP-16": 16,
    "TSSOP-20": 20,
    "QFN-16": 16,
    "QFN-24": 24,
    "QFN-32": 32,
    "LQFP-32": 32,
    "LQFP-48": 48,
    "LQFP-64": 64,
    "DIP-8": 8,
    "DIP-16": 16,
    "HDR-1x2": 2,
    "HDR-1x4": 4,
    "HDR-1x6": 6,
    "HDR-1x8": 8,
    "HDR-2x5": 10,
}


def _pad_shapes(fp: LIB_Footprint) -> list[tuple[str, tuple[Any, ...]]]:
    shapes: list[tuple[str, tuple[Any, ...]]] = []
    for pad in fp.pads:
        prim = PCB_PrimitivePad(
            pad_number=pad.pad_number,
            shape=pad.shape,
            pad_type=pad.pad_type,
            layer=pad.layer,
            x=pad.x,
            y=pad.y,
            width=pad.width,
            height=pad.height,
            drill_diameter=pad.drill_diameter or (1.0 if pad.pad_type == PadType.THT else 0.0),
            rotation=pad.rotation,
        )
        shapes.append((pad.pad_number, pad_to_shape(prim)))
    return shapes


def _min_pad_clearance(fp: LIB_Footprint) -> float:
    shapes = _pad_shapes(fp)
    min_d = float("inf")
    for i in range(len(shapes)):
        for j in range(i + 1, len(shapes)):
            d = distance_between_shapes(shapes[i][1], shapes[j][1])
            if d < min_d:
                min_d = d
    return min_d


def _check_footprint_on_board_drc(fp: LIB_Footprint) -> None:
    board = PCB_Document(name="DrcCheck")
    board.set_board_outline([(-25, -25), (25, -25), (25, 25), (-25, 25)], auto_close=True)
    board.place_component("U1", fp, x=0.0, y=0.0)
    for silk in fp.silkscreen:
        if silk["type"] == "line":
            board.create_track(
                (silk["x1"], silk["y1"]),
                (silk["x2"], silk["y2"]),
                width=silk["width"],
                layer=silk["layer"],
            )
        elif silk["type"] == "poly":
            pts = silk["points"]
            for i in range(len(pts) - 1):
                board.create_track(pts[i], pts[i + 1], width=silk["width"], layer=silk["layer"])
            if silk.get("closed") and len(pts) >= 2:
                board.create_track(pts[-1], pts[0], width=silk["width"], layer=silk["layer"])

    report = PCB_DRC().check(board, rules=DrcRules(check_unrouted=False))
    assert report.error_count == 0, f"{fp.name} DRC errors: {report.violations}"
    assert report.warning_count == 0, f"{fp.name} DRC warnings: {report.violations}"


def test_all_required_templates_present_and_listed() -> None:
    for name in REQUIRED_TEMPLATES:
        assert name in FOOTPRINT_TEMPLATES
    listed = list_footprint_templates()
    listed_by_name = {item["name"]: item for item in listed}
    for name in REQUIRED_TEMPLATES:
        assert name in listed_by_name
        assert listed_by_name[name]["pin_count"] == EXPECTED_PAD_COUNTS[name]


@pytest.mark.parametrize("template_name", REQUIRED_TEMPLATES)
def test_build_every_template_pads_silkscreen_and_drc(template_name: str) -> None:
    fp = build_footprint_from_template(template_name)
    assert fp.name == template_name
    assert len(fp.pads) == EXPECTED_PAD_COUNTS[template_name]
    assert fp.validate_footprint() == []
    assert fp.courtyard is not None
    assert len(fp.silkscreen) >= 2

    # Pad-to-pad clearance >= 0.15 mm
    assert _min_pad_clearance(fp) >= 0.15 - 1e-6

    # Silkscreen entries conform to v3 serializer schema & stay >= 0.15 mm outside all pads
    pad_shapes = _pad_shapes(fp)
    for silk in fp.silkscreen:
        assert silk["layer"] == 3
        assert silk["width"] == pytest.approx(0.15)
        if silk["type"] == "line":
            silk_shape = (
                "capsule",
                Point2D(x=silk["x1"], y=silk["y1"]),
                Point2D(x=silk["x2"], y=silk["y2"]),
                silk["width"] * 0.5,
            )
            for pad_num, p_shape in pad_shapes:
                dist = distance_between_shapes(silk_shape, p_shape)
                assert dist >= 0.15 - 1e-6, (
                    f"{template_name} silkscreen too close to pad {pad_num}: {dist:.4f} mm"
                )

    _check_footprint_on_board_drc(fp)


@pytest.mark.parametrize(
    ("template_name", "expected_ep_size"),
    [
        ("QFN-16", 1.50),
        ("QFN-24", 2.40),
        ("QFN-32", 3.40),
    ],
)
def test_qfn_exposed_pad_and_050_pitch_invariants(
    template_name: str, expected_ep_size: float
) -> None:
    fp_no_ep = build_footprint_from_template(template_name, exposed_pad=False)
    assert len(fp_no_ep.pads) == EXPECTED_PAD_COUNTS[template_name]
    assert all(p.pad_number != "EP" for p in fp_no_ep.pads)

    fp_ep = build_footprint_from_template(template_name, exposed_pad=True)
    assert len(fp_ep.pads) == EXPECTED_PAD_COUNTS[template_name] + 1
    ep_pad = fp_ep.get_pad("EP")
    assert ep_pad.x == 0.0
    assert ep_pad.y == 0.0
    assert ep_pad.width == pytest.approx(expected_ep_size)
    assert ep_pad.height == pytest.approx(expected_ep_size)

    # Check 0.50 mm pitch pad width <= 0.28 mm & adjacent pad clearance >= 0.22 mm
    for pad in fp_ep.pads:
        if pad.pad_number == "EP":
            continue
        assert min(pad.width, pad.height) <= 0.28 + 1e-9

    assert _min_pad_clearance(fp_ep) >= 0.22 - 1e-6

    # Check EP-to-perimeter-pad edge clearance >= 0.25 mm
    ep_shape = pad_to_shape(
        PCB_PrimitivePad(
            pad_number="EP",
            x=ep_pad.x,
            y=ep_pad.y,
            width=ep_pad.width,
            height=ep_pad.height,
        )
    )
    for pad in fp_ep.pads:
        if pad.pad_number == "EP":
            continue
        perim_shape = pad_to_shape(
            PCB_PrimitivePad(
                pad_number=pad.pad_number,
                x=pad.x,
                y=pad.y,
                width=pad.width,
                height=pad.height,
            )
        )
        ep_dist = distance_between_shapes(ep_shape, perim_shape)
        assert ep_dist >= 0.25 - 1e-6, f"{template_name} EP clearance {ep_dist:.4f} < 0.25 mm"

    _check_footprint_on_board_drc(fp_ep)


@pytest.mark.parametrize("template_name", ["LQFP-48", "LQFP-64"])
def test_lqfp_050_pitch_invariants(template_name: str) -> None:
    fp = build_footprint_from_template(template_name)
    for pad in fp.pads:
        assert min(pad.width, pad.height) <= 0.28 + 1e-9
    assert _min_pad_clearance(fp) >= 0.22 - 1e-6


@pytest.mark.parametrize(
    "template_name",
    ["SOIC-8", "SOIC-16", "TSSOP-16", "TSSOP-20", "DIP-8", "DIP-16"],
)
def test_dual_row_counter_clockwise_numbering(template_name: str) -> None:
    fp = build_footprint_from_template(template_name)
    n = len(fp.pads)
    half = n // 2
    p1 = fp.get_pad("1")
    p_bot_left = fp.get_pad(str(half))
    p_bot_right = fp.get_pad(str(half + 1))
    p_top_right = fp.get_pad(str(n))

    assert p1.x < 0.0 and p1.y > 0.0
    assert p_bot_left.x < 0.0 and p_bot_left.y < 0.0
    assert p_bot_right.x > 0.0 and p_bot_right.y < 0.0
    assert p_top_right.x > 0.0 and p_top_right.y > 0.0
    assert math.isclose(p1.y, p_top_right.y, abs_tol=1e-6)
    assert math.isclose(p_bot_left.y, p_bot_right.y, abs_tol=1e-6)


@pytest.mark.parametrize("template_name", ["QFN-16", "QFN-24", "QFN-32", "LQFP-32", "LQFP-48", "LQFP-64"])
def test_quad_counter_clockwise_numbering(template_name: str) -> None:
    fp = build_footprint_from_template(template_name)
    n = len(fp.pads)
    k = n // 4
    # Left side top-to-bottom: 1..k
    assert fp.get_pad("1").x < 0.0 and fp.get_pad("1").y > 0.0
    assert fp.get_pad(str(k)).x < 0.0 and fp.get_pad(str(k)).y < 0.0
    # Bottom side left-to-right: k+1..2k
    assert fp.get_pad(str(k + 1)).y < 0.0 and fp.get_pad(str(k + 1)).x < 0.0
    assert fp.get_pad(str(2 * k)).y < 0.0 and fp.get_pad(str(2 * k)).x > 0.0
    # Right side bottom-to-top: 2k+1..3k
    assert fp.get_pad(str(2 * k + 1)).x > 0.0 and fp.get_pad(str(2 * k + 1)).y < 0.0
    assert fp.get_pad(str(3 * k)).x > 0.0 and fp.get_pad(str(3 * k)).y > 0.0
    # Top side right-to-left: 3k+1..4k
    assert fp.get_pad(str(3 * k + 1)).y > 0.0 and fp.get_pad(str(3 * k + 1)).x > 0.0
    assert fp.get_pad(str(4 * k)).y > 0.0 and fp.get_pad(str(4 * k)).x < 0.0


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("SOIC8", "SOIC-8"),
        ("soic-8", "SOIC-8"),
        ("sop8", "SOIC-8"),
        ("SOT23", "SOT-23"),
        ("sot-23-5", "SOT-23-5"),
        ("sot236", "SOT-23-6"),
        ("sot223", "SOT-223"),
        ("QFN24", "QFN-24"),
        ("qfn_32", "QFN-32"),
        ("LQFP48", "LQFP-48"),
        ("lqfp-64", "LQFP-64"),
        ("0603", "0603_SMD"),
        ("0402", "0402_SMD"),
        ("0805-smd", "0805_SMD"),
        ("1206", "1206_SMD"),
        ("dip8", "DIP-8"),
        ("DIP_16", "DIP-16"),
        ("hdr_1x4", "HDR-1x4"),
        ("hdr1x8", "HDR-1x8"),
        ("HDR_2X5", "HDR-2x5"),
        ("tssop16", "TSSOP-16"),
        ("tssop-20", "TSSOP-20"),
    ],
)
def test_normalize_template_name_aliases(raw_name: str, expected: str) -> None:
    assert normalize_template_name(raw_name) == expected


def test_template_validation_errors() -> None:
    with pytest.raises(ValidationError):
        normalize_template_name("   ")
    with pytest.raises(NotFoundError):
        normalize_template_name("BGA-999")
    with pytest.raises(ValidationError):
        build_footprint_from_template("0603", exposed_pad=True)
    with pytest.raises(ValidationError):
        build_footprint_from_template("QFN-24", exposed_pad="yes")  # type: ignore[arg-type]


@pytest.mark.parametrize("template_name", ["0603_SMD", "SOIC-8", "QFN-24", "LQFP-48", "DIP-8", "HDR-2x5"])
def test_v3_and_v2_footprint_serialization_roundtrip(template_name: str) -> None:
    fp = build_footprint_from_template(
        template_name,
        name=f"CUSTOM_{template_name}",
        exposed_pad=(template_name == "QFN-24"),
    )
    v3_doc = export_v3_footprint_doc(fp)
    stream = serialize_v3_stream([v3_doc])
    parsed = parse_v3_stream(stream)
    assert len(parsed) == 1
    warnings: list[NativeConversionWarning] = []
    imported_v3, _ = import_v3_footprint_doc(parsed[0], warnings=warnings)
    assert imported_v3.name == fp.name
    assert len(imported_v3.pads) == len(fp.pads)
    assert len(imported_v3.silkscreen) == len(fp.silkscreen)
    assert warnings == []

    v2_recs = export_v2_footprint(fp)
    warnings_v2: list[NativeConversionWarning] = []
    imported_v2, _ = import_v2_footprint(fp.uuid, {"title": fp.name}, v2_recs, warnings=warnings_v2)
    assert len(imported_v2.pads) == len(fp.pads)
    assert len(imported_v2.silkscreen) == len(fp.silkscreen)
    assert warnings_v2 == []


def test_build_grid_symbol_four_sides_and_254_alignment() -> None:
    pins = [
        {"number": "1", "name": "VCC", "electrical_type": "POWER_IN", "side": "top"},
        {"number": "2", "name": "GND", "electrical_type": "POWER_IN", "side": "bottom"},
        {"number": "3", "name": "IN_A", "electrical_type": "INPUT", "side": "left"},
        {"number": "4", "name": "IN_B", "electrical_type": "INPUT", "side": "left"},
        {"number": "5", "name": "IO_1", "electrical_type": "BIDIRECTIONAL", "side": "right"},
        {"number": "6", "name": "OUT_1", "electrical_type": "OUTPUT", "side": "right"},
        {"number": "7", "name": "NC_1", "electrical_type": "NC", "side": "right"},
        {"number": "8", "name": "SDA", "electrical_type": "OPEN_COLLECTOR", "side": "bottom"},
    ]
    sym = build_grid_symbol("ESP32_MINI", "U", pins)
    assert sym.name == "ESP32_MINI"
    assert sym.designator_prefix == "U"
    assert len(sym.pins) == 8
    assert sym.validate_symbol() == []
    assert any(g.get("type") == "rect" for g in sym.graphics)

    coords: set[tuple[float, float]] = set()
    for p in sym.pins:
        gx = round(p.x / SCH_GRID_MM)
        gy = round(p.y / SCH_GRID_MM)
        assert math.isclose(p.x, gx * SCH_GRID_MM, abs_tol=1e-9), f"pin {p.pin_number} x={p.x} off grid"
        assert math.isclose(p.y, gy * SCH_GRID_MM, abs_tol=1e-9), f"pin {p.pin_number} y={p.y} off grid"
        coords.add((round(p.x, 4), round(p.y, 4)))
    assert len(coords) == 8

    # V3 symbol roundtrip
    v3_sym = export_v3_symbol_doc(sym)
    parsed_sym = parse_v3_stream(serialize_v3_stream([v3_sym]))
    assert len(parsed_sym) == 1
    warnings: list[NativeConversionWarning] = []
    roundtrip_sym, _ = import_v3_symbol_doc(parsed_sym[0], warnings=warnings)
    assert len(roundtrip_sym.pins) == 8
    assert warnings == []


def test_build_grid_symbol_auto_side_and_validation() -> None:
    sym = build_grid_symbol(
        "AUTO_4P",
        "U",
        [
            {"number": "1"},
            {"number": "2", "electrical_type": "io"},
            {"number": "3", "electrical_type": "out"},
            {"number": "4", "electrical_type": "power"},
        ],
    )
    assert len(sym.pins) == 4
    assert sym.get_pin("2").electrical_type == PinElectricalType.BIDIRECTIONAL
    assert sym.get_pin("3").electrical_type == PinElectricalType.OUTPUT
    assert sym.get_pin("4").electrical_type == PinElectricalType.POWER_IN
    for p in sym.pins:
        assert math.isclose(p.x, round(p.x / SCH_GRID_MM) * SCH_GRID_MM, abs_tol=1e-9)
        assert math.isclose(p.y, round(p.y / SCH_GRID_MM) * SCH_GRID_MM, abs_tol=1e-9)

    with pytest.raises(ValidationError):
        build_grid_symbol("EMPTY", "U", [])
    with pytest.raises(ValidationError):
        build_grid_symbol("DUP", "U", [{"number": "1"}, {"number": "1"}])
    with pytest.raises(ValidationError):
        build_grid_symbol("BAD_SIDE", "U", [{"number": "1", "side": "diagonal"}])
    with pytest.raises(ValidationError):
        build_grid_symbol("BAD_ELEC", "U", [{"number": "1", "electrical_type": "ANALOG"}])


def test_qfn24_custom_device_end_to_end_fine_pitch_routing_and_drc() -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    fp = build_footprint_from_template("QFN-24", name="QFN-24-TEST", exposed_pad=True)
    pins = [
        {"number": str(i), "name": f"P{i}", "electrical_type": "PASSIVE", "side": "left" if i <= 12 else "right"}
        for i in range(1, 25)
    ]
    sym = build_grid_symbol("MY_QFN24_IC", "U", pins)
    reg.register_footprint(fp)
    reg.register_symbol(sym)
    dev = LIB_Device(
        name="MY_QFN24_IC",
        classification=LIB_Classification.IC,
        symbol_uuid=sym.uuid,
        footprint_uuid=fp.uuid,
        pin_map={str(i): str(i) for i in range(1, 25)},
    )
    reg.register_device(dev)

    sch = SCH_Document(name="Sheet1")
    u1 = sch.place_device(dev, sym, designator="U1", x=25.4, y=25.4)
    r_dev = reg.get_device("R_0603")
    r1 = sch.place_device(r_dev, reg.get_symbol(r_dev.symbol_uuid), designator="R1", x=60.96, y=25.4, value="10k")
    p1 = u1.world_pin_position("1")
    p13 = u1.world_pin_position("13")
    r_p1 = r1.world_pin_position("1")
    r_p2 = r1.world_pin_position("2")
    sch.create_wire([p1, (p1.x - 5.08, p1.y)], net_name="SIG_A")
    sch.create_net_flag("SIG_A", p1.x - 5.08, p1.y)
    sch.create_wire([r_p1, (r_p1.x - 5.08, r_p1.y)], net_name="SIG_A")
    sch.create_net_flag("SIG_A", r_p1.x - 5.08, r_p1.y)
    sch.create_wire([p13, (p13.x + 5.08, p13.y)], net_name="SIG_B")
    sch.create_net_flag("SIG_B", p13.x + 5.08, p13.y)
    sch.create_wire([r_p2, (r_p2.x + 5.08, r_p2.y)], net_name="SIG_B")
    sch.create_net_flag("SIG_B", r_p2.x + 5.08, r_p2.y)

    netlist = SCH_Netlist().extract(sch, lib_registry=reg)
    board = PCB_Document(name="Board1")
    board.set_board_outline([(0, 0), (40, 0), (40, 40), (0, 40)], auto_close=True)
    board.import_netlist(netlist, reg, auto_place_missing=True)
    board.move_component("U1", 15.0, 20.0)
    board.move_component("R1", 28.0, 20.0)

    route_report = auto_route_board(
        board,
        AutoRouteConfig(grid_mm=0.10, trace_width_mm=0.15, clearance_mm=0.15, max_ripup_passes=5),
    )
    assert route_report.remaining_airwires == 0
    drc_report = PCB_DRC().check(board)
    assert drc_report.passed, f"DRC failed: {drc_report.violations}"
