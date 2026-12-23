"""Tests for RS-274X/Excellon DFM verifier, CJK vector silkscreen, clipped pours, and `verify-mfg` CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError as PydanticValidationError
from typer.testing import CliRunner

from jlceda import EdaAPI
from jlceda.cli import app
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb.dfm_verify import (
    DfmIssue,
    DfmRules,
    DfmVerifyReport,
    ExcellonParseSummary,
    GerberParseSummary,
    parse_excellon,
    parse_gerber,
    verify_manufacturing_dir,
)
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.manufacture import PCB_ManufactureData

runner = CliRunner()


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
