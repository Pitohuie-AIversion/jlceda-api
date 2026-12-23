"""Tests for RS-274X/Excellon DFM verifier, CJK vector silkscreen, clipped pours, and `verify-mfg` CLI."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError as PydanticValidationError
from typer.testing import CliRunner

from jlceda import EdaAPI
from jlceda.cli import app
from jlceda.core.geometry import Point2D, point_in_polygon
from jlceda.lib.models import PadShape, PadType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb import (
    DfmIssue,
    DfmRules,
    DfmVerifyReport,
    ExcellonParseSummary,
    GerberParseSummary,
    PCB_Document,
    PCB_LayerId,
    PCB_ManufactureData,
    PCB_PrimitivePad,
    clip_pour,
    dfm_verify,
    parse_excellon,
    parse_gerber,
    pour_engine,
    render_text_polylines,
    vector_font,
    verify_manufacturing_dir,
)

runner = CliRunner()
_EXAMPLE_EPRJ2 = Path(
    r"X:\Users\Administrator\Documents\LCEDA-Pro\example-projects\示例工程_快速入门.eprj2"
)


def _build_clean_board(name: str = "CleanDfmBoard") -> PCB_Document:
    lib = LIB_LibrariesList()
    fp_0603 = lib.get_footprint("0603_SMD")
    fp_hdr = lib.get_footprint("HDR_1x4_2.54MM")

    board = PCB_Document(name=name, copper_layers=2)
    board.set_board_outline([(0, 0), (50, 0), (50, 40), (0, 40)], auto_close=True)

    r1 = board.place_component("R1", fp_0603, x=12.0, y=20.0, value="10k", lcsc_part="C25804")
    j1 = board.place_component("J1", fp_hdr, x=28.0, y=20.0, value="HDR4", lcsc_part="C492401")
    r1.get_pad("1").net_name = "VCC"
    r1.get_pad("2").net_name = "SIG"
    j1.get_pad("1").net_name = "VCC"
    j1.get_pad("2").net_name = "SIG"

    p_r1_1 = r1.world_pad_position("1")
    p_j1_1 = j1.world_pad_position("1")
    board.create_track(p_r1_1, (p_r1_1.x, 25.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")
    board.create_track((p_r1_1.x, 25.0), (p_j1_1.x, 25.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")
    board.create_track((p_j1_1.x, 25.0), p_j1_1, width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")

    p_r1_2 = r1.world_pad_position("2")
    p_j1_2 = j1.world_pad_position("2")
    board.create_track(p_r1_2, (16.0, 14.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="SIG")
    board.create_via(16.0, 14.0, diameter=0.60, drill_diameter=0.30, net_name="SIG", start_layer=1, end_layer=2)
    board.create_track((16.0, 14.0), (p_j1_2.x, 14.0), width=0.25, layer=PCB_LayerId.BOTTOM_LAYER, net_name="SIG")
    board.create_track((p_j1_2.x, 14.0), p_j1_2, width=0.25, layer=PCB_LayerId.BOTTOM_LAYER, net_name="SIG")
    board.create_hole(5.0, 5.0, diameter=2.0, plated=False)
    board.create_text("REV-1.0", 25.0, 35.0, layer=PCB_LayerId.TOP_SILK, height=1.0, stroke_width=0.15)
    return board


def _create_clean_epro(workspace: Path, filename: str = "clean_dfm.epro") -> Path:
    api = EdaAPI(workspace_root=workspace)
    api.dmt_Project.create_project("DfmCliProj")
    sch = api.dmt_Project.create_schematic("Main")
    brd = api.dmt_Project.create_board("MainBoard", schematic_uuid=sch.uuid)

    api.bind_board(brd.uuid)
    board = _build_clean_board("MainBoard")
    # Copy primitives & outline onto active board
    api.pcb_Document.set_board_outline([(0, 0), (50, 0), (50, 40), (0, 40)], auto_close=True)
    lib = api.lib_LibrariesList
    fp_0603 = lib.get_footprint("0603_SMD")
    fp_hdr = lib.get_footprint("HDR_1x4_2.54MM")
    r1 = api.pcb_Document.place_component("R1", fp_0603, x=12.0, y=20.0, value="10k")
    j1 = api.pcb_Document.place_component("J1", fp_hdr, x=28.0, y=20.0, value="HDR4")
    r1.get_pad("1").net_name = "VCC"
    j1.get_pad("1").net_name = "VCC"
    api.pcb_Document.create_track(
        r1.world_pad_position("1"),
        j1.world_pad_position("1"),
        width=0.25,
        layer=PCB_LayerId.TOP_LAYER,
        net_name="VCC",
    )
    api.pcb_Document.create_via(16.0, 14.0, diameter=0.60, drill_diameter=0.30, net_name="VCC")
    api.pcb_Document.create_hole(5.0, 5.0, diameter=2.0, plated=False)
    api.pcb_Document.create_text("DFM-OK", 25.0, 35.0, layer=PCB_LayerId.TOP_SILK, height=1.0, stroke_width=0.15)
    assert board.name == "MainBoard"
    api.sync_active_to_project()
    return api.dmt_Project.save_project(filename)


# ---------------------------------------------------------------------------
# 1. RS-274X Gerber Parser Tests
# ---------------------------------------------------------------------------


def test_parse_gerber_valid_mm_and_in_formats() -> None:
    mm_gerber = "\n".join(
        [
            "G04 Valid RS-274X test*",
            "%FSLAX46Y46*%",
            "%MOMM*%",
            "%LPD*%",
            "%ADD10C,0.2500*%",
            "%ADD11R,1.2000X0.8000*%",
            "D10*",
            "X2000000Y3000000D02*",
            "X12000000Y3000000D01*",
            "Y13000000D01*",
            "D11*",
            "X20000000Y15000000D03*",
            "G36*",
            "X1000000Y1000000D02*",
            "X5000000Y1000000D01*",
            "X5000000Y5000000D01*",
            "X1000000Y1000000D01*",
            "G37*",
            "%LPC*%",
            "D10*",
            "X3000000Y3000000D03*",
            "%LPD*%",
            "M02*",
        ]
    )
    summary = parse_gerber(mm_gerber, filename="test.GTL")
    assert isinstance(summary, GerberParseSummary)
    assert summary.filename == "test.GTL"
    assert summary.units == "MM"
    assert summary.format_spec == "LAX46Y46"
    assert summary.aperture_count == 2
    assert summary.min_aperture_mm == pytest.approx(0.25)
    assert summary.draw_count == 2
    assert summary.flash_count == 2
    assert summary.region_count == 1
    assert summary.polarity_switches == 2
    assert summary.final_polarity == "LPD"
    assert summary.has_eof is True
    assert summary.syntax_errors == []
    assert summary.bbox is not None
    assert summary.bbox.min_x == pytest.approx(1.0)
    assert summary.bbox.min_y == pytest.approx(1.0)
    assert summary.bbox.max_x == pytest.approx(20.0)
    assert summary.bbox.max_y == pytest.approx(15.0)

    # Inch units + 2.4 format spec
    in_gerber = "\n".join(
        [
            "%FSLAX24Y24*%",
            "%MOIN*%",
            "%LPD*%",
            "%ADD10C,0.0100*%",
            "D10*",
            "X10000Y20000D03*",
            "M02*",
        ]
    )
    in_sum = parse_gerber(in_gerber, filename="inch.GTL")
    assert in_sum.units == "IN"
    assert in_sum.format_spec == "LAX24Y24"
    assert in_sum.min_aperture_mm == pytest.approx(0.254)
    assert in_sum.bbox is not None
    assert in_sum.bbox.min_x == pytest.approx(25.4)
    assert in_sum.bbox.min_y == pytest.approx(50.8)
    assert in_sum.syntax_errors == []


def test_parse_gerber_catches_syntax_errors() -> None:
    bad_gerber = "\n".join(
        [
            "G04 Bad comment * with unescaped asterisk*",
            "%FSLAX46Y46*%",
            "%MOMM*%",
            "%LPD*%",
            "%ADD10C,0.2000*%",
            "D99*",
            "X1000000Y1000000D03*",
            "G36*",
            "X0Y0D02*",
            "X1000000Y0D01*",
            "%LPC*%",
        ]
    )
    summary = parse_gerber(bad_gerber, filename="broken.GTL")
    assert summary.has_eof is False
    assert summary.final_polarity == "LPC"
    joined = "\n".join(summary.syntax_errors)
    assert "G04" in joined
    assert "D99" in joined
    assert "G36" in joined


def test_parse_excellon_valid_and_errors() -> None:
    metric_drl = "\n".join(
        [
            "M48",
            "; Drill test",
            "METRIC,TZ",
            "FMAT,2",
            "T01C0.3000",
            "T02C1.0000",
            "%",
            "G90",
            "G05",
            "T01",
            "X10.0000Y20.0000",
            "X15.5000Y25.5000",
            "T02",
            "X5.0000Y5.0000",
            "M30",
        ]
    )
    res = parse_excellon(metric_drl, filename="Drill_Through.drl")
    assert isinstance(res, ExcellonParseSummary)
    assert res.units == "METRIC"
    assert res.tool_count == 2
    assert res.min_drill_mm == pytest.approx(0.30)
    assert res.hit_count == 3
    assert res.has_header is True
    assert res.has_eof is True
    assert res.syntax_errors == []
    assert res.bbox is not None
    assert res.bbox.min_x == pytest.approx(5.0)
    assert res.bbox.min_y == pytest.approx(5.0)
    assert res.bbox.max_x == pytest.approx(15.5)
    assert res.bbox.max_y == pytest.approx(25.5)

    # INCH drill file
    inch_drl = "\n".join(
        [
            "M48",
            "INCH,TZ",
            "T01C0.0200",
            "%",
            "G90",
            "T01",
            "X1.0000Y0.5000",
            "M30",
        ]
    )
    in_res = parse_excellon(inch_drl, filename="inch.drl")
    assert in_res.units == "INCH"
    assert in_res.min_drill_mm == pytest.approx(0.508)
    assert in_res.bbox is not None
    assert in_res.bbox.min_x == pytest.approx(25.4)
    assert in_res.bbox.min_y == pytest.approx(12.7)

    # Broken Excellon: undefined tool, hit without tool, missing M48 & M30
    bad_drl = "\n".join(
        [
            "METRIC,TZ",
            "T01C0.3000",
            "%",
            "T99",
            "X10.0000Y10.0000",
        ]
    )
    bad_res = parse_excellon(bad_drl, filename="bad.drl")
    assert bad_res.has_header is False
    assert bad_res.has_eof is False
    assert any("T99" in e for e in bad_res.syntax_errors)
    assert any("active" in e.lower() for e in bad_res.syntax_errors)


def test_dfm_models_forbid_extra_fields() -> None:
    with pytest.raises(PydanticValidationError):
        DfmRules(min_aperture_mm=0.1, unknown_option=True)  # type: ignore[call-arg]
    with pytest.raises(PydanticValidationError):
        DfmIssue(code="DFM001", severity="CRITICAL", file="a.GTL", message="bad")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Full Manufacturing Bundle Verifier (DFM001 - DFM008)
# ---------------------------------------------------------------------------


def test_verify_manufacturing_dir_clean_board_passes(tmp_path: Path) -> None:
    board = _build_clean_board()
    out_dir = tmp_path / "clean_mfg"
    PCB_ManufactureData().export_all(board, out_dir)

    report = verify_manufacturing_dir(out_dir)
    assert isinstance(report, DfmVerifyReport)
    assert report.passed is True
    assert report.issues == []
    assert len(report.gerber_files) >= 9
    assert len(report.drill_files) == 1
    assert report.bom_rows == 2
    assert report.cpl_rows == 2


def test_verify_manufacturing_dir_all_dfm_codes_001_to_008(tmp_path: Path) -> None:
    board = _build_clean_board()
    mfg = PCB_ManufactureData()

    def _export_fresh(sub: str) -> Path:
        d = tmp_path / sub
        mfg.export_all(board, d)
        return d

    # DFM001: Gerber syntax error (undefined aperture) & Excellon syntax error (undefined tool)
    d1 = _export_fresh("case_dfm001")
    gtl_p = d1 / "Gerber_TopLayer.GTL"
    gtl_p.write_text(gtl_p.read_text(encoding="utf-8").replace("M02*", "D99*\nM02*"), encoding="utf-8")
    drl_p = d1 / "Drill_Through.drl"
    drl_p.write_text(drl_p.read_text(encoding="utf-8").replace("M30", "T88\nM30"), encoding="utf-8")
    r1 = verify_manufacturing_dir(d1)
    assert r1.passed is False
    assert any(i.code == "DFM001" and i.file == "Gerber_TopLayer.GTL" for i in r1.issues)
    assert any(i.code == "DFM001" and i.file == "Drill_Through.drl" for i in r1.issues)

    # DFM002: Missing M02* in Gerber and missing M30 in Excellon
    d2 = _export_fresh("case_dfm002")
    gtl_p = d2 / "Gerber_TopLayer.GTL"
    gtl_p.write_text(gtl_p.read_text(encoding="utf-8").replace("M02*", ""), encoding="utf-8")
    drl_p = d2 / "Drill_Through.drl"
    drl_p.write_text(drl_p.read_text(encoding="utf-8").replace("M30", ""), encoding="utf-8")
    r2 = verify_manufacturing_dir(d2)
    assert r2.passed is False
    assert any(i.code == "DFM002" and i.file == "Gerber_TopLayer.GTL" for i in r2.issues)
    assert any(i.code == "DFM002" and i.file == "Drill_Through.drl" for i in r2.issues)

    # DFM003: Final polarity != LPD
    d3 = _export_fresh("case_dfm003")
    gtl_p = d3 / "Gerber_TopLayer.GTL"
    gtl_p.write_text(gtl_p.read_text(encoding="utf-8").replace("M02*", "%LPC*%\nM02*"), encoding="utf-8")
    r3 = verify_manufacturing_dir(d3)
    assert r3.passed is False
    assert any(i.code == "DFM003" and i.file == "Gerber_TopLayer.GTL" for i in r3.issues)

    # DFM004: Aperture below min_aperture_mm
    d4 = _export_fresh("case_dfm004")
    gtl_p = d4 / "Gerber_TopLayer.GTL"
    gtl_p.write_text(
        gtl_p.read_text(encoding="utf-8").replace("%LPD*%", "%LPD*%\n%ADD95C,0.0500*%"),
        encoding="utf-8",
    )
    r4 = verify_manufacturing_dir(d4, rules=DfmRules(min_aperture_mm=0.08))
    assert r4.passed is False
    assert any(i.code == "DFM004" and i.file == "Gerber_TopLayer.GTL" for i in r4.issues)

    # DFM005: Drill below min_drill_mm
    d5 = _export_fresh("case_dfm005")
    drl_p = d5 / "Drill_Through.drl"
    drl_p.write_text(
        drl_p.read_text(encoding="utf-8").replace("T01C0.3000", "T01C0.1000"),
        encoding="utf-8",
    )
    r5 = verify_manufacturing_dir(d5, rules=DfmRules(min_drill_mm=0.15))
    assert r5.passed is False
    assert any(i.code == "DFM005" and i.file == "Drill_Through.drl" for i in r5.issues)

    # DFM006: Empty or missing GKO outline
    d6_empty = _export_fresh("case_dfm006_empty")
    (d6_empty / "Gerber_BoardOutlineLayer.GKO").write_text(
        "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nM02*\n", encoding="utf-8"
    )
    r6_empty = verify_manufacturing_dir(d6_empty)
    assert r6_empty.passed is False
    assert any(i.code == "DFM006" for i in r6_empty.issues)

    d6_missing = _export_fresh("case_dfm006_missing")
    (d6_missing / "Gerber_BoardOutlineLayer.GKO").unlink()
    r6_missing = verify_manufacturing_dir(d6_missing)
    assert r6_missing.passed is False
    assert any(i.code == "DFM006" for i in r6_missing.issues)

    # DFM007: Copper and drill features outside GKO bbox + outline_margin_tol_mm
    d7 = _export_fresh("case_dfm007")
    gtl_p = d7 / "Gerber_TopLayer.GTL"
    gtl_p.write_text(
        gtl_p.read_text(encoding="utf-8").replace("M02*", "D10*\nX70000000Y20000000D03*\nM02*"),
        encoding="utf-8",
    )
    drl_p = d7 / "Drill_Through.drl"
    drl_p.write_text(
        drl_p.read_text(encoding="utf-8").replace("M30", "X-10.0000Y20.0000\nM30"),
        encoding="utf-8",
    )
    r7 = verify_manufacturing_dir(d7, rules=DfmRules(outline_margin_tol_mm=0.5))
    assert r7.passed is False
    assert any(i.code == "DFM007" and i.file == "Gerber_TopLayer.GTL" for i in r7.issues)
    assert any(i.code == "DFM007" and i.file == "Drill_Through.drl" for i in r7.issues)

    # DFM008: Corrupted BOM.csv and CPL.csv
    d8 = _export_fresh("case_dfm008")
    (d8 / "BOM.csv").write_text("Designator,Quantity\nR1,0\n", encoding="utf-8")
    (d8 / "CPL.csv").write_text(
        "Designator,Val,Package,Mid X,Mid Y,Rotation,Layer\nR1,10k,0603,bad_x,20.0,0.0,MidLayer\n",
        encoding="utf-8",
    )
    r8 = verify_manufacturing_dir(d8)
    assert r8.passed is False
    assert any(i.code == "DFM008" and i.file == "BOM.csv" for i in r8.issues)
    assert any(i.code == "DFM008" and i.file == "CPL.csv" for i in r8.issues)


# ---------------------------------------------------------------------------
# 3. `jlceda verify-mfg` CLI Tests
# ---------------------------------------------------------------------------


def test_cli_verify_mfg_directory_and_epro(tmp_path: Path) -> None:
    epro = _create_clean_epro(tmp_path)

    # Verify directly on .epro archive
    res_epro = runner.invoke(app, ["verify-mfg", str(epro), "--json"])
    assert res_epro.exit_code == 0, res_epro.output
    data_epro = json.loads(res_epro.stdout)
    assert data_epro["passed"] is True
    assert data_epro["issues"] == []
    assert data_epro["bom_rows"] == 2
    assert data_epro["cpl_rows"] == 2

    # Export to dir, then verify directory (human + JSON)
    out_dir = tmp_path / "mfg_dir"
    res_exp = runner.invoke(app, ["export-mfg", str(epro), "--out", str(out_dir)])
    assert res_exp.exit_code == 0

    res_dir_json = runner.invoke(app, ["verify-mfg", str(out_dir), "--json"])
    assert res_dir_json.exit_code == 0
    assert json.loads(res_dir_json.stdout)["passed"] is True

    res_dir_human = runner.invoke(app, ["verify-mfg", str(out_dir)])
    assert res_dir_human.exit_code == 0
    assert "PASSED" in res_dir_human.stdout

    # Strict threshold triggers non-zero exit code
    res_strict = runner.invoke(app, ["verify-mfg", str(out_dir), "--min-drill", "0.50", "--json"])
    assert res_strict.exit_code != 0
    strict_payload = json.loads(res_strict.stdout)
    assert strict_payload["passed"] is False
    assert any(iss["code"] == "DFM005" for iss in strict_payload["issues"])

    # Missing path returns non-zero exit code
    res_missing = runner.invoke(app, ["verify-mfg", str(tmp_path / "no_such_target")])
    assert res_missing.exit_code != 0


# ---------------------------------------------------------------------------
# 4. CJK Silkscreen Vector Gerber Integration Tests
# ---------------------------------------------------------------------------


def test_cjk_silkscreen_gerber_emits_real_vector_glyphs_and_parses_cleanly() -> None:
    assert dfm_verify.parse_gerber is parse_gerber
    assert pour_engine.clip_pour is clip_pour
    assert vector_font.render_text_polylines is render_text_polylines

    board = PCB_Document(name="CjkSilkBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (60, 0), (60, 40), (0, 40)], auto_close=True)
    board.create_text(
        "嘉立创电源板",
        30.0,
        20.0,
        layer=PCB_LayerId.TOP_SILK,
        height=2.0,
        stroke_width=0.15,
    )

    gto = PCB_ManufactureData().export_gerber_layer(board, PCB_LayerId.TOP_SILK)
    assert "G04 TEXT 嘉立创电源板*" in gto

    summary = parse_gerber(gto, filename="Gerber_TopSilkscreenLayer.GTO")
    assert summary.syntax_errors == []
    assert summary.has_eof is True
    assert summary.final_polarity == "LPD"
    assert summary.min_aperture_mm == pytest.approx(0.15)
    # Real CJK glyphs (TrueType or built-in CJK strokes) produce far more draws than 6x4=24 fallback boxes
    assert summary.draw_count > 30
    assert summary.bbox is not None
    # Verify text stays within centered DRC009 bounding box around (30, 20)
    # 6 chars * 2.0 * 0.6 = 7.2 mm wide -> x in [26.4, 33.6], y in [19.0, 21.0]
    assert summary.bbox.min_x >= 26.4 - 1e-4
    assert summary.bbox.max_x <= 33.6 + 1e-4
    assert summary.bbox.min_y >= 19.0 - 1e-4
    assert summary.bbox.max_y <= 21.0 + 1e-4


# ---------------------------------------------------------------------------
# 5. Clipped Pour Gerber Integration Tests (Islands, Holes, Thermal Spokes, Outline)
# ---------------------------------------------------------------------------


def test_clipped_pour_gerber_removes_dead_islands_and_cuts_interior_holes() -> None:
    board = PCB_Document(name="ClippedPourBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 20), (0, 20)], auto_close=True)
    # Pour intentionally extends beyond board outline to verify outline clipping
    board.create_pour(
        [(-5, -5), (45, -5), (45, 25), (-5, 25)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.3,
        thermal_relief=False,
    )
    # Same-net GND anchor ONLY in left half (x=8, y=10)
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="G1",
            shape=PadShape.ROUND,
            pad_type=PadType.SMD,
            layer=1,
            x=8.0,
            y=10.0,
            width=1.4,
            height=1.4,
            net_name="GND",
        )
    )
    # Foreign-net track splitting the pour vertically at x=20
    board.create_track((20.0, -2.0), (20.0, 22.0), width=1.0, layer=1, net_name="SIG")
    # Interior foreign-net via inside left half -> creates an interior hole in the left face
    board.create_via(13.0, 10.0, diameter=0.8, drill_diameter=0.4, net_name="VCC")

    mfg = PCB_ManufactureData()

    # 1. export_gerber_layer_clipped with remove_islands=True
    gtl_clipped = mfg.export_gerber_layer_clipped(
        board, PCB_LayerId.TOP_LAYER, remove_islands=True, clip_to_outline=True
    )
    assert "G04 REMOVED_ISLANDS 1*" in gtl_clipped
    assert "%LPC*%" in gtl_clipped
    assert "%LPD*%" in gtl_clipped
    sum_clipped = parse_gerber(gtl_clipped, filename="clipped.GTL")
    assert sum_clipped.syntax_errors == []
    assert sum_clipped.has_eof is True
    assert sum_clipped.final_polarity == "LPD"
    # Outer left face + interior hole around VCC via => at least 2 G36/G37 regions & 2 polarity switches
    assert sum_clipped.region_count >= 2
    assert sum_clipped.polarity_switches >= 2
    assert sum_clipped.bbox is not None
    # Right island (x > 20.8) must be removed; left pour clipped cleanly at x >= 0.0
    assert sum_clipped.bbox.min_x >= -1e-4
    assert sum_clipped.bbox.max_x <= 20.0 + 1e-4

    # 2. export_gerber_layer_clipped with remove_islands=False keeps right half up to outline x=40.0
    gtl_with_islands = mfg.export_gerber_layer_clipped(
        board, PCB_LayerId.TOP_LAYER, remove_islands=False, clip_to_outline=True
    )
    sum_with_islands = parse_gerber(gtl_with_islands, filename="with_islands.GTL")
    assert sum_with_islands.syntax_errors == []
    assert sum_with_islands.bbox is not None
    assert sum_with_islands.bbox.max_x == pytest.approx(40.0, abs=1e-3)
    assert sum_with_islands.bbox.min_x == pytest.approx(0.0, abs=1e-3)


def test_pour_gerber_omits_colliding_thermal_spokes() -> None:
    board = PCB_Document(name="ThermalCollisionBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    board.create_pour(
        [(2, 2), (38, 2), (38, 28), (2, 28)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.25,
        thermal_relief=True,
    )
    # Same-net GND pad at (20, 15), size 1.6 x 1.2
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="G1",
            shape=PadShape.RECT,
            pad_type=PadType.SMD,
            layer=1,
            x=20.0,
            y=15.0,
            width=1.6,
            height=1.2,
            net_name="GND",
        )
    )
    # Foreign-net track directly blocking the +X spoke at x=21.2
    board.create_track((21.2, 12.0), (21.2, 18.0), width=0.3, layer=1, net_name="VCC")

    mfg = PCB_ManufactureData()
    gtl_clipped = mfg.export_gerber_layer_clipped(board, PCB_LayerId.TOP_LAYER)
    gtl_standard = mfg.export_gerber_layer(board, PCB_LayerId.TOP_LAYER)

    for label, gtl in (("clipped", gtl_clipped), ("standard", gtl_standard)):
        summary = parse_gerber(gtl, filename=f"{label}.GTL")
        assert summary.syntax_errors == [], f"{label} syntax errors: {summary.syntax_errors}"
        assert summary.has_eof is True
        assert summary.final_polarity == "LPD"
        assert "G04 THERMAL_RELIEFS*" in gtl
        thermal_block = gtl.split("G04 THERMAL_RELIEFS*", 1)[1]
        # Exactly 3 surviving spokes (east spoke blocked by VCC track is omitted!)
        assert thermal_block.count("X20000000Y15000000D02*") == 3


def _eval_gerber_region_copper_at(gerber_text: str, x_mm: float, y_mm: float) -> bool:
    """Replay Gerber G36/G37 region paint order with %LPD*%/%LPC*% polarity at (x_mm, y_mm)."""
    polarity = "LPD"
    in_region = False
    verts: list[Point2D] = []
    painted = False
    pt = Point2D(x=x_mm, y=y_mm)
    coord_re = re.compile(r"^X(-?\d+)Y(-?\d+)D0[12]\*$")

    for raw in gerber_text.splitlines():
        line = raw.strip()
        if line == "%LPD*%":
            polarity = "LPD"
        elif line == "%LPC*%":
            polarity = "LPC"
        elif line == "G36*":
            in_region = True
            verts = []
        elif line == "G37*":
            in_region = False
            if len(verts) >= 4 and verts[0] == verts[-1]:
                ring = verts[:-1]
            else:
                ring = verts
            if len(ring) >= 3 and point_in_polygon(pt, ring, tol=1e-5):
                painted = polarity == "LPD"
            verts = []
        elif in_region:
            m = coord_re.match(line)
            if m:
                verts.append(Point2D(x=int(m.group(1)) / 1_000_000.0, y=int(m.group(2)) / 1_000_000.0))
    return painted


def test_nested_kept_face_not_erased_by_enclosing_lpc_hole() -> None:
    """Regression: outer frame (smaller net_area) must emit before nested inner face (larger net_area)."""
    board = PCB_Document(name="NestedKeptFaces", copper_layers=2)
    board.set_board_outline([(0, 0), (14, 0), (14, 14), (0, 14)], auto_close=True)
    board.create_pour(
        [(0, 0), (14, 0), (14, 14), (0, 14)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.3,
        thermal_relief=False,
    )
    # Closed foreign-net track ring splitting the 14x14 pour into outer frame + inner 9x9 island
    ring = [(2.0, 2.0), (12.0, 2.0), (12.0, 12.0), (2.0, 12.0)]
    for i in range(4):
        board.create_track(ring[i], ring[(i + 1) % 4], width=0.4, layer=1, net_name="SIG")
    # Anchor BOTH outer frame (0.7, 0.7) and inner island (7.0, 7.0) to GND
    board.create_via(0.7, 0.7, diameter=0.6, drill_diameter=0.3, net_name="GND")
    board.create_via(7.0, 7.0, diameter=0.6, drill_diameter=0.3, net_name="GND")
    # Depth-3 foreign-net via inside the inner island at (5.0, 5.0)
    board.create_via(5.0, 5.0, diameter=0.8, drill_diameter=0.4, net_name="VCC")

    mfg = PCB_ManufactureData()
    for label, gtl in (
        ("clipped", mfg.export_gerber_layer_clipped(board, PCB_LayerId.TOP_LAYER)),
        ("standard", mfg.export_gerber_layer(board, PCB_LayerId.TOP_LAYER)),
    ):
        summary = parse_gerber(gtl, filename=f"{label}.GTL")
        assert summary.syntax_errors == [], f"{label}: {summary.syntax_errors}"
        assert summary.has_eof is True
        assert summary.final_polarity == "LPD"
        # Outer frame kept, foreign ring cleared, inner 9x9 island preserved, depth-3 foreign via cleared
        assert _eval_gerber_region_copper_at(gtl, 0.7, 0.7) is True, f"{label}: outer frame missing"
        assert _eval_gerber_region_copper_at(gtl, 2.0, 7.0) is False, f"{label}: foreign ring not cleared"
        assert _eval_gerber_region_copper_at(gtl, 7.0, 7.0) is True, f"{label}: nested inner island erased!"
        assert _eval_gerber_region_copper_at(gtl, 5.0, 5.0) is False, f"{label}: depth-3 foreign via hole missing"


def test_trapped_unanchored_dead_island_removed_in_standard_and_clipped_gerber() -> None:
    """Regression: unanchored 9x9 island trapped inside closed foreign ring must be cleared in export_gerber_layer."""
    board = PCB_Document(name="TrappedDeadIsland", copper_layers=2)
    board.set_board_outline([(0, 0), (14, 0), (14, 14), (0, 14)], auto_close=True)
    board.create_pour(
        [(0, 0), (14, 0), (14, 14), (0, 14)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.3,
        thermal_relief=False,
    )
    ring = [(2.0, 2.0), (12.0, 2.0), (12.0, 12.0), (2.0, 12.0)]
    for i in range(4):
        board.create_track(ring[i], ring[(i + 1) % 4], width=0.4, layer=1, net_name="SIG")
    # Anchor ONLY the outer frame; inner 9x9 region is unanchored dead copper
    board.create_via(0.7, 0.7, diameter=0.6, drill_diameter=0.3, net_name="GND")

    clip_res = clip_pour(board, board.list_primitives(kind="pour")[0])
    assert len(clip_res.kept_faces) == 1
    assert len(clip_res.kept_faces[0].holes) == 1
    assert len(clip_res.removed_islands) == 1

    mfg = PCB_ManufactureData()
    for label, gtl in (
        ("standard", mfg.export_gerber_layer(board, PCB_LayerId.TOP_LAYER)),
        ("clipped", mfg.export_gerber_layer_clipped(board, PCB_LayerId.TOP_LAYER)),
    ):
        summary = parse_gerber(gtl, filename=f"{label}.GTL")
        assert summary.syntax_errors == [], f"{label}: {summary.syntax_errors}"
        assert summary.has_eof is True
        assert summary.final_polarity == "LPD"
        assert _eval_gerber_region_copper_at(gtl, 0.7, 0.7) is True, f"{label}: outer frame missing"
        assert _eval_gerber_region_copper_at(gtl, 7.0, 7.0) is False, f"{label}: trapped dead island survived!"


# ---------------------------------------------------------------------------
# 6. Real EasyEDA Pro Example Project (`示例工程_快速入门.eprj2`) CLI Verification
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not _EXAMPLE_EPRJ2.is_file(),
    reason="EasyEDA Pro example project 示例工程_快速入门.eprj2 not present on this host",
)
def test_cli_verify_mfg_on_real_example_eprj2() -> None:
    # Default min-aperture (0.08 mm) reports only the authentic 0.0508 mm silkscreen arc (DFM004),
    # with zero syntax errors and zero DFM007 (oversized GND pour is clipped inside GKO outline!).
    res_default = runner.invoke(app, ["verify-mfg", str(_EXAMPLE_EPRJ2), "--json"])
    assert res_default.exit_code != 0
    default_data = json.loads(res_default.stdout)
    assert default_data["passed"] is False
    codes = {iss["code"] for iss in default_data["issues"]}
    assert codes == {"DFM004"}

    # With --min-aperture 0.05, the entire exported fabrication package passes cleanly!
    res_ok = runner.invoke(
        app,
        ["verify-mfg", str(_EXAMPLE_EPRJ2), "--min-aperture", "0.05", "--json"],
    )
    assert res_ok.exit_code == 0, res_ok.output
    data = json.loads(res_ok.stdout)
    assert data["passed"] is True
    assert data["issues"] == []
    assert len(data["gerber_files"]) >= 9
    assert len(data["drill_files"]) >= 1
    assert data["bom_rows"] > 0
    assert data["cpl_rows"] > 0
    gto_entries = [g for g in data["gerber_files"] if g["filename"].endswith(".GTO")]
    assert len(gto_entries) == 1
    # Authentic Chinese silkscreen text in 示例工程_快速入门.eprj2 renders dense vector strokes
    assert gto_entries[0]["draw_count"] > 1000
    assert gto_entries[0]["syntax_errors"] == []
