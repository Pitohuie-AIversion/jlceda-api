"""Black-box acceptance and regression tests for the interactive HTML5 2D PCB viewer."""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError
from typer.testing import CliRunner

from jlceda import EdaAPI
from jlceda.cli import app
from jlceda.core.errors import ConflictError, ValidationError
from jlceda.core.geometry import Point2D
from jlceda.dmt.project import DMT_Project
from jlceda.lib.models import LIB_Footprint, LIB_FootprintPad, PadShape, PadType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.mcp_auth import enforce_workspace_sandbox, required_scope_for_tool
from jlceda.mcp_server import JlcEdaMcpServer
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.pcb.primitives import PCB_PrimitivePad, PCB_PrimitivePour
from jlceda.pcb.viewer import (
    BoardViewerOptions,
    BoardViewerSummary,
    build_board_viewer_data,
    export_board_viewer,
)

runner = CliRunner()

SAMPLE_DIR = Path(r"X:\Users\Administrator\Documents\LCEDA-Pro\example-projects")
QUICKSTART_EPRJ2 = SAMPLE_DIR / "示例工程_快速入门.eprj2"


def _parse_tool_json(result: dict[str, Any]) -> dict[str, Any]:
    return json.loads(result["content"][0]["text"])


def _extract_embedded_viewer_json(html_text: str) -> dict[str, Any]:
    match = re.search(
        r'<script\b[^>]*\bid=["\']jlceda-viewer-data["\'][^>]*>(.*?)</script>',
        html_text,
        re.IGNORECASE | re.DOTALL,
    )
    assert match is not None, "Missing embedded jlceda-viewer-data JSON script block"
    return json.loads(match.group(1))


def _extract_executable_scripts(html_text: str) -> list[str]:
    scripts: list[str] = []
    for match in re.finditer(r"<script\b([^>]*)>(.*?)</script>", html_text, re.IGNORECASE | re.DOTALL):
        attrs = match.group(1)
        body = match.group(2)
        if re.search(r'\btype\s*=\s*["\']application/json["\']', attrs, re.IGNORECASE):
            continue
        if body.strip():
            scripts.append(body)
    return scripts


def _assert_node_js_syntax_valid(html_text: str, tmp_path: Path, stem: str = "viewer") -> None:
    node_exe = shutil.which("node")
    if node_exe is None:
        pytest.skip("Node.js runtime not installed on host")
    scripts = _extract_executable_scripts(html_text)
    assert scripts, "Expected at least one executable <script> block in viewer HTML"
    for idx, script_body in enumerate(scripts):
        js_path = tmp_path / f"{stem}_{idx}.js"
        js_path.write_text(script_body, encoding="utf-8")
        proc = subprocess.run(
            [node_exe, "--check", str(js_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed for script #{idx}:\n{proc.stderr}"


def _assert_offline_html5_invariants(html_text: str) -> None:
    stripped = html_text.lstrip()
    assert stripped[:15].lower().startswith("<!doctype html>"), "Missing <!DOCTYPE html>"
    assert re.search(r'<meta\b[^>]*\bcharset\s*=\s*["\']?utf-8["\']?', html_text, re.IGNORECASE)
    assert re.search(r"<script\b[^>]*\bsrc\s*=", html_text, re.IGNORECASE) is None
    assert re.search(r"<link\b[^>]*\bhref\s*=", html_text, re.IGNORECASE) is None
    assert re.search(r"@import\b", html_text, re.IGNORECASE) is None
    # Strip embedded JSON payload before checking HTML/CSS/JS runtime asset URLs
    html_without_data = re.sub(
        r'<script\b[^>]*\bid=["\']jlceda-viewer-data["\'][^>]*>.*?</script>',
        "",
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert re.search(r"https?://", html_without_data, re.IGNORECASE) is None


def _build_complex_multilayer_board(copper_layers: int = 4) -> tuple[PCB_Document, LIB_LibrariesList]:
    reg = LIB_LibrariesList(include_standard_parts=True)
    board = PCB_Document(name=f"Complex{copper_layers}L", copper_layers=copper_layers)
    board.set_board_outline([(0, 0), (80, 0), (80, 60), (0, 60)], auto_close=True)

    # Custom mixed-shape footprint with rotated RECT, OVAL, square ROUND, non-square ROUND, POLYGON, THT, NPTH
    fp_mixed = LIB_Footprint(
        name="MIXED_TEST_FP",
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                layer=int(PCB_LayerId.TOP_LAYER),
                x=-4.0,
                y=0.0,
                width=1.6,
                height=0.8,
                rotation=45.0,
            ),
            LIB_FootprintPad(
                pad_number="2",
                shape=PadShape.OVAL,
                pad_type=PadType.SMD,
                layer=int(PCB_LayerId.TOP_LAYER),
                x=-1.5,
                y=0.0,
                width=2.0,
                height=1.0,
                rotation=30.0,
            ),
            LIB_FootprintPad(
                pad_number="3",
                shape=PadShape.ROUND,
                pad_type=PadType.SMD,
                layer=int(PCB_LayerId.TOP_LAYER),
                x=1.5,
                y=0.0,
                width=1.2,
                height=1.2,
                rotation=0.0,
            ),
            LIB_FootprintPad(
                pad_number="4",
                shape=PadShape.ROUND,
                pad_type=PadType.SMD,
                layer=int(PCB_LayerId.TOP_LAYER),
                x=4.0,
                y=0.0,
                width=1.8,
                height=0.9,
                rotation=15.0,
            ),
            LIB_FootprintPad(
                pad_number="5",
                shape=PadShape.POLYGON,
                pad_type=PadType.SMD,
                layer=int(PCB_LayerId.TOP_LAYER),
                x=6.5,
                y=0.0,
                width=1.4,
                height=1.0,
                rotation=60.0,
            ),
            LIB_FootprintPad(
                pad_number="6",
                shape=PadShape.ROUND,
                pad_type=PadType.THT,
                layer=int(PCB_LayerId.MULTI_LAYER),
                x=0.0,
                y=4.0,
                width=1.8,
                height=1.8,
                drill_diameter=0.9,
            ),
            LIB_FootprintPad(
                pad_number="7",
                shape=PadShape.ROUND,
                pad_type=PadType.NPTH,
                layer=int(PCB_LayerId.MULTI_LAYER),
                x=0.0,
                y=-4.0,
                width=1.5,
                height=1.5,
                drill_diameter=1.2,
            ),
        ],
    )
    reg.register_footprint(fp_mixed)
    u1 = board.place_component(
        "U1",
        fp_mixed,
        x=20.0,
        y=30.0,
        rotation=10.0,
        layer=int(PCB_LayerId.TOP_LAYER),
        value="MIXED_IC",
        lcsc_part="C123456",
    )
    u1.get_pad("1").net_name = "SIG_A"
    u1.get_pad("2").net_name = "SIG_B"
    u1.get_pad("6").net_name = "GND"

    # Bottom-side component (mirrored pads)
    fp_0603 = reg.get_footprint("0603_SMD")
    r_bot = board.place_component(
        "R_BOT",
        fp_0603,
        x=60.0,
        y=42.0,
        rotation=90.0,
        layer=int(PCB_LayerId.BOTTOM_LAYER),
        value="10k",
        lcsc_part="C25804",
    )
    r_bot.get_pad("1").net_name = "SIG_B"
    r_bot.get_pad("2").net_name = "GND"

    # Standalone SMD pad on TopLayer
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="TP1",
            shape=PadShape.RECT,
            pad_type=PadType.SMD,
            layer=int(PCB_LayerId.TOP_LAYER),
            x=10.0,
            y=10.0,
            width=1.5,
            height=1.5,
            net_name="UNROUTED_NET",
        )
    )
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="TP2",
            shape=PadShape.ROUND,
            pad_type=PadType.SMD,
            layer=int(PCB_LayerId.TOP_LAYER),
            x=70.0,
            y=10.0,
            width=1.5,
            height=1.5,
            net_name="UNROUTED_NET",
        )
    )

    # Copper tracks on Top, Bottom, and Inner layers (including thin 0.08mm trace to trigger DRC & DFM)
    board.create_track((16.0, 30.0), (16.0, 48.0), width=0.08, layer=int(PCB_LayerId.TOP_LAYER), net_name="SIG_A")
    board.create_track((16.0, 48.0), (32.0, 48.0), width=0.25, layer=int(PCB_LayerId.INNER_1), net_name="SIG_A")
    board.create_track((32.0, 48.0), (50.0, 48.0), width=0.25, layer=int(PCB_LayerId.INNER_2), net_name="GND")
    if copper_layers >= 6:
        board.create_track((32.0, 44.0), (50.0, 44.0), width=0.25, layer=int(PCB_LayerId.INNER_3), net_name="SIG_A")
        board.create_track((32.0, 40.0), (50.0, 40.0), width=0.25, layer=int(PCB_LayerId.INNER_4), net_name="GND")
    board.create_track((50.0, 42.0), (60.0, 42.0), width=0.25, layer=int(PCB_LayerId.BOTTOM_LAYER), net_name="GND")

    # Copper arc
    board.create_arc(
        center=(45.0, 20.0),
        radius=4.0,
        start_angle=0.0,
        end_angle=180.0,
        width=0.25,
        layer=int(PCB_LayerId.TOP_LAYER),
        net_name="SIG_A",
    )

    # Through via + Blind via (1 -> INNER_1) + Buried via (INNER_1 -> INNER_2)
    board.create_via(
        x=32.0,
        y=48.0,
        diameter=0.60,
        drill_diameter=0.30,
        net_name="SIG_A",
        start_layer=int(PCB_LayerId.TOP_LAYER),
        end_layer=int(PCB_LayerId.BOTTOM_LAYER),
    )
    board.create_via(
        x=36.0,
        y=48.0,
        diameter=0.50,
        drill_diameter=0.25,
        net_name="SIG_A",
        start_layer=int(PCB_LayerId.TOP_LAYER),
        end_layer=int(PCB_LayerId.INNER_1),
    )
    board.create_via(
        x=50.0,
        y=48.0,
        diameter=0.50,
        drill_diameter=0.25,
        net_name="GND",
        start_layer=int(PCB_LayerId.INNER_1),
        end_layer=int(PCB_LayerId.INNER_2),
    )

    # Standalone PTH and NPTH holes
    board.create_hole(x=5.0, y=55.0, diameter=3.2, plated=False)
    board.create_hole(x=75.0, y=55.0, diameter=1.6, plated=True)

    # Cutout, Keepout, and Solid region
    board.create_region(
        [(48.0, 12.0), (54.0, 12.0), (54.0, 18.0), (48.0, 18.0)],
        region_type="CUTOUT",
        layer=int(PCB_LayerId.BOARD_OUTLINE),
    )
    board.create_region(
        [(6.0, 20.0), (11.0, 20.0), (11.0, 25.0), (6.0, 25.0)],
        region_type="KEEPOUT",
        layer=int(PCB_LayerId.KEEPOUT),
    )
    board.create_region(
        [(65.0, 20.0), (72.0, 20.0), (72.0, 26.0), (65.0, 26.0)],
        region_type="SOLID",
        layer=int(PCB_LayerId.TOP_LAYER),
    )

    # Clipped GND pour on TopLayer enclosing U1's THT GND pad (thermal relief spokes)
    # and a cutout + foreign-net bar that splits off an isolated dead-copper island.
    board.create_track((36.0, 2.0), (36.0, 38.0), width=1.0, layer=int(PCB_LayerId.TOP_LAYER), net_name="VCC_BAR")
    board.create_pour(
        [(14.0, 26.0), (42.0, 26.0), (42.0, 38.0), (14.0, 38.0)],
        net_name="GND",
        layer=int(PCB_LayerId.TOP_LAYER),
        clearance_mm=0.3,
        thermal_relief=True,
    )

    # Inner layer GND pour
    board.create_pour(
        [(4.0, 4.0), (76.0, 4.0), (76.0, 56.0), (4.0, 56.0)],
        net_name="GND",
        layer=int(PCB_LayerId.INNER_2),
        clearance_mm=0.25,
        thermal_relief=False,
    )

    # Non-copper pour registered directly on TOP_SILK (must NOT be clipped or treated as copper island)
    board._register_primitive(
        PCB_PrimitivePour(
            layer=int(PCB_LayerId.TOP_SILK),
            points=[Point2D(x=62.0, y=50.0), Point2D(x=70.0, y=50.0), Point2D(x=70.0, y=54.0), Point2D(x=62.0, y=54.0)],
            net_name="SILK_ZONE",
            clearance_mm=0.2,
            thermal_relief=False,
        )
    )

    # CJK + ASCII vector silkscreen texts on Top & Bottom silkscreen
    board.create_text(
        text="嘉立创电源板 Power-V1",
        x=25.0,
        y=8.0,
        layer=int(PCB_LayerId.TOP_SILK),
        height=1.2,
        stroke_width=0.15,
    )
    board.create_text(
        text="BOT-REV2",
        x=55.0,
        y=8.0,
        layer=int(PCB_LayerId.BOTTOM_SILK),
        height=1.0,
        stroke_width=0.15,
        mirrored=True,
    )

    return board, reg


def _build_epro_project(
    workspace: Path,
    filename: str = "viewer_proj.epro",
    *,
    multi_board: bool = False,
) -> Path:
    api = EdaAPI(workspace_root=workspace)
    api.dmt_Project.create_project("ViewerSampleProj")
    sch = api.dmt_Project.create_schematic("MainSch")
    brd1 = api.dmt_Project.create_board("MainBoard", schematic_uuid=sch.uuid)
    api.bind_board(brd1.uuid)
    b1 = api.pcb_Document
    b1.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    fp = api.lib_LibrariesList.get_footprint("0603_SMD")
    r1 = b1.place_component("R1", fp, x=12.0, y=15.0, value="10k", lcsc_part="C25804")
    r2 = b1.place_component("R2", fp, x=26.0, y=15.0, value="10k", lcsc_part="C25804")
    r1.get_pad("1").net_name = "VCC"
    r1.get_pad("2").net_name = "SIG"
    r2.get_pad("1").net_name = "SIG"
    r2.get_pad("2").net_name = "GND"
    b1.create_track(r1.world_pad_position("2"), r2.world_pad_position("1"), width=0.25, layer=1, net_name="SIG")
    b1.create_text("电源 TEST", x=18.0, y=6.0, layer=int(PCB_LayerId.TOP_SILK), height=1.0, stroke_width=0.15)
    api.sync_active_to_project()

    if multi_board:
        brd2 = api.dmt_Project.create_board("AuxBoard", schematic_uuid=sch.uuid)
        api.bind_board(brd2.uuid)
        b2 = api.pcb_Document
        b2.set_board_outline([(0, 0), (25, 0), (25, 20), (0, 20)], auto_close=True)
        b2.place_component("R10", fp, x=12.0, y=10.0, value="1k", lcsc_part="C21190")
        api.sync_active_to_project()

    return api.dmt_Project.save_project(filename, overwrite=True)


# ---------------------------------------------------------------------------
# 1. DTO Strict Validation
# ---------------------------------------------------------------------------


def test_viewer_dto_strict_validation() -> None:
    opts = BoardViewerOptions()
    assert opts.title is None
    assert opts.output_path is None
    assert opts.include_clipped_pours is True
    assert opts.include_removed_islands is True
    assert opts.include_drc is True
    assert opts.include_dfm is True
    assert opts.fab_tier == "standard"
    assert opts.board_thickness_mm == pytest.approx(1.6)
    assert opts.solder_mask_expansion_mm == pytest.approx(0.0)
    assert opts.include_ratsnest is True
    assert opts.include_silkscreen_vectors is True
    assert opts.use_system_font is True
    assert opts.overwrite is False

    # Valid Path output_path
    opts_path = BoardViewerOptions(title="My Board", output_path=Path("out/board.html"), fab_tier="precision")
    assert opts_path.title == "My Board"
    assert opts_path.fab_tier == "precision"

    # Extra-forbid
    with pytest.raises(PydanticValidationError):
        BoardViewerOptions(unknown_flag=True)  # type: ignore[call-arg]

    # Assignment validation
    with pytest.raises((ValidationError, PydanticValidationError)):
        opts.board_thickness_mm = 0.0
    with pytest.raises((ValidationError, PydanticValidationError)):
        opts.title = "   "

    # Invalid scalar fields
    for bad_kwargs in (
        {"title": ""},
        {"title": "   "},
        {"output_path": ""},
        {"output_path": "   "},
        {"output_path": True},
        {"output_path": 123},
        {"board_thickness_mm": 0.0},
        {"board_thickness_mm": -1.6},
        {"solder_mask_expansion_mm": -0.01},
        {"fab_tier": "ultra"},
    ):
        with pytest.raises((ValidationError, PydanticValidationError)):
            BoardViewerOptions(**bad_kwargs)  # type: ignore[arg-type]

    summary = BoardViewerSummary(
        board_name="Board1",
        board_uuid="11111111-1111-4111-8111-111111111111",
        title="Board1 Viewer",
        copper_layers=2,
    )
    assert summary.bbox is None
    with pytest.raises(PydanticValidationError):
        BoardViewerSummary(
            board_name="Board1",
            board_uuid="11111111-1111-4111-8111-111111111111",
            title="Board1 Viewer",
            copper_layers=2,
            extra_field="nope",  # type: ignore[call-arg]
        )


# ---------------------------------------------------------------------------
# 2. Complex Multi-Layer Payload Extraction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("copper_layers", [4, 6])
def test_build_board_viewer_data_multilayer_primitives_pours_and_overlays(copper_layers: int) -> None:
    board, reg = _build_complex_multilayer_board(copper_layers=copper_layers)
    opts = BoardViewerOptions(solder_mask_expansion_mm=0.05, board_thickness_mm=1.2, fab_tier="precision")
    payload = build_board_viewer_data(board, opts, lib_registry=reg)

    # Pure JSON serializable with allow_nan=False
    serialized = json.dumps(payload, allow_nan=False)
    assert serialized

    assert payload["schema_version"] == "1.0"
    assert payload["board"]["copper_layers"] == copper_layers
    assert payload["board"]["bbox"] is not None
    assert len(payload["outline"]) >= 4

    # Stackup includes active copper layers + mask/silk/keepout with style metadata
    stackup_by_id = {layer["layer_id"]: layer for layer in payload["stackup"]}
    assert int(PCB_LayerId.TOP_LAYER) in stackup_by_id
    assert int(PCB_LayerId.BOTTOM_LAYER) in stackup_by_id
    assert int(PCB_LayerId.INNER_1) in stackup_by_id
    assert int(PCB_LayerId.INNER_2) in stackup_by_id
    if copper_layers == 6:
        assert int(PCB_LayerId.INNER_3) in stackup_by_id
        assert int(PCB_LayerId.INNER_4) in stackup_by_id
    for layer_entry in payload["stackup"]:
        assert {"default_color", "default_visible", "default_opacity"}.issubset(layer_entry.keys())

    # Regions: cutout, keepout, solid
    assert len(payload["cutouts"]) == 1
    assert len(payload["keepouts"]) == 1
    assert len(payload["regions"]) == 1
    assert payload["regions"][0]["region_type"] == "SOLID"

    # Pads: rotated SMD, OVAL, ROUND (square & non-square), POLYGON, THT, NPTH, bottom mirrored
    pads_by_key = {(p["designator"], p["pad_number"]): p for p in payload["pads"]}
    p_rect = pads_by_key[("U1", "1")]
    p_oval = pads_by_key[("U1", "2")]
    p_round_sq = pads_by_key[("U1", "3")]
    p_round_nsq = pads_by_key[("U1", "4")]
    p_poly = pads_by_key[("U1", "5")]
    p_tht = pads_by_key[("U1", "6")]
    p_npth = pads_by_key[("U1", "7")]
    p_bot = pads_by_key[("R_BOT", "1")]
    p_standalone = pads_by_key[(None, "TP1")]

    assert p_rect["has_paste"] is True
    assert p_rect["mask_expansion_mm"] == pytest.approx(0.05)
    assert p_oval["shape"] == "OVAL"
    assert len(p_oval["vertices"]) >= 4
    assert p_round_sq["shape"] == "ROUND"
    assert len(p_round_nsq["vertices"]) == 4
    assert len(p_poly["vertices"]) == 4
    assert p_tht["has_paste"] is False
    assert p_tht["mask_expansion_mm"] == pytest.approx(0.05)
    assert sorted(p_tht["layers"]) == sorted(board.layer_stack.active_copper_layer_ids())
    assert p_npth["has_paste"] is False
    assert p_npth["mask_expansion_mm"] == pytest.approx(0.0)
    assert p_npth["layers"] == []
    assert p_bot["layer"] == int(PCB_LayerId.BOTTOM_LAYER)
    assert p_bot["has_paste"] is True
    assert p_standalone["designator"] is None

    # Drills & Vias (through, blind, buried)
    assert len(payload["holes"]) == 2
    assert any(h["plated"] is True for h in payload["holes"])
    assert any(h["plated"] is False for h in payload["holes"])
    assert len(payload["vias"]) == 3
    through_via = next(v for v in payload["vias"] if v["start_layer"] == 1 and v["end_layer"] == 2)
    blind_via = next(v for v in payload["vias"] if v["start_layer"] == 1 and v["end_layer"] == 15)
    buried_via = next(v for v in payload["vias"] if v["start_layer"] == 15 and v["end_layer"] == 16)
    assert through_via["is_through"] is True
    assert blind_via["is_through"] is False
    assert blind_via["layers"] == [1, 15]
    assert buried_via["is_through"] is False
    assert buried_via["layers"] == [15, 16]

    # Clipped pours, thermal spokes, removed islands, and non-copper pour non-misclassification
    top_pour = next(p for p in payload["pours"] if p["layer"] == int(PCB_LayerId.TOP_LAYER))
    silk_pour = next(p for p in payload["pours"] if p["layer"] == int(PCB_LayerId.TOP_SILK))
    assert top_pour["clipped"] is True
    assert len(top_pour["kept_faces"]) >= 1
    assert any(len(f["holes"]) >= 1 for f in top_pour["kept_faces"])
    assert len(top_pour["removed_islands"]) >= 1
    assert any(sp["kept"] is True for sp in top_pour["thermal_spokes"])

    assert silk_pour["clipped"] is False
    assert len(silk_pour["kept_faces"]) == 1
    assert silk_pour["removed_islands"] == []
    assert silk_pour["thermal_spokes"] == []

    # Disabled islands / clipped pours toggles
    no_isl_payload = build_board_viewer_data(
        board, BoardViewerOptions(include_removed_islands=False), lib_registry=reg
    )
    assert no_isl_payload["summary"]["removed_island_count"] == 0
    for p in no_isl_payload["pours"]:
        assert p["removed_islands"] == []

    no_clip_payload = build_board_viewer_data(
        board, BoardViewerOptions(include_clipped_pours=False), lib_registry=reg
    )
    assert no_clip_payload["summary"]["removed_island_count"] == 0
    assert no_clip_payload["summary"]["thermal_spoke_count"] == 0
    for p in no_clip_payload["pours"]:
        assert p["clipped"] is False
        assert p["removed_islands"] == []

    # CJK + ASCII silkscreen vector polylines
    assert len(payload["texts"]) >= 4  # 2 explicit texts + U1, R_BOT designators
    cjk_text = next(t for t in payload["texts"] if "嘉立创" in t["text"])
    assert len(cjk_text["polylines"]) > 0
    bot_text = next(t for t in payload["texts"] if t["text"] == "BOT-REV2")
    assert bot_text["mirrored"] is True
    assert len(bot_text["polylines"]) > 0

    # Ratsnest airwires (UNROUTED_NET TP1 <-> TP2)
    assert any(w["net_name"] == "UNROUTED_NET" for w in payload["ratsnest"])
    no_rats = build_board_viewer_data(board, BoardViewerOptions(include_ratsnest=False), lib_registry=reg)
    assert no_rats["ratsnest"] == []

    # DRC & DFM issue normalization (layer_id: int | None, location: [x, y] | None)
    assert payload["drc"]["enabled"] is True
    assert payload["drc"]["error_count"] >= 1
    for v in payload["drc"]["violations"]:
        assert v["layer_id"] is None or isinstance(v["layer_id"], int)
        assert v["location"] is None or (isinstance(v["location"], list) and len(v["location"]) == 2)

    assert payload["dfm"]["enabled"] is True
    assert payload["dfm"]["error_count"] >= 1
    for issue in payload["dfm"]["issues"]:
        assert issue["layer_id"] is None or isinstance(issue["layer_id"], int)
        assert issue["location"] is None or (isinstance(issue["location"], list) and len(issue["location"]) == 2)
    # Top copper thin trace issue normalizes to TopLayer (1)
    assert any(issue["layer_id"] == int(PCB_LayerId.TOP_LAYER) for issue in payload["dfm"]["issues"])

    # Disable DRC/DFM flags
    no_checks = build_board_viewer_data(
        board, BoardViewerOptions(include_drc=False, include_dfm=False), lib_registry=reg
    )
    assert no_checks["drc"]["enabled"] is False
    assert no_checks["dfm"]["enabled"] is False
    assert no_checks["summary"]["drc_errors"] == 0
    assert no_checks["summary"]["dfm_errors"] == 0


def test_build_board_viewer_data_rejects_invalid_inputs() -> None:
    board = PCB_Document(name="Ok")
    with pytest.raises(ValidationError):
        build_board_viewer_data("not_a_board")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        build_board_viewer_data(board, options={"title": "x"})  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 3. Empty / Degenerate Zero-Span Board Resilience
# ---------------------------------------------------------------------------


def test_empty_and_degenerate_zero_span_boards(tmp_path: Path) -> None:
    empty_board = PCB_Document(name="EmptyBoard", copper_layers=2)
    empty_data = build_board_viewer_data(empty_board)
    assert json.dumps(empty_data, allow_nan=False)
    assert empty_data["board"]["bbox"] is None
    assert empty_data["summary"]["bbox"] is None
    assert any(v["rule_id"] == "DRC001" and v["location"] is None for v in empty_data["drc"]["violations"])
    empty_html, empty_summary = export_board_viewer(empty_board)
    assert empty_summary.bbox is None
    _assert_offline_html5_invariants(empty_html)
    _assert_node_js_syntax_valid(empty_html, tmp_path, stem="empty")

    # Zero-span degenerate board: single zero-length track at (10, 10) and no outline
    zero_board = PCB_Document(name="ZeroSpanBoard", copper_layers=2)
    zero_board.create_track((10.0, 10.0), (10.0, 10.0), width=0.25, layer=1, net_name="NET1")
    zero_data = build_board_viewer_data(zero_board)
    assert json.dumps(zero_data, allow_nan=False)
    assert zero_data["board"]["bbox"] is not None
    assert zero_data["board"]["bbox"]["min_x"] <= zero_data["board"]["bbox"]["max_x"]
    zero_html, _ = export_board_viewer(zero_board)
    _assert_offline_html5_invariants(zero_html)
    _assert_node_js_syntax_valid(zero_html, tmp_path, stem="zerospan")


# ---------------------------------------------------------------------------
# 4. Self-Contained Offline HTML5 Invariants & XSS Escaping + Node JS Check
# ---------------------------------------------------------------------------


def test_html_offline_invariants_xss_escaping_and_node_check(tmp_path: Path) -> None:
    xss_payload = "</script><img src=x onerror=alert(1)>"
    xss_payload_2 = "<!--<script>alert(2)</script>-->&'\""

    board = PCB_Document(name="XssBoard", copper_layers=2)
    board.set_board_outline([(0, 0), (30, 0), (30, 20), (0, 20)], auto_close=True)
    fp = LIB_Footprint(
        name=f"FP_{xss_payload}",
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
    )
    comp = board.place_component(
        designator=xss_payload,
        footprint=fp,
        x=15.0,
        y=10.0,
        value=xss_payload_2,
        lcsc_part="C1234",
    )
    comp.get_pad("1").net_name = f"NET_{xss_payload}"
    board.create_text(
        text=xss_payload,
        x=5.0,
        y=5.0,
        layer=int(PCB_LayerId.TOP_SILK),
        height=1.0,
        stroke_width=0.15,
    )

    out_html = tmp_path / "xss_safe.html"
    html_text, summary = export_board_viewer(
        board,
        BoardViewerOptions(title=xss_payload, output_path=out_html),
    )
    assert out_html.is_file()
    assert summary.output_path == str(out_html.resolve())
    assert summary.html_bytes == len(html_text.encode("utf-8"))

    _assert_offline_html5_invariants(html_text)
    _assert_node_js_syntax_valid(html_text, tmp_path, stem="xss")

    # Raw unescaped closing script tag + injection payload must NOT appear anywhere in HTML
    assert "</script><img" not in html_text
    assert "<img src=x onerror=alert(1)>" not in html_text
    assert "<!--<script>alert(2)</script>-->" not in html_text

    # Title in <title> must be HTML-escaped
    title_match = re.search(r"<title>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
    assert title_match is not None
    assert html_lib.unescape(title_match.group(1)) == xss_payload

    # Embedded JSON script must parse intact to the exact original adversarial strings
    embedded = _extract_embedded_viewer_json(html_text)
    assert embedded["title"] == xss_payload
    assert embedded["components"][0]["designator"] == xss_payload
    assert embedded["components"][0]["value"] == xss_payload_2
    assert any(t["text"] == xss_payload for t in embedded["texts"])


# ---------------------------------------------------------------------------
# 5. Output Path Validation, Facades, CLI (`jlceda view`), MCP & Real .eprj2
# ---------------------------------------------------------------------------


def test_export_board_viewer_path_guards_and_facades(tmp_path: Path) -> None:
    proj_path = _build_epro_project(tmp_path, "facade.epro")
    api = EdaAPI(workspace_root=tmp_path)
    api.load_project(proj_path)

    # EdaAPI.export_board_viewer
    html_api, sum_api = api.export_board_viewer(BoardViewerOptions(title="API Viewer"))
    assert sum_api.title == "API Viewer"
    assert sum_api.component_count == 2
    assert sum_api.html_bytes == len(html_api.encode("utf-8"))

    # PCB_ManufactureData.export_html_viewer
    out_mfg = tmp_path / "mfg_viewer.html"
    html_mfg, sum_mfg = PCB_ManufactureData().export_html_viewer(
        api.pcb_Document,
        options=BoardViewerOptions(output_path=out_mfg),
        lib_registry=api.lib_LibrariesList,
    )
    assert out_mfg.is_file()
    assert sum_mfg.output_path == str(out_mfg.resolve())
    assert html_mfg == out_mfg.read_text(encoding="utf-8")

    # Existing file without overwrite -> ConflictError (file preserved)
    out_mfg.write_text("KEEP_ME", encoding="utf-8")
    with pytest.raises(ConflictError):
        export_board_viewer(api.pcb_Document, BoardViewerOptions(output_path=out_mfg, overwrite=False))
    assert out_mfg.read_text(encoding="utf-8") == "KEEP_ME"

    # overwrite=True succeeds
    _, sum_ov = export_board_viewer(api.pcb_Document, BoardViewerOptions(output_path=out_mfg, overwrite=True))
    assert sum_ov.html_bytes > 100
    assert "<!doctype html>" in out_mfg.read_text(encoding="utf-8").lower()

    # Directory output_path -> ValidationError
    existing_dir = tmp_path / "dir_target"
    existing_dir.mkdir()
    with pytest.raises(ValidationError):
        export_board_viewer(api.pcb_Document, BoardViewerOptions(output_path=existing_dir, overwrite=True))

    # Symlink output_path -> ConflictError even with overwrite=True
    sym_target = tmp_path / "sym_target.html"
    sym_target.write_text("ORIG", encoding="utf-8")
    sym_link = tmp_path / "sym_link.html"
    try:
        os.symlink(sym_target, sym_link)
    except OSError:
        pytest.skip("File symlink creation not permitted on this host")
    with pytest.raises(ConflictError):
        export_board_viewer(api.pcb_Document, BoardViewerOptions(output_path=sym_link, overwrite=True))
    assert sym_target.read_text(encoding="utf-8") == "ORIG"


def test_cli_view_command_formats_flags_and_errors(tmp_path: Path) -> None:
    epro_path = _build_epro_project(tmp_path, "cli_single.epro")
    epro2_path = tmp_path / "cli_single.epro2"
    res_conv = runner.invoke(app, ["convert", str(epro_path), str(epro2_path), "--format", "epro2"])
    assert res_conv.exit_code == 0, res_conv.output

    # 1. Single-board .epro with --json and option toggles
    out_epro = tmp_path / "single_epro.html"
    res_epro = runner.invoke(
        app,
        [
            "view",
            str(epro_path),
            "--out",
            str(out_epro),
            "--title",
            "CLI Single View",
            "--no-drc",
            "--no-dfm",
            "--no-clipped-pours",
            "--no-islands",
            "--no-ratsnest",
            "--fab-tier",
            "precision",
            "--thickness",
            "1.2",
            "--solder-mask-expansion",
            "0.04",
            "--json",
        ],
    )
    assert res_epro.exit_code == 0, res_epro.output
    data_epro = json.loads(res_epro.stdout)
    assert data_epro["title"] == "CLI Single View"
    assert data_epro["component_count"] == 2
    assert out_epro.is_file()
    _assert_offline_html5_invariants(out_epro.read_text(encoding="utf-8"))
    _assert_node_js_syntax_valid(out_epro.read_text(encoding="utf-8"), tmp_path, stem="cli_epro")

    embedded = _extract_embedded_viewer_json(out_epro.read_text(encoding="utf-8"))
    assert embedded["drc"]["enabled"] is False
    assert embedded["dfm"]["enabled"] is False

    # 2. Overwrite protection & --overwrite
    out_epro.write_text("PRESERVE", encoding="utf-8")
    res_conflict = runner.invoke(app, ["view", str(epro_path), "--out", str(out_epro)])
    assert res_conflict.exit_code != 0
    assert out_epro.read_text(encoding="utf-8") == "PRESERVE"

    res_ov = runner.invoke(app, ["view", str(epro_path), "--out", str(out_epro), "--overwrite"])
    assert res_ov.exit_code == 0, res_ov.output
    assert "<!doctype html>" in out_epro.read_text(encoding="utf-8").lower()

    # 3. Native .epro2 project
    out_epro2 = tmp_path / "single_epro2.htm"
    res_epro2 = runner.invoke(app, ["view", str(epro2_path), "--out", str(out_epro2), "--json"])
    assert res_epro2.exit_code == 0, res_epro2.output
    assert json.loads(res_epro2.stdout)["component_count"] == 2
    assert out_epro2.is_file()

    # 4. Multi-board project requires --board
    multi_path = _build_epro_project(tmp_path, "cli_multi.epro", multi_board=True)
    res_no_board = runner.invoke(app, ["view", str(multi_path), "--out", str(tmp_path / "m_err.html")])
    assert res_no_board.exit_code != 0

    out_aux = tmp_path / "aux_board.html"
    res_aux = runner.invoke(
        app,
        ["view", str(multi_path), "--board", "AuxBoard", "--out", str(out_aux), "--json"],
    )
    assert res_aux.exit_code == 0, res_aux.output
    assert json.loads(res_aux.stdout)["board_name"] == "AuxBoard"

    # 5. Invalid suffix / directory / invalid tier / invalid thickness
    bad_dir = tmp_path / "cli_out_dir"
    bad_dir.mkdir()
    for bad_args in (
        ["view", str(epro_path), "--out", str(tmp_path / "bad.txt")],
        ["view", str(epro_path), "--out", str(bad_dir)],
        ["view", str(epro_path), "--out", str(tmp_path / "bad_tier.html"), "--fab-tier", "ultra"],
        ["view", str(epro_path), "--out", str(tmp_path / "bad_thick.html"), "--thickness", "0"],
        ["view", str(epro_path), "--out", str(tmp_path / "bad_sme.html"), "--solder-mask-expansion", "-0.1"],
    ):
        res_bad = runner.invoke(app, bad_args)
        assert res_bad.exit_code != 0


def test_mcp_export_viewer_e2e_conflicts_symlink_and_sandbox(tmp_path: Path) -> None:
    server = JlcEdaMcpServer()
    epro_path = _build_epro_project(tmp_path, "mcp_view.epro")
    out_html = tmp_path / "mcp_viewer.html"

    res = server.call_tool(
        "jlceda_export_viewer",
        {
            "project_path": str(epro_path),
            "output_path": str(out_html),
            "title": "MCP Viewer",
            "fab_tier": "precision",
            "board_thickness_mm": 1.2,
            "solder_mask_expansion_mm": 0.03,
        },
    )
    assert res["isError"] is False, res
    payload = _parse_tool_json(res)
    assert payload["ok"] is True
    assert payload["board"] == "MainBoard"
    assert Path(payload["output_path"]) == out_html.resolve()
    assert payload["summary"]["title"] == "MCP Viewer"
    assert out_html.is_file()
    _assert_offline_html5_invariants(out_html.read_text(encoding="utf-8"))

    # Conflict when overwrite=False
    out_html.write_text("KEEP", encoding="utf-8")
    res_conf = server.call_tool(
        "jlceda_export_viewer",
        {"project_path": str(epro_path), "output_path": str(out_html)},
    )
    assert res_conf["isError"] is True
    assert _parse_tool_json(res_conf)["code"] == "CONFLICT"
    assert out_html.read_text(encoding="utf-8") == "KEEP"

    # overwrite=True succeeds
    res_ov = server.call_tool(
        "jlceda_export_viewer",
        {"project_path": str(epro_path), "output_path": str(out_html), "overwrite": True},
    )
    assert res_ov["isError"] is False, res_ov
    assert "<!doctype html>" in out_html.read_text(encoding="utf-8").lower()

    # Invalid suffix & directory target -> VALIDATION_ERROR
    res_ext = server.call_tool(
        "jlceda_export_viewer",
        {"project_path": str(epro_path), "output_path": str(tmp_path / "wrong.txt")},
    )
    assert res_ext["isError"] is True
    assert _parse_tool_json(res_ext)["code"] == "VALIDATION_ERROR"

    dir_out = tmp_path / "mcp_dir_out"
    dir_out.mkdir()
    res_dir = server.call_tool(
        "jlceda_export_viewer",
        {"project_path": str(epro_path), "output_path": str(dir_out), "overwrite": True},
    )
    assert res_dir["isError"] is True
    assert _parse_tool_json(res_dir)["code"] == "VALIDATION_ERROR"

    # Scope & workspace sandbox enforcement
    assert required_scope_for_tool("jlceda_export_viewer", {}) == "mfg"
    ws_root = tmp_path / "sandbox_ws"
    ws_root.mkdir()
    with pytest.raises(ValidationError, match="workspace_root"):
        enforce_workspace_sandbox(
            ws_root,
            {"project_path": str(epro_path), "output_path": "../escape.html"},
        )

    # Symlink target rejected even with overwrite=True
    sym_target = tmp_path / "mcp_sym_target.html"
    sym_target.write_text("SAFE", encoding="utf-8")
    sym_link = tmp_path / "mcp_sym_link.html"
    try:
        os.symlink(sym_target, sym_link)
    except OSError:
        pytest.skip("File symlink creation not permitted on this host")
    res_sym = server.call_tool(
        "jlceda_export_viewer",
        {"project_path": str(epro_path), "output_path": str(sym_link), "overwrite": True},
    )
    assert res_sym["isError"] is True
    assert _parse_tool_json(res_sym)["code"] == "CONFLICT"
    assert sym_target.read_text(encoding="utf-8") == "SAFE"


@pytest.mark.skipif(
    not QUICKSTART_EPRJ2.is_file(),
    reason="Real EasyEDA Pro sample 示例工程_快速入门.eprj2 not present on host",
)
def test_real_quickstart_eprj2_viewer_rendering_without_sidecars(tmp_path: Path) -> None:
    local_copy = tmp_path / QUICKSTART_EPRJ2.name
    shutil.copy2(QUICKSTART_EPRJ2, local_copy)

    out_html = tmp_path / "quickstart_viewer.html"
    project = DMT_Project()
    try:
        info = project.open_project(local_copy)
        assert info.boards
        pcb_doc = PCB_Document.from_dict(info.boards[0].document_data)
    finally:
        project.close_project()

    html_text, summary = export_board_viewer(
        pcb_doc,
        BoardViewerOptions(output_path=out_html),
    )
    assert out_html.is_file()
    assert summary.component_count >= 30
    assert summary.silkscreen_text_count >= 1
    assert summary.clipped_face_count >= 1
    _assert_offline_html5_invariants(html_text)
    _assert_node_js_syntax_valid(html_text, tmp_path, stem="quickstart")

    # R2 invariant: zero -shm/-wal sidecars left in example-projects\
    assert not any(
        p.name.endswith(("-shm", "-wal")) for p in SAMPLE_DIR.iterdir()
    ), "Unexpected SQLite sidecar files in example-projects"
