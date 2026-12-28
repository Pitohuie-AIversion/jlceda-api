"""Tests for the self-contained interactive offline HTML5 2D schematic viewer."""

from __future__ import annotations

import html as html_lib
import json
import math
import os
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from jlceda import EdaAPI
from jlceda._project_io import load_project_bundle
from jlceda.core.errors import ConflictError, ExportError, NotFoundError, ValidationError
from jlceda.core.geometry import Point2D, rotate_point
from jlceda.lib.models import (
    LIB_Device,
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_Symbol,
    LIB_SymbolPin,
    PinElectricalType,
)
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.sch.document import SCH_Document
from jlceda.sch.netlist import SCH_Netlist
from jlceda.sch.viewer import (
    SchematicViewerOptions,
    SchematicViewerPageSummary,
    SchematicViewerSummary,
    build_schematic_viewer_data,
    export_schematic_viewer,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
LED_DEMO_EPRO2 = REPO_ROOT / "dist" / "v0.1.5" / "LED_Demo.epro2"
SAMPLE_DIR = Path(r"X:\Users\Administrator\Documents\LCEDA-Pro\example-projects")
QUICKSTART_EPRJ2 = SAMPLE_DIR / "示例工程_快速入门.eprj2"
XSS = "</script><img src=x onerror=alert(1)>"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _extract_embedded_json(html_text: str) -> dict[str, Any]:
    match = re.search(
        r'<script\b[^>]*\bid="jlceda-viewer-data"[^>]*>(.*?)</script>',
        html_text,
        re.IGNORECASE | re.DOTALL,
    )
    assert match is not None, "missing embedded jlceda-viewer-data block"
    return json.loads(match.group(1))


def _executable_scripts(html_text: str) -> list[str]:
    scripts: list[str] = []
    for match in re.finditer(r"<script\b([^>]*)>(.*?)</script>", html_text, re.IGNORECASE | re.DOTALL):
        if re.search(r'type\s*=\s*"application/json"', match.group(1), re.IGNORECASE):
            continue
        if match.group(2).strip():
            scripts.append(match.group(2))
    return scripts


def _assert_node_syntax(html_text: str, tmp_path: Path, stem: str = "viewer") -> None:
    node_exe = shutil.which("node")
    if node_exe is None:
        pytest.skip("Node.js runtime not installed on host")
    scripts = _executable_scripts(html_text)
    assert scripts, "expected at least one executable <script> block"
    for idx, body in enumerate(scripts):
        js_path = tmp_path / f"{stem}_{idx}.js"
        js_path.write_text(body, encoding="utf-8")
        proc = subprocess.run(
            [node_exe, "--check", str(js_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed for script #{idx}:\n{proc.stderr}"


def _assert_offline_invariants(html_text: str) -> None:
    assert html_text.lstrip().lower().startswith("<!doctype html>")
    assert re.search(r'<meta\b[^>]*charset\s*=\s*"?utf-8', html_text, re.IGNORECASE)
    assert re.search(r"<script\b[^>]*\bsrc\s*=", html_text, re.IGNORECASE) is None
    assert re.search(r"<link\b[^>]*\bhref\s*=", html_text, re.IGNORECASE) is None
    assert re.search(r"@import\b", html_text, re.IGNORECASE) is None
    stripped = re.sub(
        r'<script\b[^>]*\bid="jlceda-viewer-data"[^>]*>.*?</script>',
        "",
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert re.search(r"https?://", stripped, re.IGNORECASE) is None
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert forbidden not in html_text, f"unsafe DOM API {forbidden!r} present"


def _rich_symbol_and_device(
    reg: LIB_LibrariesList, text_rotation: float = 0.0
) -> tuple[LIB_Device, LIB_Symbol]:
    footprint = LIB_Footprint(
        name="TEST_FP3",
        pads=[
            LIB_FootprintPad(pad_number=str(n), x=float(n), y=0.0, width=1.0, height=1.0)
            for n in (1, 2, 3)
        ],
    )
    reg.register_footprint(footprint)
    symbol = LIB_Symbol(
        name="TEST_SYM",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(
                pin_number="1", pin_name="IN", electrical_type=PinElectricalType.INPUT,
                x=-7.62, y=2.54, rotation=0.0, length=2.54,
            ),
            LIB_SymbolPin(
                pin_number="2", pin_name="OUT", electrical_type=PinElectricalType.OUTPUT,
                x=7.62, y=2.54, rotation=180.0, length=2.54,
            ),
            LIB_SymbolPin(
                pin_number="3", pin_name="NC", electrical_type=PinElectricalType.NC,
                x=0.0, y=-7.62, rotation=90.0, length=2.54,
            ),
        ],
        graphics=[
            {"type": "rect", "x1": -5.08, "y1": -5.08, "x2": 5.08, "y2": 7.62},
            {"type": "line", "start": [-5.08, 0.0], "end": [5.08, 0.0]},
            {"type": "poly", "points": [[-2.0, -2.0], [0.0, -3.0], [2.0, -2.0]], "closed": False},
            {"type": "poly", "points": [[-1.0, 4.0], [1.0, 4.0], [0.0, 6.0]], "closed": True},
            {"type": "circle", "cx": 3.0, "cy": 3.0, "r": 1.0},
            {"type": "arc", "start": [-3.0, 3.0], "refer": [-2.0, 4.0], "end": [-1.0, 3.0]},
            {"type": "text", "x": 0.0, "y": 6.5, "text": "TXT", "rotation": text_rotation},
        ],
    )
    reg.register_symbol(symbol)
    device = LIB_Device(
        name="TEST_DEV",
        symbol_uuid=symbol.uuid,
        footprint_uuid=footprint.uuid,
        lcsc_part="C12345",
        mpn="MPN-XYZ",
        manufacturer="ACME",
        pin_map={"1": "1", "2": "2", "3": "3"},
    )
    reg.register_device(device)
    return device, symbol


def _two_resistor_docs(reg: LIB_LibrariesList) -> tuple[SCH_Document, SCH_Document]:
    r_dev = reg.standard_part_for_value("R_0603", "1k")
    r_sym = reg.get_symbol(r_dev.symbol_uuid)
    page1 = SCH_Document(name="Power", sheet_number=1)
    page2 = SCH_Document(name="Signal", sheet_number=2)
    page1.place_device(r_dev, r_sym, "R1", 0.0, 0.0, value="1k")
    page1.create_wire([(5.08, 0.0), (15.24, 0.0)])
    page1.create_net_port("SIG", 15.24, 0.0)
    page1.create_wire([(-5.08, 0.0), (-15.24, 0.0)], net_name="VIN")
    page1.create_net_flag("VIN", -15.24, 0.0, flag_type="POWER")
    page2.place_device(r_dev, r_sym, "R2", 0.0, 0.0, value="2k")
    page2.create_wire([(-5.08, 0.0), (-15.24, 0.0)])
    page2.create_net_port("SIG", -15.24, 0.0)
    page2.create_wire([(5.08, 0.0), (15.24, 0.0)], net_name="GND")
    page2.create_net_flag("GND", 15.24, 0.0, flag_type="GND")
    return page1, page2


def _build_led_project(workspace: Path) -> Path:
    api = EdaAPI(workspace_root=workspace)
    project = api.dmt_Project
    project.create_project("LED_Board")
    sch = project.create_schematic("Main")
    api.bind_schematic(sch.pages[0].uuid)
    lib = api.lib_LibrariesList
    doc = api.sch_Document
    resistor = lib.standard_part_for_value("R_0603", "1k")
    led = lib.get_device("LED_0603")
    r1 = doc.place_device(resistor, lib.get_symbol(resistor.symbol_uuid), "R1", x=0.0, y=0.0, value="1k")
    d1 = doc.place_device(led, lib.get_symbol(led.symbol_uuid), "D1", x=30.48, y=0.0)
    r1_p1 = r1.world_pin_position("1")
    d1_p2 = d1.world_pin_position("2")
    vcc = (round(r1_p1.x - 5.08, 4), r1_p1.y)
    gnd = (round(d1_p2.x + 5.08, 4), d1_p2.y)
    doc.create_wire([r1.world_pin_position("2"), d1.world_pin_position("1")], net_name="LED_DRIVE")
    doc.create_wire([r1_p1, vcc], net_name="VCC_3V3")
    doc.create_wire([d1_p2, gnd], net_name="GND")
    doc.create_net_flag("VCC_3V3", *vcc, flag_type="POWER")
    doc.create_net_flag("GND", *gnd, flag_type="GND")
    api.sync_active_to_project()
    return project.save_project("led_board.epro")


# ---------------------------------------------------------------------------
# 1. DTO validation
# ---------------------------------------------------------------------------


def test_options_and_summary_dto_validation() -> None:
    opts = SchematicViewerOptions()
    assert opts.title is None
    assert opts.include_erc is True
    assert opts.include_net_labels is True
    assert opts.include_pin_numbers is True
    assert opts.include_grid is True
    assert opts.page_uuid is None

    custom = SchematicViewerOptions(title="T", include_erc=False, page_uuid="abc")
    assert custom.title == "T" and custom.include_erc is False and custom.page_uuid == "abc"

    with pytest.raises(PydanticValidationError):
        SchematicViewerOptions(unknown=True)  # type: ignore[call-arg]
    for bad in (
        {"title": ""},
        {"title": "   "},
        {"page_uuid": ""},
        {"page_uuid": 5},
        {"include_erc": "yes"},
        {"include_grid": 1},
        {"include_pin_numbers": None},
        {"include_net_labels": "false"},
    ):
        with pytest.raises((ValidationError, PydanticValidationError)):
            SchematicViewerOptions(**bad)  # type: ignore[arg-type]
    with pytest.raises((ValidationError, PydanticValidationError)):
        opts.include_erc = "no"  # type: ignore[assignment]

    summary = SchematicViewerSummary(title="t", project_name="p", page_count=0)
    assert summary.pages == [] and summary.erc_passed is None
    assert summary.output_path is None and summary.html_bytes == 0
    with pytest.raises(PydanticValidationError):
        SchematicViewerSummary(title="t", project_name="p", page_count=0, bogus=1)  # type: ignore[call-arg]
    page = SchematicViewerPageSummary(index=0, uuid="u", name="n", sheet_number=1)
    assert page.component_count == 0


def test_build_rejects_invalid_inputs() -> None:
    with pytest.raises(ValidationError):
        build_schematic_viewer_data([])
    with pytest.raises(ValidationError):
        build_schematic_viewer_data({})
    with pytest.raises(ValidationError):
        build_schematic_viewer_data("not a doc")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        build_schematic_viewer_data([SCH_Document(), object()])  # type: ignore[list-item]
    with pytest.raises(ValidationError):
        build_schematic_viewer_data({"a": object()})  # type: ignore[dict-item]
    with pytest.raises(ValidationError):
        build_schematic_viewer_data({"": SCH_Document()})
    with pytest.raises(ValidationError):
        build_schematic_viewer_data(SCH_Document(), options={"title": "x"})  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        build_schematic_viewer_data(SCH_Document(), project_name="  ")
    with pytest.raises(NotFoundError):
        build_schematic_viewer_data(
            SCH_Document(), options=SchematicViewerOptions(page_uuid="nope")
        )


# ---------------------------------------------------------------------------
# 2. Single-page extraction + symbol graphics
# ---------------------------------------------------------------------------


def test_single_page_extraction_with_rich_symbol_graphics() -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    device, symbol = _rich_symbol_and_device(reg)
    doc = SCH_Document(name="Main")
    u1 = doc.place_device(device, symbol, "U1", 10.0, 20.0, value="CHIP")
    data = build_schematic_viewer_data(doc, lib_registry=reg, project_name="Proj")

    assert data["title"] == "Proj - Schematic Viewer"
    assert data["project_name"] == "Proj"
    assert data["grid_mm"] == pytest.approx(2.54)
    assert len(data["pages"]) == 1
    page = data["pages"][0]
    comp = page["components"][0]
    assert comp["designator"] == "U1" and comp["value"] == "CHIP"
    assert comp["lcsc_part"] == "C12345"
    assert comp["mpn"] == "MPN-XYZ"
    assert comp["manufacturer"] == "ACME"
    assert comp["footprint"] == "TEST_FP3"
    assert comp["symbol"] == "TEST_SYM"
    assert comp["name"] == "TEST_DEV"

    kinds = [g["type"] for g in comp["graphics"]]
    for expected in ("rect", "line", "polyline", "polygon", "circle", "arc", "text"):
        assert expected in kinds, f"missing resolved graphic {expected}: {kinds}"
    assert not any(g.get("synthetic") for g in comp["graphics"])
    rect = next(g for g in comp["graphics"] if g["type"] == "rect")
    assert rect["points"][0] == [pytest.approx(4.92), pytest.approx(14.92)]
    circle = next(g for g in comp["graphics"] if g["type"] == "circle")
    assert circle["points"] == [[pytest.approx(13.0), pytest.approx(23.0)]]
    assert circle["r"] == pytest.approx(1.0)
    arc = next(g for g in comp["graphics"] if g["type"] == "arc")
    assert len(arc["points"]) > 8
    assert arc["points"][0] == [pytest.approx(7.0), pytest.approx(23.0)]
    assert arc["points"][-1] == [pytest.approx(9.0), pytest.approx(23.0)]
    text = next(g for g in comp["graphics"] if g["type"] == "text")
    assert text["text"] == "TXT"

    pins = {p["number"]: p for p in comp["pins"]}
    assert set(pins) == {"1", "2", "3"}
    for number, pin in pins.items():
        world = u1.world_pin_position(number)
        assert pin["x"] == pytest.approx(world.x) and pin["y"] == pytest.approx(world.y)
    assert pins["1"]["name"] == "IN" and pins["1"]["type"] == "INPUT"
    assert pins["1"]["x2"] == pytest.approx(10.0 - 5.08) and pins["1"]["y2"] == pytest.approx(22.54)
    assert pins["3"]["nc"] is True
    assert len(page["no_connects"]) == 1
    assert page["no_connects"][0]["pin"] == "3"
    assert (page["no_connects"][0]["x"], page["no_connects"][0]["y"]) == (
        pytest.approx(10.0), pytest.approx(12.38)
    )

    x0, y0, x1, y1 = page["bbox"]
    assert x0 < comp["bbox"][0] and y0 < comp["bbox"][1]
    assert x1 > comp["bbox"][2] and y1 > comp["bbox"][3]
    json.dumps(data, allow_nan=False)


def test_synthetic_body_for_symbols_without_graphics() -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    dev = reg.standard_part_for_value("R_0603", "10k")
    doc = SCH_Document()
    doc.place_device(dev, reg.get_symbol(dev.symbol_uuid), "R1", 0.0, 0.0)
    for registry in (reg, None):
        data = build_schematic_viewer_data(doc, lib_registry=registry)
        comp = data["pages"][0]["components"][0]
        assert len(comp["graphics"]) == 1
        body = comp["graphics"][0]
        assert body["type"] == "rect" and body["synthetic"] is True
        xs = [p[0] for p in body["points"]]
        ys = [p[1] for p in body["points"]]
        assert (min(xs), max(xs)) == (pytest.approx(-2.54), pytest.approx(2.54))
        assert (min(ys), max(ys)) == (pytest.approx(-1.27), pytest.approx(1.27))
        assert [p["net"] for p in comp["pins"]] == ["NET_R1_1", "NET_R1_2"]


# ---------------------------------------------------------------------------
# 3. Rotated / mirrored symbols
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rotation", [0.0, 90.0, 180.0, 270.0, 45.0])
@pytest.mark.parametrize("mirrored", [False, True])
def test_rotated_and_mirrored_symbol_transform(rotation: float, mirrored: bool) -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    device, symbol = _rich_symbol_and_device(reg)
    doc = SCH_Document()
    comp_prim = doc.place_device(
        device, symbol, "U1", 10.0, 20.0, rotation=rotation, mirrored=mirrored
    )
    data = build_schematic_viewer_data(doc, lib_registry=reg, options=SchematicViewerOptions(include_erc=False))
    comp = data["pages"][0]["components"][0]
    assert comp["rotation"] == pytest.approx(rotation)
    assert comp["mirrored"] is mirrored

    for pin in comp["pins"]:
        world = comp_prim.world_pin_position(pin["number"])
        assert pin["x"] == pytest.approx(world.x, abs=1e-3)
        assert pin["y"] == pytest.approx(world.y, abs=1e-3)
        local = symbol.get_pin(pin["number"])
        theta = math.radians(local.rotation)
        inner_local = Point2D(
            x=local.x + local.length * math.cos(theta), y=local.y + local.length * math.sin(theta)
        )
        expected = rotate_point(inner_local, Point2D(x=0.0, y=0.0), rotation, mirrored=mirrored)
        assert pin["x2"] == pytest.approx(10.0 + expected.x, abs=1e-3)
        assert pin["y2"] == pytest.approx(20.0 + expected.y, abs=1e-3)

    rect = next(g for g in comp["graphics"] if g["type"] == "rect")
    corners = [(-5.08, -5.08), (5.08, -5.08), (5.08, 7.62), (-5.08, 7.62)]
    for got, (cx, cy) in zip(rect["points"], corners, strict=True):
        exp = rotate_point(Point2D(x=cx, y=cy), Point2D(x=0.0, y=0.0), rotation, mirrored=mirrored)
        assert got == [pytest.approx(10.0 + exp.x, abs=1e-3), pytest.approx(20.0 + exp.y, abs=1e-3)]
    for g in comp["graphics"]:
        for px, py in g["points"]:
            assert comp["bbox"][0] - 1e-3 <= px <= comp["bbox"][2] + 1e-3 or g["type"] == "circle"
            assert comp["bbox"][1] - 1e-3 <= py <= comp["bbox"][3] + 1e-3 or g["type"] == "circle"

    if rotation == 90.0 and not mirrored:
        assert comp["pins"][0]["angle"] == pytest.approx(90.0, abs=1e-3)
        assert rect["points"][0] == [pytest.approx(15.08), pytest.approx(14.92)]
    if rotation == 0.0 and mirrored:
        assert comp["pins"][0]["angle"] == pytest.approx(180.0, abs=1e-3)


# ---------------------------------------------------------------------------
# 4. Wires / buses / junctions / flags / no-connects / graphic primitives
# ---------------------------------------------------------------------------


def test_wires_buses_junctions_flags_texts_and_shapes() -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    dev = reg.standard_part_for_value("R_0603", "1k")
    sym = reg.get_symbol(dev.symbol_uuid)
    doc = SCH_Document(name="Everything")
    doc.place_device(dev, sym, "R1", 0.0, 0.0)
    wire = doc.create_wire([(5.08, 0.0), (10.16, 0.0), (10.16, -7.62)], net_name="SIG")
    doc.create_junction(10.16, 0.0)
    doc.create_net_flag("SIG", 10.16, -7.62, flag_type="NET_LABEL", rotation=90.0)
    doc.create_net_flag("VCC", -10.16, 0.0, flag_type="POWER")
    doc.create_net_flag("GND", -10.16, -10.16, flag_type="GND")
    doc.create_net_port("PORT_A", 20.0, 0.0, direction="OUTPUT", sheet_link="Other")
    doc.create_bus([(0.0, 20.0), (30.0, 20.0)], "D[0..1]", members=["D0", "D1"])
    doc.create_wire([(10.0, 10.0), (10.0, 20.0)], net_name="D0")
    doc.create_text("Hello", 1.0, 2.0, font_size=2.0, rotation=90.0)
    doc.create_line((0.0, 30.0), (10.0, 30.0))
    doc.create_rectangle(0.0, 32.0, 10.0, 5.0, filled=True)
    doc.create_circle((20.0, 35.0), 2.0)
    doc.create_arc((30.0, 35.0), 3.0, 0.0, 90.0)
    doc.create_polygon([(40.0, 30.0), (45.0, 30.0), (42.5, 36.0)])

    data = build_schematic_viewer_data(doc, lib_registry=reg)
    page = data["pages"][0]
    assert len(page["wires"]) == 2
    sig = next(w for w in page["wires"] if w["uuid"] == wire.uuid)
    assert sig["net"] == "SIG" and len(sig["points"]) == 3
    assert len(page["junctions"]) == 1
    assert (page["junctions"][0]["x"], page["junctions"][0]["y"]) == (10.16, 0.0)
    types = sorted(f["type"] for f in page["net_flags"])
    assert types == ["GND", "NET_LABEL", "NET_PORT", "POWER"]
    port = next(f for f in page["net_flags"] if f["type"] == "NET_PORT")
    assert port["direction"] == "OUTPUT" and port["sheet_link"] == "Other"
    label = next(f for f in page["net_flags"] if f["type"] == "NET_LABEL")
    assert label["rotation"] == 90.0
    assert len(page["buses"]) == 1
    assert page["buses"][0]["name"] == "D[0..1]" and page["buses"][0]["members"] == ["D0", "D1"]
    assert len(page["bus_entries"]) == 1
    assert page["bus_entries"][0]["bus"] == "D[0..1]" and page["bus_entries"][0]["net"] == "D0"
    assert page["texts"][0]["text"] == "Hello" and page["texts"][0]["rotation"] == 90.0
    assert sorted(s["type"] for s in page["shapes"]) == ["arc", "circle", "line", "polygon", "rect"]
    rect_shape = next(s for s in page["shapes"] if s["type"] == "rect")
    assert rect_shape["filled"] is True
    assert rect_shape["points"][2] == [10.0, 37.0]

    s = data["summary"]
    assert s["wire_count"] == 2 and s["bus_count"] == 1 and s["junction_count"] == 1
    assert s["net_flag_count"] == 4 and s["component_count"] == 1 and s["pin_count"] == 2
    assert s["page_count"] == 1 and len(s["pages"]) == 1
    assert s["pages"][0]["name"] == "Everything"
    names = {n["name"] for n in data["nets"]}
    assert {"SIG", "VCC", "GND", "PORT_A"} <= names
    assert next(n for n in data["nets"] if n["name"] in ("VCC",))["is_power"] is True


# ---------------------------------------------------------------------------
# 5. Multi-page + cross-page net index
# ---------------------------------------------------------------------------


def test_multi_page_cross_page_net_directory_and_input_shapes() -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    page1, page2 = _two_resistor_docs(reg)
    seq = build_schematic_viewer_data([page1, page2], lib_registry=reg)
    mapping = build_schematic_viewer_data({"first": page1, "second": page2}, lib_registry=reg)
    assert [p["name"] for p in seq["pages"]] == ["Power", "Signal"]
    assert [p["key"] for p in mapping["pages"]] == ["first", "second"]
    assert seq["nets"] == mapping["nets"]
    assert seq["summary"]["page_count"] == 2

    sig = next(n for n in seq["nets"] if n["name"] == "SIG")
    assert sig["cross_page"] is True
    assert sig["pages"] == [0, 1] and sig["page_names"] == ["Power", "Signal"]
    assert [(p["designator"], p["pin"], p["page_name"]) for p in sig["pins"]] == [
        ("R1", "2", "Power"),
        ("R2", "1", "Signal"),
    ]
    vin = next(n for n in seq["nets"] if n["name"] == "VIN")
    assert vin["cross_page"] is False and vin["is_power"] is True
    assert [p["designator"] for p in vin["pins"]] == ["R1"]

    r1 = seq["pages"][0]["components"][0]
    assert {p["number"]: p["net"] for p in r1["pins"]} == {"1": "VIN", "2": "SIG"}
    assert seq["pages"][0]["wires"][0]["net"] == "SIG"
    assert seq["summary"]["component_count"] == 2
    assert [p["component_count"] for p in seq["summary"]["pages"]] == [1, 1]

    # Netlist consistency: every physical net from SCH_Netlist is in the directory.
    netlist = SCH_Netlist().extract([page1, page2], lib_registry=reg)
    mine = {
        (n["name"], tuple(sorted((p["designator"], p["pin"]) for p in n["pins"])))
        for n in seq["nets"]
    }
    for net in netlist.nets:
        key = (net.net_name, tuple(sorted((n.designator, n.pin_number) for n in net.nodes)))
        assert key in mine

    # Initial page selection by uuid or mapping key.
    opts = SchematicViewerOptions(page_uuid=page2.doc_uuid)
    assert build_schematic_viewer_data([page1, page2], options=opts)["initial_page"] == 1
    opts_key = SchematicViewerOptions(page_uuid="second")
    assert build_schematic_viewer_data({"first": page1, "second": page2}, options=opts_key)["initial_page"] == 1

    html_text, summary = export_schematic_viewer([page1, page2], lib_registry=reg)
    assert summary.page_count == 2 and summary.net_count == len(seq["nets"])
    assert [p.name for p in summary.pages] == ["Power", "Signal"]
    embedded = _extract_embedded_json(html_text)
    assert embedded["nets"] == seq["nets"]

    # net_id links wires / pins / flags to the directory entry (id == list index).
    assert [n["id"] for n in seq["nets"]] == list(range(len(seq["nets"])))
    for page in seq["pages"]:
        records = list(page["wires"]) + list(page["net_flags"])
        for comp in page["components"]:
            records.extend(comp["pins"])
        for rec in records:
            assert rec["net_id"] >= 0
            assert seq["nets"][rec["net_id"]]["name"] == rec["net"]
    ports = [f for p in seq["pages"] for f in p["net_flags"] if f["type"] == "NET_PORT"]
    assert len(ports) == 2 and ports[0]["net_id"] == ports[1]["net_id"] == sig["id"]


@pytest.mark.parametrize("variant", ["wire_label", "net_label_flag"])
def test_same_named_page_local_nets_stay_distinct(variant: str) -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    dev = reg.standard_part_for_value("R_0603", "1k")
    sym = reg.get_symbol(dev.symbol_uuid)
    pages: list[SCH_Document] = []
    for name, designator in (("A", "R1"), ("B", "R2")):
        doc = SCH_Document(name=name, sheet_number=len(pages) + 1)
        doc.place_device(dev, sym, designator, 0.0, 0.0)
        if variant == "wire_label":
            doc.create_wire([(5.08, 0.0), (15.24, 0.0)], net_name="LOCAL")
        else:
            doc.create_wire([(5.08, 0.0), (15.24, 0.0)])
            doc.create_net_flag("LOCAL", 15.24, 0.0, flag_type="NET_LABEL")
        pages.append(doc)

    data = build_schematic_viewer_data(pages, lib_registry=reg)
    local = [n for n in data["nets"] if n["name"] == "LOCAL"]
    assert len(local) == 2
    assert all(n["cross_page"] is False for n in local)
    assert sorted((n["pages"], [(p["designator"], p["pin"]) for p in n["pins"]]) for n in local) == [
        ([0], [("R1", "2")]),
        ([1], [("R2", "2")]),
    ]
    assert local[0]["id"] != local[1]["id"]
    ids_a = {w["net_id"] for w in data["pages"][0]["wires"]}
    ids_b = {w["net_id"] for w in data["pages"][1]["wires"]}
    assert len(ids_a) == len(ids_b) == 1 and ids_a != ids_b
    for page_idx, designator in ((0, "R1"), (1, "R2")):
        comp = data["pages"][page_idx]["components"][0]
        pin2 = next(p for p in comp["pins"] if p["number"] == "2")
        assert pin2["net"] == "LOCAL"
        assert data["nets"][pin2["net_id"]]["pins"][0]["designator"] == designator

    # The directory is exactly the SCH_Netlist net multiset (name + pin set).
    netlist = SCH_Netlist().extract(pages, lib_registry=reg)
    expected = Counter(
        (n.net_name, tuple(sorted((x.designator, x.pin_number) for x in n.nodes)))
        for n in netlist.nets
    )
    mine = Counter(
        (n["name"], tuple(sorted((p["designator"], p["pin"]) for p in n["pins"])))
        for n in data["nets"]
        if n["pin_count"] > 0
    )
    assert mine == expected


def test_mirrored_symbol_text_rotation_follows_transform() -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    device, symbol = _rich_symbol_and_device(reg, text_rotation=30.0)
    doc = SCH_Document()
    doc.place_device(device, symbol, "U1", 0.0, 0.0, rotation=90.0, mirrored=True)
    doc.place_device(device, symbol, "U2", 50.0, 0.0, rotation=90.0, mirrored=False)
    data = build_schematic_viewer_data(doc, lib_registry=reg)
    texts = {
        c["designator"]: next(g for g in c["graphics"] if g["type"] == "text")
        for c in data["pages"][0]["components"]
    }
    assert texts["U2"]["rotation"] == pytest.approx(120.0)  # 30 + 90
    assert texts["U1"]["rotation"] == pytest.approx((180.0 - 30.0 + 90.0) % 360.0)


# ---------------------------------------------------------------------------
# 6. ERC overlay
# ---------------------------------------------------------------------------


def test_erc_overlay_issues_have_world_coordinates_and_pages() -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    device, symbol = _rich_symbol_and_device(reg)
    r_dev = reg.standard_part_for_value("R_0603", "1k")
    r_sym = reg.get_symbol(r_dev.symbol_uuid)
    page1 = SCH_Document(name="A")
    page2 = SCH_Document(name="B")
    page1.place_device(r_dev, r_sym, "R1", 0.0, 0.0)
    page2.place_device(r_dev, r_sym, "R1", 50.0, 0.0)  # duplicate designator across pages
    page1.place_device(r_dev, r_sym, "R?", 0.0, 30.0)  # unannotated
    u1 = page1.place_device(device, symbol, "U1", 100.0, 100.0)  # unconnected INPUT pin
    page1.create_wire([(200.0, 200.0), (210.0, 200.0)])  # dangling wire

    data = build_schematic_viewer_data([page1, page2], lib_registry=reg)
    erc = data["erc"]
    assert erc["enabled"] is True and erc["passed"] is False
    rules = {i["rule_id"] for i in erc["issues"]}
    assert {"ERC001", "ERC002", "ERC005", "ERC008"} <= rules
    assert data["summary"]["erc_errors"] == erc["errors"] > 0
    assert data["summary"]["erc_warnings"] == erc["warnings"] > 0
    assert data["summary"]["erc_passed"] is False

    for issue in erc["issues"]:
        assert 0 <= issue["page"] < 2
        assert math.isfinite(issue["x"]) and math.isfinite(issue["y"])
        assert issue["locations"] and issue["severity"] in ("ERROR", "WARNING", "INFO")

    dup = next(i for i in erc["issues"] if i["rule_id"] == "ERC001")
    assert sorted(loc["page"] for loc in dup["locations"]) == [0, 1]
    pin_issue = next(i for i in erc["issues"] if i["rule_id"] == "ERC005")
    world = u1.world_pin_position("1")
    assert (pin_issue["page"], pin_issue["x"], pin_issue["y"]) == (
        0, pytest.approx(world.x), pytest.approx(world.y)
    )
    dangling = [i for i in erc["issues"] if i["rule_id"] == "ERC008"]
    assert len(dangling) == 1
    assert {(loc["x"], loc["y"]) for loc in dangling[0]["locations"]} == {
        (200.0, 200.0),
        (210.0, 200.0),
    }
    assert all(loc["page"] == 0 for loc in dangling[0]["locations"])
    # Per-page overlay markers carry the owning issue id.
    for page_idx, page in enumerate(data["pages"]):
        for marker in page["erc"]:
            issue = erc["issues"][marker["issue"]]
            assert any(loc["page"] == page_idx for loc in issue["locations"])
    assert len(data["pages"][1]["erc"]) >= 1  # duplicate designator marker on page B
    assert sum(p["erc_errors"] for p in data["summary"]["pages"]) == erc["errors"]

    off = build_schematic_viewer_data(
        [page1, page2], lib_registry=reg, options=SchematicViewerOptions(include_erc=False)
    )
    assert off["erc"]["enabled"] is False and off["erc"]["issues"] == []
    assert all(p["erc"] == [] for p in off["pages"])
    assert off["summary"]["erc_passed"] is None and off["summary"]["erc_errors"] == 0


# ---------------------------------------------------------------------------
# 7. Empty schematic
# ---------------------------------------------------------------------------


def test_empty_schematic_has_valid_fallback_bbox(tmp_path: Path) -> None:
    data = build_schematic_viewer_data(SCH_Document(name="Blank"))
    page = data["pages"][0]
    assert page["bbox"] == [0.0, 0.0, 297.0, 210.0]
    assert page["has_content"] is False
    assert page["components"] == [] and page["wires"] == []
    assert data["nets"] == []
    assert data["summary"]["erc_passed"] is True
    html_text, summary = export_schematic_viewer(SCH_Document(name="Blank"))
    assert summary.component_count == 0 and summary.net_count == 0
    _assert_offline_invariants(html_text)
    _assert_node_syntax(html_text, tmp_path, "empty")

    # Single point content still produces a non-degenerate bbox.
    doc = SCH_Document()
    doc.create_junction(5.0, 5.0)
    bb = build_schematic_viewer_data(doc)["pages"][0]["bbox"]
    assert bb[2] - bb[0] >= 20.0 and bb[3] - bb[1] >= 20.0


# ---------------------------------------------------------------------------
# 8. XSS safety + offline invariants + node --check
# ---------------------------------------------------------------------------


def test_xss_payloads_are_escaped_and_script_is_valid_js(tmp_path: Path) -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    dev = reg.standard_part_for_value("R_0603", "1k")
    sym = reg.get_symbol(dev.symbol_uuid)
    line_sep = "\u2028\u2029"
    doc = SCH_Document(name=f"Page {XSS}")
    doc.place_device(
        dev, sym, f"R1{XSS}", 0.0, 0.0, value=f"{XSS}{line_sep}&amp;",
        attributes={"lcsc_part": f"C1{XSS}", f"k{XSS}": f"v{XSS}"},
    )
    doc.create_wire([(5.08, 0.0), (15.0, 0.0)], net_name=f"N{XSS}")
    doc.create_net_flag(f"F{XSS}", 15.0, 0.0, flag_type="NET_LABEL")
    doc.create_text(f"T{XSS}{line_sep}", 0.0, 10.0)
    title = f'"><script>alert(1)</script>{XSS}'
    html_text, _ = export_schematic_viewer(
        doc,
        lib_registry=reg,
        project_name=f"P{XSS}",
        options=SchematicViewerOptions(title=title),
    )

    assert "<img src=x" not in html_text
    assert "onerror=alert(1)>" not in html_text.replace("\\u003e", "")
    assert "\u2028" not in html_text and "\u2029" not in html_text
    assert "\\u2028" in html_text and "\\u2029" in html_text
    assert html_text.count("</script>") == 2  # only the data block and the viewer script
    assert html_text.lower().count("<script") == 2
    title_match = re.search(r"<title>(.*?)</title>", html_text, re.DOTALL)
    assert title_match is not None and "<" not in title_match.group(1)
    assert html_lib.unescape(title_match.group(1)) == title
    # A user title that equals a template placeholder must not be re-substituted.
    tricky, _ = export_schematic_viewer(
        SCH_Document(), options=SchematicViewerOptions(title="__VIEWER_DATA_JSON__")
    )
    assert tricky.count("</script>") == 2
    assert "<title>__VIEWER_DATA_JSON__</title>" in tricky

    embedded = _extract_embedded_json(html_text)
    comp = embedded["pages"][0]["components"][0]
    assert comp["designator"] == f"R1{XSS}"
    assert comp["value"] == f"{XSS}{line_sep}&amp;"
    assert comp["lcsc_part"] == f"C1{XSS}"
    assert embedded["pages"][0]["name"] == f"Page {XSS}"
    assert embedded["pages"][0]["texts"][0]["text"] == f"T{XSS}{line_sep}"
    assert embedded["title"] == title
    assert embedded["project_name"] == f"P{XSS}"
    assert any(n["name"] == f"F{XSS}" or n["name"] == f"N{XSS}" for n in embedded["nets"])

    _assert_offline_invariants(html_text)
    _assert_node_syntax(html_text, tmp_path, "xss")


def test_html_structure_features_present() -> None:
    html_text, _ = export_schematic_viewer(SCH_Document())
    for marker in (
        'id="pagebar"', 'id="btn-fit"', 'id="btn-grid"', 'id="search"', 'id="overlays"',
        'id="right-body"', "pinNums", "pinNames", "labels", "erc: ", "textContent",
        "jumpToNet", "selectIssue", "grid_mm",
    ):
        assert marker in html_text, marker
    data = _extract_embedded_json(html_text)
    assert data["options"] == {
        "include_erc": True, "include_net_labels": True,
        "include_pin_numbers": True, "include_grid": True,
    }
    off, _ = export_schematic_viewer(
        SCH_Document(),
        options=SchematicViewerOptions(include_grid=False, include_pin_numbers=False, include_net_labels=False),
    )
    assert _extract_embedded_json(off)["options"]["include_grid"] is False


# ---------------------------------------------------------------------------
# 9. Export path handling
# ---------------------------------------------------------------------------


def test_export_output_path_guards_and_atomic_write(tmp_path: Path) -> None:
    doc = SCH_Document(name="W")
    out = tmp_path / "deep" / "nested" / "view.html"
    html_text, summary = export_schematic_viewer(doc, out)
    assert out.read_text(encoding="utf-8") == html_text
    assert summary.output_path == str(out.resolve())
    assert summary.html_bytes == len(html_text.encode("utf-8"))
    assert [p.name for p in out.parent.iterdir()] == ["view.html"]  # no temp leftovers

    htm = tmp_path / "second.HTM"
    export_schematic_viewer(doc, str(htm))
    assert htm.is_file()

    # Overwrite replaces atomically.
    out.write_text("stale", encoding="utf-8")
    export_schematic_viewer(doc, out)
    assert out.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")

    for bad in ("view.txt", "view", "view.html.bak"):
        with pytest.raises(ValidationError):
            export_schematic_viewer(doc, tmp_path / bad)
    assert not (tmp_path / "view.txt").exists()
    for bad_path in ("", "   ", "a\x00b.html", 123, True):
        with pytest.raises(ValidationError):
            export_schematic_viewer(doc, bad_path)  # type: ignore[arg-type]
    dir_target = tmp_path / "folder.html"
    dir_target.mkdir()
    with pytest.raises(ValidationError):
        export_schematic_viewer(doc, dir_target)

    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    with pytest.raises(ExportError):
        export_schematic_viewer(doc, blocker / "sub" / "view.html")


def test_export_rejects_symlink_output_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = SCH_Document(name="W")
    target = tmp_path / "real.html"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "link.html"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        # Symlink creation needs privileges on Windows: emulate the symlink check instead.
        link = tmp_path / "emulated_link.html"
        link.write_text("keep", encoding="utf-8")
        original = Path.is_symlink
        monkeypatch.setattr(
            Path, "is_symlink", lambda self: self == link or original(self)
        )
    with pytest.raises(ConflictError):
        export_schematic_viewer(doc, link)
    assert link.read_text(encoding="utf-8") == "keep"
    assert target.read_text(encoding="utf-8") == "keep"


# ---------------------------------------------------------------------------
# 10. Real projects
# ---------------------------------------------------------------------------


def test_generated_led_project_renders(tmp_path: Path) -> None:
    epro = _build_led_project(tmp_path)
    project, info, lib, sch_docs, _ = load_project_bundle(epro)
    project.close_project()
    out = tmp_path / "led.html"
    html_text, summary = export_schematic_viewer(
        sch_docs, out, lib_registry=lib, project_name=info.name
    )
    assert out.is_file()
    assert summary.project_name == "LED_Board"
    assert summary.component_count == 2 and summary.pin_count == 4
    assert summary.wire_count == 3 and summary.net_flag_count == 2
    assert summary.erc_passed is True and summary.erc_errors == 0
    data = _extract_embedded_json(html_text)
    assert {n["name"] for n in data["nets"]} == {"VCC_3V3", "LED_DRIVE", "GND"}
    assert {c["designator"] for c in data["pages"][0]["components"]} == {"R1", "D1"}
    _assert_offline_invariants(html_text)
    _assert_node_syntax(html_text, tmp_path, "led")


@pytest.mark.skipif(not LED_DEMO_EPRO2.is_file(), reason="dist/v0.1.5/LED_Demo.epro2 not present")
def test_dist_led_demo_epro2_renders(tmp_path: Path) -> None:
    local = tmp_path / "LED_Demo.epro2"
    shutil.copy2(LED_DEMO_EPRO2, local)
    project, info, lib, sch_docs, _ = load_project_bundle(local)
    project.close_project()
    html_text, summary = export_schematic_viewer(
        sch_docs, tmp_path / "demo.html", lib_registry=lib, project_name=info.name
    )
    assert summary.page_count == 1
    assert summary.component_count == 2 and summary.wire_count == 3
    assert summary.net_count == 3 and summary.erc_passed is True
    data = _extract_embedded_json(html_text)
    assert {c["designator"] for c in data["pages"][0]["components"]} == {"R1", "D1"}
    for comp in data["pages"][0]["components"]:
        assert all(p["net"] for p in comp["pins"])
    _assert_offline_invariants(html_text)
    _assert_node_syntax(html_text, tmp_path, "demo")


@pytest.mark.skipif(
    not QUICKSTART_EPRJ2.is_file(),
    reason="Real EasyEDA Pro sample example-projects quick start not present on host",
)
def test_real_quickstart_sample_read_only_copy_without_sidecars(tmp_path: Path) -> None:
    before = sorted(p.name for p in SAMPLE_DIR.iterdir())
    before_stat = QUICKSTART_EPRJ2.stat()
    local = tmp_path / QUICKSTART_EPRJ2.name
    shutil.copy2(QUICKSTART_EPRJ2, local)

    project, info, lib, sch_docs, _ = load_project_bundle(local)
    project.close_project()
    out = tmp_path / "quickstart_sch.html"
    html_text, summary = export_schematic_viewer(
        sch_docs, out, lib_registry=lib, project_name=info.name
    )
    assert out.is_file()
    assert summary.page_count >= 1
    assert summary.component_count >= 30
    assert summary.wire_count >= 30
    assert summary.net_flag_count >= 10
    assert summary.net_count >= 10
    assert summary.erc_passed is not None
    data = _extract_embedded_json(html_text)
    for issue in data["erc"]["issues"]:
        assert math.isfinite(issue["x"]) and math.isfinite(issue["y"])
    assert any(len(c["graphics"]) > 0 for c in data["pages"][0]["components"])
    _assert_offline_invariants(html_text)
    _assert_node_syntax(html_text, tmp_path, "quickstart")

    # Original sample untouched and no SQLite sidecars left behind.
    after_stat = QUICKSTART_EPRJ2.stat()
    assert (after_stat.st_size, after_stat.st_mtime_ns) == (before_stat.st_size, before_stat.st_mtime_ns)
    assert sorted(p.name for p in SAMPLE_DIR.iterdir()) == before
    assert not any(p.name.endswith(("-shm", "-wal")) for p in SAMPLE_DIR.iterdir())
    assert not any(p.name.endswith(("-shm", "-wal")) for p in tmp_path.iterdir())
