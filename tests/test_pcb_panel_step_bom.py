"""Tests for PCB panelization, STEP AP214 3D export, LCSC BOM pricing, and Direction 5 CLI."""

from __future__ import annotations

import csv
import io
import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jlceda import EdaAPI
from jlceda.cli import app
from jlceda.core.errors import ExportError, ValidationError
from jlceda.core.geometry import Point2D
from jlceda.dmt import DMT_Project
from jlceda.lib import (
    BomQuoteLine,
    BomQuoteReport,
    LIB_LibrariesList,
    LcscPartQuote,
    LcscPriceTier,
    LcscPricingClient,
    PadShape,
    PadType,
)
from jlceda.pcb.dfm_verify import verify_manufacturing_dir
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.pcb.panelize import (
    PanelConfig,
    PanelReport,
    PanelSeparationMode,
    panelize_board,
)
from jlceda.pcb.primitives import (
    PCB_PrimitiveComponent,
    PCB_PrimitiveHole,
    PCB_PrimitiveLine,
    PCB_PrimitivePad,
    PCB_PrimitiveRegion,
    PCB_PrimitiveText,
)
from jlceda.pcb.step_export import (
    StepExportOptions,
    StepExportReport,
    StepValidationReport,
    export_board_step,
    validate_step_text,
)
from jlceda.sch.manufacture import SCH_ManufactureData

runner = CliRunner()

SAMPLE_DIR = Path(r"X:\Users\Administrator\Documents\LCEDA-Pro\example-projects")
QUICKSTART_EPRJ2 = SAMPLE_DIR / "示例工程_快速入门.eprj2"


def _build_routed_sample_board() -> PCB_Document:
    """Create a clean 2-layer routed PCB with components, tracks, arc, via, pour, hole, text."""
    reg = LIB_LibrariesList(include_standard_parts=True)
    fp_0603 = reg.get_footprint("0603_SMD")
    fp_hdr = reg.get_footprint("HDR_1x4_2.54MM")
    fp_sot23 = reg.get_footprint("SOT-23")

    board = PCB_Document(name="SensorNode", copper_layers=2)
    board.set_board_outline([(0, 0), (30, 0), (30, 20), (0, 20)], auto_close=True)

    r1 = board.place_component(
        "R1", fp_0603, x=8.0, y=10.0, rotation=0.0, value="10k", lcsc_part="C25804"
    )
    c1 = board.place_component(
        "C1", fp_0603, x=8.0, y=15.0, rotation=90.0, value="100nF", lcsc_part="C15849"
    )
    q1 = board.place_component(
        "Q1",
        fp_sot23,
        x=18.0,
        y=6.0,
        rotation=180.0,
        layer=int(PCB_LayerId.BOTTOM_LAYER),
        value="2N7002",
        lcsc_part="C8545",
    )
    j1 = board.place_component(
        "J1", fp_hdr, x=15.0, y=14.0, rotation=0.0, value="HDR_1x4", lcsc_part="C492401"
    )

    r1.get_pad("1").net_name = "VCC"
    r1.get_pad("2").net_name = "SIG"
    c1.get_pad("1").net_name = "VCC"
    c1.get_pad("2").net_name = "GND"
    q1.get_pad("1").net_name = "SIG"
    q1.get_pad("2").net_name = "GND"
    j1.get_pad("1").net_name = "VCC"
    j1.get_pad("2").net_name = "SIG"
    j1.get_pad("3").net_name = "GND"

    p_r1_1 = r1.world_pad_position("1")
    p_c1_1 = c1.world_pad_position("1")
    p_j1_1 = j1.world_pad_position("1")
    board.create_track(p_r1_1, p_c1_1, width=0.25, layer=int(PCB_LayerId.TOP_LAYER), net_name="VCC")
    board.create_track(p_c1_1, p_j1_1, width=0.25, layer=int(PCB_LayerId.TOP_LAYER), net_name="VCC")

    p_r1_2 = r1.world_pad_position("2")
    p_j1_2 = j1.world_pad_position("2")
    board.create_track(p_r1_2, (12.0, 10.0), width=0.25, layer=int(PCB_LayerId.TOP_LAYER), net_name="SIG")
    board.create_via(12.0, 10.0, diameter=0.50, drill_diameter=0.25, net_name="SIG")
    board.create_track((12.0, 10.0), (p_j1_2.x, 10.0), width=0.25, layer=int(PCB_LayerId.BOTTOM_LAYER), net_name="SIG")
    board.create_track((p_j1_2.x, 10.0), p_j1_2, width=0.25, layer=int(PCB_LayerId.BOTTOM_LAYER), net_name="SIG")

    board.create_arc(
        center=(25.0, 5.0),
        radius=1.5,
        start_angle=0.0,
        end_angle=90.0,
        width=0.20,
        layer=int(PCB_LayerId.TOP_SILK),
    )
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="TP1",
            shape=PadShape.ROUND,
            pad_type=PadType.SMD,
            layer=int(PCB_LayerId.TOP_LAYER),
            x=26.0,
            y=10.0,
            width=1.2,
            height=1.2,
            net_name="GND",
        )
    )
    board.create_pour(
        [(2.0, 2.0), (28.0, 2.0), (28.0, 18.0), (2.0, 18.0)],
        net_name="GND",
        layer=int(PCB_LayerId.BOTTOM_LAYER),
        clearance_mm=0.25,
    )
    board.create_region(
        [(23.0, 15.0), (26.0, 15.0), (26.0, 17.0), (23.0, 17.0)],
        region_type="KEEPOUT",
        layer=int(PCB_LayerId.KEEPOUT),
    )
    board.create_text("REV1", x=4.0, y=3.0, layer=int(PCB_LayerId.TOP_SILK), height=1.0, stroke_width=0.15)
    board.create_hole(x=27.0, y=3.0, diameter=2.0, plated=False)
    return board


def _create_project_archive(workspace: Path, filename: str = "panel_step_bom.epro") -> Path:
    api = EdaAPI(workspace_root=workspace)
    api.dmt_Project.create_project("Dir5CliProj")
    sch = api.dmt_Project.create_schematic("MainSch")
    brd = api.dmt_Project.create_board("MainBoard", schematic_uuid=sch.uuid)

    api.bind_schematic(sch.pages[0].uuid)
    dev_r = api.lib_LibrariesList.get_device("R_0603")
    sym_r = api.lib_LibrariesList.get_symbol(dev_r.symbol_uuid)
    dev_c = api.lib_LibrariesList.get_device("C_0603")
    sym_c = api.lib_LibrariesList.get_symbol(dev_c.symbol_uuid)
    dev_ldo = api.lib_LibrariesList.get_device("AMS1117-3.3")
    sym_ldo = api.lib_LibrariesList.get_symbol(dev_ldo.symbol_uuid)

    r1 = api.sch_Document.place_device(dev_r, sym_r, "R1", x=0.0, y=10.0, value="10k")
    r2 = api.sch_Document.place_device(dev_r, sym_r, "R2", x=0.0, y=20.0, value="10k")
    c1 = api.sch_Document.place_device(dev_c, sym_c, "C1", x=20.0, y=10.0, value="100nF")
    u1 = api.sch_Document.place_device(dev_ldo, sym_ldo, "U1", x=40.0, y=10.0, value="AMS1117-3.3")

    for comp, pin_num, net in [
        (r1, "1", "VIN"),
        (r1, "2", "SIG"),
        (r2, "1", "V3V3"),
        (r2, "2", "SIG"),
        (c1, "1", "V3V3"),
        (c1, "2", "GND"),
        (u1, "3", "VIN"),
        (u1, "2", "V3V3"),
        (u1, "1", "GND"),
    ]:
        api.sch_Document.create_net_flag(
            net, *comp.world_pin_position(pin_num).to_tuple(), flag_type="NET_LABEL"
        )

    api.bind_board(brd.uuid)
    api.pcb_Document.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    fp_0603 = api.lib_LibrariesList.get_footprint("0603_SMD")
    fp_sot223 = api.lib_LibrariesList.get_footprint("SOT-223")
    api.pcb_Document.place_component("R1", fp_0603, x=8.0, y=8.0, value="10k", lcsc_part="C25804")
    api.pcb_Document.place_component("R2", fp_0603, x=8.0, y=16.0, value="10k", lcsc_part="C25804")
    api.pcb_Document.place_component("C1", fp_0603, x=20.0, y=16.0, value="100nF", lcsc_part="C15849")
    api.pcb_Document.place_component("U1", fp_sot223, x=28.0, y=10.0, value="AMS1117-3.3", lcsc_part="C6186")
    api.sync_schematic_to_pcb(auto_place_missing=False)
    api.sync_active_to_project()
    return api.dmt_Project.save_project(filename)


# ---------------------------------------------------------------------------
# 1. PCB Panelization (V-Cut & Mousebites + DFM Verification)
# ---------------------------------------------------------------------------


def test_panelize_vcut_tiling_isolation_and_dfm(tmp_path: Path) -> None:
    board = _build_routed_sample_board()
    cfg = PanelConfig(rows=2, cols=3, rail_width_mm=5.0, separation_mode=PanelSeparationMode.VCUT)
    panel, report = panelize_board(board, cfg)

    assert isinstance(report, PanelReport)
    assert report.rows == 2
    assert report.cols == 3
    assert report.board_count == 6
    assert report.separation_mode == PanelSeparationMode.VCUT
    assert report.panel_width_mm == pytest.approx(90.0)
    assert report.panel_height_mm == pytest.approx(50.0)
    assert report.tooling_holes == 4
    assert report.fiducials == 3
    # 2 rail horizontal V-cuts + 1 inter-row V-cut + 2 inter-col V-cuts = 5
    assert report.vcut_lines == 5
    assert report.mousebite_holes == 0

    comps = [p for p in panel.list_primitives("component") if isinstance(p, PCB_PrimitiveComponent)]
    designators = {c.designator for c in comps}
    assert len(comps) == 24
    assert "R1_R1C1" in designators
    assert "R1_R2C3" in designators
    assert "Q1_R2C2" in designators

    # Electrical isolation: per-copy scoped net names, zero cross-board net sharing
    net_names = {n.name for n in panel.list_nets()}
    assert "VCC_R1C1" in net_names
    assert "VCC_R2C3" in net_names
    assert "VCC" not in net_names

    # Verify V-Cut score lines and VCUT annotations exist on DOCUMENT layer
    doc_lines = panel.list_primitives(kind="line", layer=int(PCB_LayerId.DOCUMENT))
    doc_texts = panel.list_primitives(kind="text", layer=int(PCB_LayerId.DOCUMENT))
    assert len(doc_lines) == 5
    assert any(isinstance(t, PCB_PrimitiveText) and t.text == "VCUT" for t in doc_texts)

    # Verify 3 asymmetric top SMD round fiducials exist as standalone pads
    standalone_pads = [
        p
        for p in panel.list_primitives()
        if isinstance(p, PCB_PrimitivePad) and p.pad_number.startswith("FID")
    ]
    assert len(standalone_pads) == 3
    assert len({round(p.x, 3) for p in standalone_pads}) == 3  # asymmetric X coordinates

    # Manufacturing export + full DFM verification must PASS
    mfg_dir = tmp_path / "vcut_mfg"
    exported = PCB_ManufactureData().export_all(panel, mfg_dir)
    assert "Gerber_BoardOutlineLayer.GKO" in exported
    dfm = verify_manufacturing_dir(mfg_dir)
    assert dfm.passed is True, f"DFM issues: {dfm.issues}"
    assert dfm.cpl_rows == 24


def test_panelize_mousebites_slots_holes_and_dfm(tmp_path: Path) -> None:
    board = _build_routed_sample_board()
    # Default spacing=0.0 auto-promotes to 2.0 mm for MOUSEBITES
    cfg = PanelConfig(rows=2, cols=2, rail_width_mm=5.0, separation_mode=PanelSeparationMode.MOUSEBITES)
    assert cfg.spacing_x_mm == pytest.approx(2.0)
    assert cfg.spacing_y_mm == pytest.approx(2.0)

    panel, report = panelize_board(board, cfg)
    assert report.board_count == 4
    assert report.separation_mode == PanelSeparationMode.MOUSEBITES
    # Width = 2*30 + 2 = 62; Height = 2*20 + 2 (inter-row) + 2*5 (rails) + 2*2 (rail gaps) = 56
    assert report.panel_width_mm == pytest.approx(62.0)
    assert report.panel_height_mm == pytest.approx(56.0)
    assert report.vcut_lines == 0
    assert report.mousebite_holes > 0
    assert report.tooling_holes == 4
    assert report.fiducials == 3

    cutouts = [
        p
        for p in panel.list_primitives("region")
        if isinstance(p, PCB_PrimitiveRegion)
        and p.region_type == "CUTOUT"
        and p.layer == int(PCB_LayerId.BOARD_OUTLINE)
    ]
    assert len(cutouts) >= 8

    holes = [p for p in panel.list_primitives("hole") if isinstance(p, PCB_PrimitiveHole)]
    # Original 1 hole * 4 boards + 4 tooling holes + mousebite holes
    assert len(holes) == 4 + 4 + report.mousebite_holes

    mfg_dir = tmp_path / "mousebites_mfg"
    PCB_ManufactureData().export_all(panel, mfg_dir)
    gko_text = (mfg_dir / "Gerber_BoardOutlineLayer.GKO").read_text(encoding="utf-8")
    assert "G04 BOARD_CUTOUT*" in gko_text
    dfm = verify_manufacturing_dir(mfg_dir)
    assert dfm.passed is True, f"DFM issues: {dfm.issues}"
    assert dfm.cpl_rows == 16


def test_panelize_validation_errors() -> None:
    empty_board = PCB_Document(name="NoOutline")
    with pytest.raises(ValidationError):
        panelize_board(empty_board)

    with pytest.raises(ValidationError):
        PanelConfig(rows=0, cols=2)
    with pytest.raises(ValidationError):
        PanelConfig(rows=2, cols=0)
    with pytest.raises(ValidationError):
        PanelConfig(spacing_x_mm=-1.0)
    with pytest.raises(ValidationError):
        PanelConfig(rail_width_mm=-0.5)
    with pytest.raises(ValidationError):
        PanelConfig(mousebite_hole_diameter_mm=0.8, mousebite_pitch_mm=0.6)


# ---------------------------------------------------------------------------
# 2. STEP AP214 3D Export & Validator
# ---------------------------------------------------------------------------


def test_export_board_step_and_validate_geometry(tmp_path: Path) -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    board = PCB_Document(name="StepDemo")
    board.set_board_outline([(0, 0), (50, 0), (50, 35), (0, 35)], auto_close=True)

    board.place_component("R1", reg.get_footprint("0402_SMD"), x=5.0, y=5.0, value="1k")
    board.place_component("R2", reg.get_footprint("0603_SMD"), x=12.0, y=5.0, rotation=45.0, value="10k")
    board.place_component("C1", reg.get_footprint("0805_SMD"), x=20.0, y=5.0, value="1uF")
    board.place_component("Q1", reg.get_footprint("SOT-23"), x=10.0, y=15.0, layer=2, value="2N7002")
    board.place_component("U1", reg.get_footprint("SOT-223"), x=22.0, y=15.0, value="AMS1117-3.3")
    board.place_component("U2", reg.get_footprint("SOIC-8"), x=35.0, y=15.0, value="LM358")
    board.place_component("J1", reg.get_footprint("USB_TYPE_C_16P"), x=25.0, y=30.0, value="USB_C_16P")
    board.place_component("J2", reg.get_footprint("HDR_1x4_2.54MM"), x=5.0, y=28.0, value="HDR_1x4")
    board.place_component("Y1", reg.get_footprint("XTAL_3225_4P"), x=42.0, y=26.0, value="12MHz")

    out_step = tmp_path / "step_demo.step"
    step_text, report = export_board_step(
        board,
        StepExportOptions(board_thickness_mm=1.6, output_path=out_step),
    )

    assert isinstance(report, StepExportReport)
    assert report.board_name == "StepDemo"
    assert report.component_solids == 9
    assert report.solid_count == 10  # 1 substrate + 9 components
    assert report.entity_count > 500
    assert report.output_path == str(out_step.resolve())
    assert out_step.is_file()
    assert out_step.read_text(encoding="utf-8") == step_text

    # Verify package-aware Z heights appear in Cartesian points:
    # Top 0402 -> 1.6 + 0.40 = 2.0, Top USB-C -> 1.6 + 3.20 = 4.8,
    # Top HDR -> 1.6 + 8.50 = 10.1, Bottom SOT-23 -> -1.1
    assert ",2.)" in step_text
    assert ",4.8)" in step_text
    assert ",10.1)" in step_text
    assert ",-1.1)" in step_text

    val = validate_step_text(step_text)
    assert isinstance(val, StepValidationReport)
    assert val.valid is True, f"STEP errors: {val.errors}"
    assert "AUTOMOTIVE_DESIGN" in val.schema_name
    assert val.solid_count == 10
    assert val.entity_count == report.entity_count
    assert val.errors == []

    # Substrate-only mode
    bare_text, bare_report = export_board_step(
        board,
        StepExportOptions(board_thickness_mm=2.0, include_components=False),
    )
    assert bare_report.component_solids == 0
    assert bare_report.solid_count == 1
    assert validate_step_text(bare_text).valid is True


def test_step_export_errors_and_validator_diagnostics() -> None:
    empty = PCB_Document(name="NoOutline")
    with pytest.raises(ExportError):
        export_board_step(empty)

    # Corrupted STEP: duplicate ID, dangling ref, zero solids, missing footer
    bad_step = """ISO-10303-21;
HEADER;
FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));
ENDSEC;
DATA;
#1=CARTESIAN_POINT('',(0.,0.,0.));
#1=CARTESIAN_POINT('',(1.,0.,0.));
#2=VERTEX_POINT('',#999);
ENDSEC;
"""
    val = validate_step_text(bad_step)
    assert val.valid is False
    joined = " | ".join(val.errors)
    assert "END-ISO-10303-21;" in joined
    assert "Duplicate entity definition #1" in joined
    assert "Dangling entity reference #999" in joined
    assert "zero MANIFOLD_SOLID_BREP" in joined


@pytest.mark.skipif(
    not QUICKSTART_EPRJ2.is_file(),
    reason="Real EasyEDA Pro sample 示例工程_快速入门.eprj2 not present on host",
)
def test_export_step_on_real_quickstart_eprj2(tmp_path: Path) -> None:
    local_copy = tmp_path / QUICKSTART_EPRJ2.name
    shutil.copy2(QUICKSTART_EPRJ2, local_copy)

    project = DMT_Project()
    info = project.open_project(local_copy)
    assert info.boards
    pcb_doc = PCB_Document.from_dict(info.boards[0].document_data)

    step_path = tmp_path / "quickstart.step"
    step_text, report = export_board_step(
        pcb_doc, StepExportOptions(board_thickness_mm=1.6, output_path=step_path)
    )
    assert report.solid_count >= 2
    assert report.component_solids >= 1
    assert step_path.is_file()

    val = validate_step_text(step_text)
    assert val.valid is True, f"STEP validation errors on Quickstart: {val.errors}"
    assert "AUTOMOTIVE_DESIGN" in val.schema_name
    assert val.solid_count == report.solid_count


# ---------------------------------------------------------------------------
# 3. LCSC BOM Pricing Engine
# ---------------------------------------------------------------------------


def test_lcsc_pricing_offline_catalog_tiers_and_csv(tmp_path: Path) -> None:
    client = LcscPricingClient()

    # Every standard non-virtual library part is priced in offline catalog
    reg = LIB_LibrariesList(include_standard_parts=True)
    for dev in reg.search(limit=200):
        if dev.is_virtual or not dev.lcsc_part:
            continue
        q = client.lookup_part(dev.lcsc_part)
        assert q is not None, f"Missing offline quote for standard part {dev.lcsc_part} ({dev.name})"
        assert q.price_tiers

    # Tiered volume discounts strictly decrease or stay equal as qty grows
    q_r = client.lookup_part("c25804")
    assert q_r is not None
    p1 = client.unit_price_for_qty(q_r, 1)
    p10 = client.unit_price_for_qty(q_r, 10)
    p100 = client.unit_price_for_qty(q_r, 100)
    p1000 = client.unit_price_for_qty(q_r, 1000)
    assert p1 > p10 > p100 > p1000

    bom_rows = [
        {"designator": "R1, R2", "quantity": 2, "lcsc_part": "C25804", "mpn": "R_0603"},
        {"designator": "U1", "quantity": 1, "lcsc_part": "C6186", "mpn": "AMS1117-3.3"},
        {"designator": "J1", "quantity": 1, "lcsc_part": "C2765186", "mpn": "USB_C_16P"},
    ]
    rep_10 = client.quote_bom(bom_rows, boards_qty=10)
    rep_100 = client.quote_bom(bom_rows, boards_qty=100)
    assert isinstance(rep_10, BomQuoteReport)
    assert rep_10.priced_lines == 3
    assert rep_10.unpriced_lines == 0
    assert rep_10.stock_warnings == []
    assert rep_100.unit_board_cost_usd < rep_10.unit_board_cost_usd
    assert all(isinstance(line, BomQuoteLine) and line.status == "OK" for line in rep_10.lines)

    csv_path = tmp_path / "quote.csv"
    csv_text = client.export_quote_csv(rep_10, output_path=csv_path)
    assert csv_path.is_file()
    assert csv_path.read_text(encoding="utf-8") == csv_text
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(rows) == 3
    assert rows[0]["LCSC Part"] == "C25804"
    assert rows[0]["Status"] == "OK"


def test_lcsc_pricing_custom_fetcher_and_stock_statuses() -> None:
    fetcher_calls: list[str] = []

    def _mock_fetcher(code: str) -> dict | None:
        fetcher_calls.append(code)
        if code == "C900001":
            return {
                "lcsc_part": "C900001",
                "mpn": "CUSTOM-MCU",
                "manufacturer": "MockSemi",
                "stock": 5,
                "moq": 1,
                "price_tiers": [
                    {"min_qty": 1, "unit_price_usd": 2.50},
                    {"min_qty": 10, "unit_price_usd": 2.10},
                ],
            }
        return None

    custom_overrides = {
        "C900002": LcscPartQuote(
            lcsc_part="C900002",
            mpn="OOS-IC",
            stock=0,
            price_tiers=[LcscPriceTier(min_qty=1, unit_price_usd=1.25)],
            source="custom_catalog",
        )
    }

    client = LcscPricingClient(custom_quotes=custom_overrides, fetcher=_mock_fetcher)
    bom_rows = [
        {"Designator": "U1", "Quantity": 1, "LCSC Part": "C900001", "MPN": "CUSTOM-MCU"},
        {"Designator": "U2", "Quantity": 1, "LCSC Part": "C900002", "MPN": "OOS-IC"},
        {"Designator": "R1", "Quantity": 2, "LCSC Part": "C25804", "MPN": "10k"},
        {"Designator": "X1", "Quantity": 1, "LCSC Part": "C99999999", "MPN": "UNKNOWN"},
        {"Designator": "TP1", "Quantity": 1, "LCSC Part": "", "MPN": "TESTPAD"},
    ]

    report = client.quote_bom(bom_rows, boards_qty=10)
    by_des = {line.designators: line for line in report.lines}
    assert by_des["U1"].status == "LOW_STOCK"
    assert by_des["U1"].source == "live_fetcher"
    assert by_des["U1"].unit_price_usd == pytest.approx(2.10)
    assert by_des["U2"].status == "OUT_OF_STOCK"
    assert by_des["U2"].source == "custom_catalog"
    assert by_des["R1"].status == "OK"
    assert by_des["R1"].source == "offline_catalog"
    assert by_des["X1"].status == "UNPRICED"
    assert by_des["TP1"].status == "UNPRICED"
    assert report.priced_lines == 3
    assert report.unpriced_lines == 2
    assert len(report.stock_warnings) == 2
    assert "C900001" in fetcher_calls


def test_lcsc_pricing_rejects_bool_float_and_bad_string_quantities() -> None:
    client = LcscPricingClient()
    for bad_qty in (True, False, 2.5, 2.0, "2.5", "0", "-1", "", "abc"):
        with pytest.raises(ValidationError):
            client.quote_bom([{"designator": "R1", "quantity": bad_qty, "lcsc_part": "C25804"}])

    # Valid CSV integer string continues to be accepted
    ok_report = client.quote_bom(
        [{"Designator": "R1, R2, R3", "Quantity": "3", "LCSC Part": "C25804"}],
        boards_qty=10,
    )
    assert ok_report.priced_lines == 1
    assert ok_report.lines[0].qty_per_board == 3
    assert ok_report.lines[0].total_qty == 30


# ---------------------------------------------------------------------------
# 4. CLI Commands: panelize, export-step, quote-bom
# ---------------------------------------------------------------------------


def test_cli_panelize_export_step_and_quote_bom(tmp_path: Path) -> None:
    src_epro = _create_project_archive(tmp_path)

    # 1. jlceda panelize (V-Cut & Mousebites)
    panel_vcut_epro = tmp_path / "panel_vcut.epro"
    res_p1 = runner.invoke(
        app,
        [
            "panelize",
            str(src_epro),
            "--out",
            str(panel_vcut_epro),
            "--rows",
            "2",
            "--cols",
            "2",
            "--mode",
            "vcut",
            "--rail",
            "5.0",
            "--json",
        ],
    )
    assert res_p1.exit_code == 0, res_p1.output
    p1_data = json.loads(res_p1.stdout)
    assert p1_data["report"]["board_count"] == 4
    assert p1_data["report"]["separation_mode"] == "vcut"
    assert panel_vcut_epro.is_file()

    # Exported panel archive passes verify-mfg directly!
    res_vmfg = runner.invoke(app, ["verify-mfg", str(panel_vcut_epro), "--json"])
    assert res_vmfg.exit_code == 0, res_vmfg.output
    assert json.loads(res_vmfg.stdout)["passed"] is True

    panel_mb_epro = tmp_path / "panel_mb.epro"
    res_p2 = runner.invoke(
        app,
        [
            "panelize",
            str(src_epro),
            "--out",
            str(panel_mb_epro),
            "--rows",
            "2",
            "--cols",
            "2",
            "--mode",
            "mousebites",
            "--rail",
            "4.0",
            "--json",
        ],
    )
    assert res_p2.exit_code == 0, res_p2.output
    p2_data = json.loads(res_p2.stdout)
    assert p2_data["report"]["separation_mode"] == "mousebites"
    assert p2_data["report"]["mousebite_holes"] > 0

    # 2. jlceda export-step
    step_out = tmp_path / "board_out.step"
    res_step = runner.invoke(
        app,
        [
            "export-step",
            str(src_epro),
            "--out",
            str(step_out),
            "--thickness",
            "1.6",
            "--json",
        ],
    )
    assert res_step.exit_code == 0, res_step.output
    step_meta = json.loads(res_step.stdout)
    assert step_meta["solid_count"] == 5  # substrate + R1, R2, C1, U1
    assert step_out.is_file()
    assert validate_step_text(step_out.read_text(encoding="utf-8")).valid is True

    # 3. jlceda quote-bom
    quote_csv = tmp_path / "bom_quote.csv"
    res_quote = runner.invoke(
        app,
        [
            "quote-bom",
            str(src_epro),
            "--qty",
            "25",
            "--out",
            str(quote_csv),
            "--json",
        ],
    )
    assert res_quote.exit_code == 0, res_quote.output
    q_data = json.loads(res_quote.stdout)
    assert q_data["boards_qty"] == 25
    assert q_data["priced_lines"] == 3  # R1+R2 grouped, C1, U1
    assert q_data["unpriced_lines"] == 0
    assert q_data["total_cost_usd"] > 0.0
    assert quote_csv.is_file()

    # 4. jlceda autoroute (with --auto-place and --grid)
    routed_epro = tmp_path / "routed.epro"
    res_ar = runner.invoke(
        app,
        [
            "autoroute",
            str(src_epro),
            "--out",
            str(routed_epro),
            "--auto-place",
            "--grid",
            "0.25",
            "--json",
        ],
    )
    assert res_ar.exit_code == 0, res_ar.output
    ar_data = json.loads(res_ar.stdout)
    assert routed_epro.is_file()
    assert ar_data["auto_place"] is not None
    assert ar_data["auto_place"]["overlapping_pairs"] == 0
    assert ar_data["autoroute"]["nets_routed"] == ar_data["autoroute"]["nets_attempted"]
    assert ar_data["autoroute"]["remaining_airwires"] == 0
    assert ar_data["autoroute"]["tracks_created"] > 0

    # Routed output archive passes DRC cleanly
    res_drc = runner.invoke(app, ["drc", str(routed_epro), "--json"])
    assert res_drc.exit_code == 0, res_drc.output
    assert json.loads(res_drc.stdout)["passed"] is True


def test_direction5_package_exports() -> None:
    import jlceda.lib as lib_pkg
    import jlceda.pcb as pcb_pkg

    for name in (
        "autoroute",
        "AutoPlaceConfig",
        "AutoPlaceReport",
        "AutoRouteConfig",
        "AutoRouteReport",
        "auto_place_components",
        "auto_route_board",
        "length_tuning",
        "NetLengthResult",
        "DiffPairSpec",
        "DiffPairResult",
        "LengthMatchGroup",
        "LengthTuningViolation",
        "LengthCheckReport",
        "MeanderConfig",
        "TuneResult",
        "measure_net_length",
        "estimate_diff_impedance",
        "check_diff_pairs",
        "check_matched_lengths",
        "tune_net_length",
        "panelize",
        "PanelSeparationMode",
        "PanelConfig",
        "PanelReport",
        "panelize_board",
        "step_export",
        "StepExportOptions",
        "StepExportReport",
        "StepValidationReport",
        "export_board_step",
        "validate_step_text",
    ):
        assert hasattr(pcb_pkg, name), f"Missing export jlceda.pcb.{name}"
        assert name in pcb_pkg.__all__, f"Missing {name} in jlceda.pcb.__all__"

    for name in (
        "lcsc_pricing",
        "LcscPriceTier",
        "LcscPartQuote",
        "BomQuoteLine",
        "BomQuoteReport",
        "LcscPricingClient",
    ):
        assert hasattr(lib_pkg, name), f"Missing export jlceda.lib.{name}"
        assert name in lib_pkg.__all__, f"Missing {name} in jlceda.lib.__all__"
