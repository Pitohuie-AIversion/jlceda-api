"""Tests for M3 wiring: EdaAPI, PCB_ManufactureData, CLI (verify-mfg/review-mfg/export-step), and MCP."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import jlceda.pcb as pcb_pkg
from jlceda import EdaAPI
from jlceda._mcp_tools import tool_definitions
from jlceda.cli import app
from jlceda.core.errors import ValidationError
from jlceda.core.geometry import BBox, Point2D
from jlceda.lib.models import LIB_Footprint, LIB_FootprintPad, PadShape, PadType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.lib.templates import build_footprint_from_template
from jlceda.mcp_server import JlcEdaMcpServer
from jlceda.pcb.dfm_deep import DeepDfmRules, FabCapabilityProfile, PrototypeReviewReport
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.pcb.step_export import StepExportOptions, inspect_step_summary, validate_step_text

runner = CliRunner()


def _parse_tool_json(result: dict[str, Any]) -> dict[str, Any]:
    return json.loads(result["content"][0]["text"])


def _build_clean_project(
    workspace: Path,
    filename: str = "clean_proto.epro",
    *,
    with_courtyard_collision: bool = False,
    thin_trace: bool = False,
    with_cutout_and_hole: bool = True,
) -> Path:
    api = EdaAPI(workspace_root=workspace)
    api.dmt_Project.create_project("ProtoReviewProj")
    sch = api.dmt_Project.create_schematic("MainSch")
    brd = api.dmt_Project.create_board("MainBoard", schematic_uuid=sch.uuid)

    api.bind_board(brd.uuid)
    board = api.pcb_Document
    board.set_board_outline([(0, 0), (50, 0), (50, 40), (0, 40)], auto_close=True)

    fp_0603 = api.lib_LibrariesList.get_footprint("0603_SMD")
    fp_qfn = build_footprint_from_template("QFN-24")
    api.lib_LibrariesList.register_footprint(fp_qfn)

    if with_courtyard_collision:
        fp_wide_a = LIB_Footprint(
            name="WIDE_CY_A",
            pads=[
                LIB_FootprintPad(
                    pad_number="1",
                    shape=PadShape.RECT,
                    pad_type=PadType.SMD,
                    layer=1,
                    x=0.0,
                    y=0.0,
                    width=1.0,
                    height=1.0,
                )
            ],
            courtyard=BBox(min_x=-4.0, min_y=-4.0, max_x=4.0, max_y=4.0),
        )
        fp_wide_b = LIB_Footprint(
            name="WIDE_CY_B",
            pads=[
                LIB_FootprintPad(
                    pad_number="1",
                    shape=PadShape.RECT,
                    pad_type=PadType.SMD,
                    layer=1,
                    x=0.0,
                    y=0.0,
                    width=1.0,
                    height=1.0,
                )
            ],
            courtyard=BBox(min_x=-4.0, min_y=-4.0, max_x=4.0, max_y=4.0),
        )
        api.lib_LibrariesList.register_footprint(fp_wide_a)
        api.lib_LibrariesList.register_footprint(fp_wide_b)
        u1 = board.place_component("U1", fp_wide_a, x=15.0, y=20.0, value="IC1", lcsc_part="C25804")
        u2 = board.place_component("U2", fp_wide_b, x=20.0, y=20.0, value="IC2", lcsc_part="C25804")
        u1.get_pad("1").net_name = "VCC"
        u2.get_pad("1").net_name = "VCC"
        board.create_track(
            u1.world_pad_position("1"),
            u2.world_pad_position("1"),
            width=0.25,
            layer=int(PCB_LayerId.TOP_LAYER),
            net_name="VCC",
        )
    else:
        r1 = board.place_component(
            "R1", fp_0603, x=12.0, y=20.0, value="10k", lcsc_part="C25804"
        )
        r2 = board.place_component(
            "R2", fp_0603, x=24.0, y=20.0, value="10k", lcsc_part="C25804"
        )
        u1 = board.place_component(
            "U1", fp_qfn, x=36.0, y=20.0, value="MCU", lcsc_part="C529309"
        )
        r1.get_pad("1").net_name = "VCC"
        r1.get_pad("2").net_name = "SIG"
        r2.get_pad("1").net_name = "SIG"
        r2.get_pad("2").net_name = "GND"
        u1.get_pad("1").net_name = "GND"

        trace_w = 0.08 if thin_trace else 0.25
        board.create_track(
            r1.world_pad_position("2"),
            r2.world_pad_position("1"),
            width=trace_w,
            layer=int(PCB_LayerId.TOP_LAYER),
            net_name="SIG",
        )
        u1_p1 = u1.world_pad_position("1")
        board.create_track(
            r2.world_pad_position("2"),
            (24.0, 26.0),
            width=0.25,
            layer=int(PCB_LayerId.TOP_LAYER),
            net_name="GND",
        )
        board.create_track(
            (24.0, 26.0),
            (30.0, 26.0),
            width=0.25,
            layer=int(PCB_LayerId.TOP_LAYER),
            net_name="GND",
        )
        board.create_track(
            (30.0, 26.0),
            (30.0, u1_p1.y),
            width=0.25,
            layer=int(PCB_LayerId.TOP_LAYER),
            net_name="GND",
        )
        board.create_track(
            (30.0, u1_p1.y),
            u1_p1,
            width=0.25,
            layer=int(PCB_LayerId.TOP_LAYER),
            net_name="GND",
        )
        # Fiducials for dense fine-pitch SMD check (DFM209)
        for idx, (fx, fy) in enumerate([(4.0, 4.0), (46.0, 4.0), (4.0, 36.0)], start=1):
            board.create_pad(
                pcb_pkg.PCB_PrimitivePad(
                    pad_number=f"FID{idx}",
                    shape=PadShape.ROUND,
                    pad_type=PadType.SMD,
                    layer=int(PCB_LayerId.TOP_LAYER),
                    x=fx,
                    y=fy,
                    width=1.0,
                    height=1.0,
                )
            )

    if with_cutout_and_hole:
        board.create_hole(x=6.0, y=10.0, diameter=2.0, plated=False)
        board.create_region(
            [(14.0, 5.0), (20.0, 5.0), (20.0, 9.0), (14.0, 9.0)],
            region_type="CUTOUT",
            layer=int(PCB_LayerId.BOARD_OUTLINE),
        )

    api.sync_active_to_project()
    return api.dmt_Project.save_project(filename, overwrite=True)


# ---------------------------------------------------------------------------
# 1. Package Exports, Solder Mask Expansion, PCB_ManufactureData & EdaAPI
# ---------------------------------------------------------------------------


def test_pcb_init_exports_r1_and_r2_symbols() -> None:
    expected = (
        "dfm_deep",
        "FabTier",
        "FabCapabilityProfile",
        "DeepDfmRules",
        "DeepDfmIssue",
        "GerberGeometryLayer",
        "DrillLayerAnalysis",
        "PrototypeReviewSummary",
        "PrototypeReviewReport",
        "extract_gerber_geometry",
        "review_manufacturing_bundle",
        "review_board_dfm",
        "PCB_DfmReviewer",
        "format_prototype_review_markdown",
        "step_profiles",
        "Component3DPart",
        "Component3DModel",
        "GullWingLeadSpec",
        "STEP_COLOR_PALETTE",
        "resolve_component_3d_model",
        "inspect_step_summary",
    )
    for name in expected:
        assert hasattr(pcb_pkg, name), f"Missing jlceda.pcb.{name}"
        assert name in pcb_pkg.__all__, f"Missing {name} in jlceda.pcb.__all__"


def test_solder_mask_expansion_and_manufacture_wrappers(tmp_path: Path) -> None:
    reg = LIB_LibrariesList()
    fp = reg.get_footprint("0603_SMD")
    board = PCB_Document(name="MaskExpBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (30, 0), (30, 20), (0, 20)], auto_close=True)
    r1 = board.place_component("R1", fp, x=10.0, y=10.0, value="10k", lcsc_part="C25804")
    r1.get_pad("1").net_name = "VCC"
    r1.get_pad("2").net_name = "GND"

    mfg = PCB_ManufactureData()
    gts_default = mfg.export_gerber_layer(board, PCB_LayerId.TOP_SOLDER_MASK)
    gts_zero = mfg.export_gerber_layer(
        board, PCB_LayerId.TOP_SOLDER_MASK, solder_mask_expansion_mm=0.0
    )
    assert gts_default == gts_zero

    gts_exp = mfg.export_gerber_layer(
        board, PCB_LayerId.TOP_SOLDER_MASK, solder_mask_expansion_mm=0.05
    )
    assert gts_exp != gts_default
    # 0603_SMD pad is 0.8000 x 0.9000 -> +0.1000 mm = 0.9000 x 1.0000
    assert "R,0.8000X0.9000" in gts_default
    assert "R,0.9000X1.0000" in gts_exp
    # Top copper must remain unchanged
    assert mfg.export_gerber_layer(
        board, PCB_LayerId.TOP_LAYER, solder_mask_expansion_mm=0.05
    ) == mfg.export_gerber_layer(board, PCB_LayerId.TOP_LAYER)

    with pytest.raises(ValidationError):
        mfg.export_gerber_layer(board, PCB_LayerId.TOP_SOLDER_MASK, solder_mask_expansion_mm=-0.01)

    step_text, step_rep = mfg.export_step(
        board, StepExportOptions(detail_level="detailed")
    )
    assert validate_step_text(step_text).valid is True
    assert step_rep.detail_level == "detailed"
    assert step_rep.component_count == 1
    assert step_rep.component_solids >= 3

    rev = mfg.review_prototype(board, output_dir=tmp_path / "mfg_out", lib_registry=reg)
    assert isinstance(rev, PrototypeReviewReport)
    assert rev.passed is True


def test_eda_api_prototype_review_step_and_bridge(tmp_path: Path) -> None:
    proj_path = _build_clean_project(tmp_path, "eda_api.epro")
    api = EdaAPI(workspace_root=tmp_path)
    api.load_project(proj_path)

    step_text, step_rep = api.export_board_step(StepExportOptions(detail_level="detailed"))
    assert validate_step_text(step_text).valid is True
    assert step_rep.cutout_count == 1
    assert step_rep.hole_count >= 1
    assert step_rep.styled_solids == step_rep.solid_count

    review = api.review_prototype_manufacturing(solder_mask_expansion_mm=0.03)
    assert review.passed is True
    assert review.summary.component_count == 3

    rpc_resp = api.sys_Bridge.dispatch(
        {"jsonrpc": "2.0", "id": 1, "method": "pcb.review_prototype"}
    )
    assert rpc_resp is not None and "result" in rpc_resp
    assert rpc_resp["result"]["passed"] is True


# ---------------------------------------------------------------------------
# 2. CLI: verify-mfg --deep, review-mfg, export-step --detail
# ---------------------------------------------------------------------------


def test_cli_verify_mfg_deep_review_mfg_and_export_step(tmp_path: Path) -> None:
    clean_epro = _build_clean_project(tmp_path, "clean_cli.epro")
    thin_epro = _build_clean_project(tmp_path, "thin_cli.epro", thin_trace=True)
    cy_epro = _build_clean_project(tmp_path, "cy_cli.epro", with_courtyard_collision=True)

    # 1. verify-mfg without --deep preserves legacy output & rejects --report-md/--report-json
    res_legacy = runner.invoke(app, ["verify-mfg", str(clean_epro), "--json"])
    assert res_legacy.exit_code == 0, res_legacy.output
    assert "gerber_files" in json.loads(res_legacy.stdout)

    res_bad_rep = runner.invoke(
        app,
        ["verify-mfg", str(clean_epro), "--report-md", str(tmp_path / "bad.md")],
    )
    assert res_bad_rep.exit_code != 0

    # 2. verify-mfg --deep with report outputs & overwrite protection
    rep_md = tmp_path / "verify_deep.md"
    rep_json = tmp_path / "verify_deep.json"
    res_deep = runner.invoke(
        app,
        [
            "verify-mfg",
            str(clean_epro),
            "--deep",
            "--fab-tier",
            "precision",
            "--thickness",
            "1.2",
            "--solder-mask-expansion",
            "0.04",
            "--report-md",
            str(rep_md),
            "--report-json",
            str(rep_json),
            "--json",
        ],
    )
    assert res_deep.exit_code == 0, res_deep.output
    deep_data = json.loads(res_deep.stdout)
    assert deep_data["passed"] is True
    assert deep_data["profile_name"] == "jlcpcb_precision"
    assert deep_data["summary"]["board_thickness_mm"] == pytest.approx(1.2)
    assert rep_md.is_file() and "Prototype Manufacturing Review" in rep_md.read_text(encoding="utf-8")
    assert rep_json.is_file() and json.loads(rep_json.read_text(encoding="utf-8"))["passed"] is True

    # Without --overwrite, reusing rep_md fails
    res_conflict = runner.invoke(
        app,
        ["verify-mfg", str(clean_epro), "--deep", "--report-md", str(rep_md)],
    )
    assert res_conflict.exit_code != 0

    # With --overwrite, succeeds
    res_overwrite = runner.invoke(
        app,
        ["verify-mfg", str(clean_epro), "--deep", "--report-md", str(rep_md), "--overwrite"],
    )
    assert res_overwrite.exit_code == 0, res_overwrite.output

    # 3. review-mfg on project archive (clean vs thin trace vs courtyard collision)
    rev_md = tmp_path / "review.md"
    res_rev_ok = runner.invoke(
        app,
        ["review-mfg", str(clean_epro), "--report-md", str(rev_md), "--json"],
    )
    assert res_rev_ok.exit_code == 0, res_rev_ok.output
    assert json.loads(res_rev_ok.stdout)["passed"] is True
    assert rev_md.is_file()

    # Thin 0.08 mm trace fails standard (0.127) AND precision (0.09), but passes with --min-trace-width 0.08
    thin_md = tmp_path / "thin_fail.md"
    res_thin_fail = runner.invoke(
        app,
        ["review-mfg", str(thin_epro), "--report-md", str(thin_md), "--json"],
    )
    assert res_thin_fail.exit_code != 0
    thin_payload = json.loads(res_thin_fail.stdout)
    assert thin_payload["passed"] is False
    assert any(i["code"] in ("DFM201", "DFM103") for i in thin_payload["issues"])
    # Report file still written on failure for diagnostics
    assert thin_md.is_file()

    # Courtyard collision detected via forwarded lib_reg
    res_cy = runner.invoke(app, ["review-mfg", str(cy_epro), "--json"])
    assert res_cy.exit_code != 0
    cy_payload = json.loads(res_cy.stdout)
    assert any(i["code"] == "DFM206" for i in cy_payload["issues"])

    # review-mfg on manufacturing directory
    mfg_dir = tmp_path / "mfg_dir"
    res_exp = runner.invoke(app, ["export-mfg", str(clean_epro), "--out", str(mfg_dir)])
    assert res_exp.exit_code == 0, res_exp.output
    res_rev_dir = runner.invoke(app, ["review-mfg", str(mfg_dir), "--json"])
    assert res_rev_dir.exit_code == 0, res_rev_dir.output
    assert json.loads(res_rev_dir.stdout)["passed"] is True

    # 4. export-step --detail detailed vs --no-include-holes --no-include-colors
    step_std = tmp_path / "std.step"
    res_std = runner.invoke(
        app, ["export-step", str(clean_epro), "--out", str(step_std), "--json"]
    )
    assert res_std.exit_code == 0, res_std.output
    std_meta = json.loads(res_std.stdout)
    assert std_meta["detail_level"] == "standard"
    assert std_meta["solid_count"] == 4  # substrate + R1, R2, U1

    step_det = tmp_path / "det.step"
    res_det = runner.invoke(
        app,
        [
            "export-step",
            str(clean_epro),
            "--out",
            str(step_det),
            "--detail",
            "detailed",
            "--json",
        ],
    )
    assert res_det.exit_code == 0, res_det.output
    det_meta = json.loads(res_det.stdout)
    assert det_meta["detail_level"] == "detailed"
    assert det_meta["component_count"] == 3
    assert det_meta["solid_count"] > 4
    assert det_meta["cutout_count"] == 1
    assert det_meta["hole_count"] >= 1
    assert det_meta["styled_solids"] == det_meta["solid_count"]
    det_text = step_det.read_text(encoding="utf-8")
    assert validate_step_text(det_text).valid is True
    det_sum = inspect_step_summary(det_text)
    assert det_sum["face_bound_count"] >= 2
    assert det_sum["styled_item_count"] == det_meta["solid_count"]

    step_plain = tmp_path / "det_plain.step"
    res_plain = runner.invoke(
        app,
        [
            "export-step",
            str(clean_epro),
            "--out",
            str(step_plain),
            "--detail",
            "detailed",
            "--no-include-holes",
            "--no-include-colors",
            "--json",
        ],
    )
    assert res_plain.exit_code == 0, res_plain.output
    plain_meta = json.loads(res_plain.stdout)
    assert plain_meta["cutout_count"] == 0
    assert plain_meta["hole_count"] == 0
    assert plain_meta["styled_solids"] == 0


# ---------------------------------------------------------------------------
# 3. MCP Tools: jlceda_export_and_verify_mfg & jlceda_export_step
# ---------------------------------------------------------------------------


def test_mcp_mfg_deep_report_overwrite_and_step_detailed(tmp_path: Path) -> None:
    server = JlcEdaMcpServer()
    assert len(server.list_tools()) == len(tool_definitions()) == 19

    clean_epro = _build_clean_project(tmp_path, "mcp_clean.epro")
    cy_epro = _build_clean_project(tmp_path, "mcp_cy.epro", with_courtyard_collision=True)

    # 1. Backward-compatible deep=False
    mfg_dir = tmp_path / "mcp_mfg"
    res_basic = server.call_tool(
        "jlceda_export_and_verify_mfg",
        {"project_path": str(clean_epro), "output_dir": str(mfg_dir)},
    )
    assert res_basic["isError"] is False, res_basic
    basic_data = _parse_tool_json(res_basic)
    assert set(basic_data.keys()) == {"output_dir", "exported_files", "dfm"}
    assert basic_data["dfm"]["passed"] is True

    # report_path without deep=True -> VALIDATION_ERROR
    res_no_deep = server.call_tool(
        "jlceda_export_and_verify_mfg",
        {
            "output_dir": str(mfg_dir),
            "verify_only": True,
            "report_path": str(tmp_path / "bad.md"),
        },
    )
    assert res_no_deep["isError"] is True
    assert _parse_tool_json(res_no_deep)["code"] == "VALIDATION_ERROR"

    # Bad extension on report_path -> VALIDATION_ERROR
    res_bad_ext = server.call_tool(
        "jlceda_export_and_verify_mfg",
        {
            "output_dir": str(mfg_dir),
            "verify_only": True,
            "deep": True,
            "report_path": str(tmp_path / "bad.txt"),
        },
    )
    assert res_bad_ext["isError"] is True
    assert _parse_tool_json(res_bad_ext)["code"] == "VALIDATION_ERROR"

    # 2. deep=True with verify_only=True & report_path (.md)
    rpt_md = tmp_path / "mcp_review.md"
    res_verify_deep = server.call_tool(
        "jlceda_export_and_verify_mfg",
        {
            "output_dir": str(mfg_dir),
            "verify_only": True,
            "deep": True,
            "fab_tier": "precision",
            "board_thickness_mm": 1.2,
            "report_path": str(rpt_md),
        },
    )
    assert res_verify_deep["isError"] is False, res_verify_deep
    vd_data = _parse_tool_json(res_verify_deep)
    assert vd_data["dfm"]["passed"] is True
    assert vd_data["prototype_review"]["passed"] is True
    assert vd_data["prototype_review"]["profile_name"] == "jlcpcb_precision"
    assert rpt_md.is_file()
    assert Path(vd_data["report_path"]) == rpt_md.resolve()

    # Even with verify_only=True, existing report_path without overwrite=True MUST raise CONFLICT
    res_rpt_conflict = server.call_tool(
        "jlceda_export_and_verify_mfg",
        {
            "output_dir": str(mfg_dir),
            "verify_only": True,
            "deep": True,
            "report_path": str(rpt_md),
        },
    )
    assert res_rpt_conflict["isError"] is True
    assert _parse_tool_json(res_rpt_conflict)["code"] == "CONFLICT"

    # With overwrite=True it replaces cleanly
    rpt_json = tmp_path / "mcp_review.json"
    res_deep_json = server.call_tool(
        "jlceda_export_and_verify_mfg",
        {
            "project_path": str(clean_epro),
            "output_dir": str(mfg_dir),
            "overwrite": True,
            "deep": True,
            "solder_mask_expansion_mm": 0.05,
            "report_path": str(rpt_json),
        },
    )
    assert res_deep_json["isError"] is False, res_deep_json
    dj_data = _parse_tool_json(res_deep_json)
    assert dj_data["prototype_review"]["passed"] is True
    assert rpt_json.is_file() and json.loads(rpt_json.read_text(encoding="utf-8"))["passed"] is True

    # Courtyard collision via forwarded lib_reg in MCP deep mode
    res_cy = server.call_tool(
        "jlceda_export_and_verify_mfg",
        {
            "project_path": str(cy_epro),
            "output_dir": str(tmp_path / "mcp_cy_mfg"),
            "deep": True,
        },
    )
    assert res_cy["isError"] is False, res_cy
    cy_data = _parse_tool_json(res_cy)
    assert cy_data["prototype_review"]["passed"] is False
    assert any(i["code"] == "DFM206" for i in cy_data["prototype_review"]["issues"])

    # 3. jlceda_export_step with detail_level="detailed" & geometry_summary
    step_path = tmp_path / "mcp_det.step"
    res_step = server.call_tool(
        "jlceda_export_step",
        {
            "project_path": str(clean_epro),
            "output_path": str(step_path),
            "detail_level": "detailed",
            "include_holes": True,
            "include_colors": True,
            "default_component_height_mm": 1.5,
        },
    )
    assert res_step["isError"] is False, res_step
    step_data = _parse_tool_json(res_step)
    assert step_data["validation"]["valid"] is True
    assert step_data["export"]["detail_level"] == "detailed"
    assert step_data["geometry_summary"]["face_bound_count"] >= 2
    assert step_data["geometry_summary"]["styled_item_count"] == step_data["export"]["solid_count"]


def test_rotated_pad_after_clean_pour_emits_end_pour_and_triggers_dfm107(tmp_path: Path) -> None:
    """Regression for Bug 3: G04 END_POUR* prevents rotated pad G36/G37 from being marked as pour."""
    from jlceda.pcb.dfm_deep import review_manufacturing_bundle

    board = PCB_Document(name="RotBefore", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    board.create_pad(
        pcb_pkg.PCB_PrimitivePad(
            pad_number="RP1",
            shape=PadShape.RECT,
            pad_type=PadType.SMD,
            layer=int(PCB_LayerId.TOP_LAYER),
            x=10.0,
            y=22.0,
            width=1.6,
            height=0.8,
            rotation=45.0,
            net_name="SIG2",
        )
    )
    board.create_track((10.0, 22.0), (16.0, 22.0), width=0.25, layer=1, net_name="SIG2")
    board.create_pour(
        [(2.0, 5.0), (26.0, 5.0), (26.0, 11.0), (2.0, 11.0)],
        net_name="GND",
        layer=int(PCB_LayerId.TOP_LAYER),
        clearance_mm=0.3,
        thermal_relief=False,
    )
    board.create_via(6.0, 8.0, diameter=0.60, drill_diameter=0.30, net_name="GND")

    mfg_dir = tmp_path / "rot_before_mfg"
    PCB_ManufactureData().export_all(board, mfg_dir)
    gtl_text = (mfg_dir / "Gerber_TopLayer.GTL").read_text(encoding="utf-8")
    assert "G04 END_POUR*" in gtl_text

    # Clean export passes DFM107
    clean_rep = review_manufacturing_bundle(mfg_dir)
    assert not any(i.code == "DFM107" for i in clean_rep.issues)

    # Strip the rotated pad's G36*...G37* opening from GTS and verify DFM107 ERROR fires
    gts_path = mfg_dir / "Gerber_TopSolderMaskLayer.GTS"
    gts_lines = gts_path.read_text(encoding="utf-8").splitlines()
    stripped_gts: list[str] = []
    skip_region = False
    for line in gts_lines:
        if line.strip() == "G36*":
            skip_region = True
            continue
        if skip_region:
            if line.strip() == "G37*":
                skip_region = False
            continue
        stripped_gts.append(line)
    gts_path.write_text("\n".join(stripped_gts) + "\n", encoding="utf-8")

    missing_mask_rep = review_manufacturing_bundle(mfg_dir)
    dfm107 = [i for i in missing_mask_rep.issues if i.code == "DFM107"]
    assert len(dfm107) == 1
    assert dfm107[0].severity == "ERROR"
    assert dfm107[0].location is not None
    assert dfm107[0].location.x == pytest.approx(10.0, abs=0.05)
    assert dfm107[0].location.y == pytest.approx(22.0, abs=0.05)
