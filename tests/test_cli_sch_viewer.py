"""Integration tests for the schematic viewer: CLI, EdaAPI facade, bridge, manufacture data and MCP."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from jlceda import EdaAPI
from jlceda.catalog import get_interface_catalog, verify_manifest
from jlceda.cli import app
from jlceda.core.errors import NotFoundError, ValidationError
from jlceda.mcp_server import JlcEdaMcpServer
from jlceda.sch import (
    SchematicViewerOptions,
    SchematicViewerSummary,
    build_schematic_viewer_data,
    export_schematic_viewer,
)
from jlceda.sch.document import SCH_Document

DIST_LED = Path(__file__).resolve().parents[1] / "dist" / "v0.1.5" / "LED_Demo.epro2"


def _embedded(html_text: str) -> dict[str, Any]:
    match = re.search(
        r'<script\b[^>]*\bid="jlceda-viewer-data"[^>]*>(.*?)</script>', html_text, re.DOTALL
    )
    assert match is not None
    return json.loads(match.group(1))


def _build_two_page_project(workspace: Path) -> tuple[Path, EdaAPI]:
    api = EdaAPI(workspace_root=workspace)
    project = api.dmt_Project
    project.create_project("TwoPage")
    sch = project.create_schematic("Main")
    page2 = project.create_schematic_page(sch.uuid, "Second")
    lib = api.lib_LibrariesList
    resistor = lib.standard_part_for_value("R_0603", "1k")
    symbol = lib.get_symbol(resistor.symbol_uuid)
    api.bind_schematic(sch.pages[0].uuid)
    r1 = api.sch_Document.place_device(resistor, symbol, "R1", 0.0, 0.0, value="1k")
    api.sch_Document.create_wire([r1.world_pin_position("2"), (15.24, 0.0)])
    api.sch_Document.create_net_port("SIG", 15.24, 0.0)
    api.bind_schematic(page2.uuid)
    r2 = api.sch_Document.place_device(resistor, symbol, "R2", 0.0, 0.0, value="2k")
    api.sch_Document.create_wire([r2.world_pin_position("1"), (-15.24, 0.0)])
    api.sch_Document.create_net_port("SIG", -15.24, 0.0)
    api.sync_active_to_project()
    return project.save_project("two_page.epro"), api


def test_catalog_lists_new_viewer_interfaces() -> None:
    ids = {e.interface_id for e in get_interface_catalog()}
    assert "eda.EdaAPI.export_schematic_viewer" in ids
    assert "sch.SCH_ManufactureData.export_html_viewer" in ids
    report = verify_manifest(strict=True)
    assert report["verified_entries"] == len(ids)
    assert report["signature_mismatches"] == []


def test_eda_facade_manufacture_and_bridge_export(tmp_path: Path) -> None:
    project_path, _ = _build_two_page_project(tmp_path)
    api = EdaAPI(workspace_root=tmp_path)
    api.load_project(project_path)

    html_text, summary = api.export_schematic_viewer()
    assert isinstance(summary, SchematicViewerSummary)
    assert summary.project_name == "TwoPage"
    assert summary.page_count == 2 and summary.component_count == 2
    data = _embedded(html_text)
    sig = next(n for n in data["nets"] if n["name"] == "SIG")
    assert sig["cross_page"] is True and sig["pages"] == [0, 1]
    assert [p["designator"] for p in sig["pins"]] == ["R1", "R2"]

    out = tmp_path / "facade.html"
    _, summary2 = api.export_schematic_viewer(
        options=SchematicViewerOptions(title="Facade", include_erc=False), output_path=out
    )
    assert out.is_file() and summary2.title == "Facade" and summary2.erc_passed is None
    assert summary2.output_path == str(out.resolve())

    _, via_mfg = api.sch_ManufactureData.export_html_viewer(
        [api.sch_Document], options=None, lib_registry=api.lib_LibrariesList
    )
    assert via_mfg.page_count == 1

    # Bridge method: refuses to replace without overwrite, replaces with overwrite.
    def call(params: dict[str, Any]) -> dict[str, Any]:
        resp = api.sys_Bridge.dispatch(
            {"jsonrpc": "2.0", "id": 1, "method": "sch.export_html_viewer", "params": params}
        )
        assert resp is not None
        return resp

    first = call({"output_path": str(tmp_path / "bridge.html")})
    assert first["result"]["output_path"] == str((tmp_path / "bridge.html").resolve())
    second = call({"output_path": str(tmp_path / "bridge.html")})
    assert "error" in second and "already exists" in second["error"]["message"]
    again = call(
        {"output_path": str(tmp_path / "bridge.html"), "overwrite": True, "include_erc": False}
    )
    assert again["result"]["erc_passed"] is None

    # Unbound/no project: falls back to the active in-memory sheet.
    bare = EdaAPI(workspace_root=tmp_path)
    _, bare_summary = bare.export_schematic_viewer()
    assert bare_summary.page_count == 1 and bare_summary.component_count == 0


def test_cli_view_sch_formats_flags_and_errors(tmp_path: Path) -> None:
    project_path, _ = _build_two_page_project(tmp_path)
    runner = CliRunner()
    out = tmp_path / "cli_sch.html"

    res = runner.invoke(app, ["view-sch", str(project_path), "--out", str(out)])
    assert res.exit_code == 0, res.output
    assert out.is_file()
    assert "Exported HTML5 schematic viewer" in res.output

    # Existing output is protected unless --overwrite is passed.
    res_conflict = runner.invoke(app, ["view-sch", str(project_path), "--out", str(out), "--json"])
    assert res_conflict.exit_code == 1
    assert "CONFLICT" in res_conflict.output or "already exists" in res_conflict.output

    res_json = runner.invoke(
        app,
        [
            "view-sch", str(project_path), "--out", str(out), "--overwrite", "--json",
            "--no-erc", "--no-grid", "--no-pin-numbers", "--no-net-labels", "--title", "My Sch",
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    summary = json.loads(res_json.stdout)
    assert summary["title"] == "My Sch" and summary["erc_passed"] is None
    data = _embedded(out.read_text(encoding="utf-8"))
    assert data["options"] == {
        "include_erc": False, "include_net_labels": False,
        "include_pin_numbers": False, "include_grid": False,
    }

    res_page = runner.invoke(
        app, ["view-sch", str(project_path), "--out", str(out), "--overwrite", "--page", "nope"]
    )
    assert res_page.exit_code == 1 and "NOT_FOUND" in res_page.output

    for bad_out in (tmp_path / "bad.txt", tmp_path):
        res_bad = runner.invoke(app, ["view-sch", str(project_path), "--out", str(bad_out)])
        assert res_bad.exit_code == 1
    assert not (tmp_path / "bad.txt").exists()

    missing = runner.invoke(app, ["view-sch", str(tmp_path / "missing.epro"), "--out", str(tmp_path / "m.html")])
    assert missing.exit_code == 1


@pytest.mark.skipif(not DIST_LED.is_file(), reason="dist/v0.1.5/LED_Demo.epro2 not present")
def test_cli_view_sch_native_epro2(tmp_path: Path) -> None:
    out = tmp_path / "native_sch.htm"
    res = CliRunner().invoke(app, ["view-sch", str(DIST_LED), "--out", str(out), "--json"])
    assert res.exit_code == 0, res.output
    summary = json.loads(res.stdout)
    assert summary["component_count"] == 2 and summary["erc_passed"] is True
    assert out.is_file()


def test_mcp_tool_export_sch_viewer_options_overwrite_and_errors(tmp_path: Path) -> None:
    project_path, _ = _build_two_page_project(tmp_path)
    server = JlcEdaMcpServer()
    tools = {t["name"]: t for t in server.list_tools()}
    out = tmp_path / "mcp_sch.html"
    res = server.call_tool(
        "jlceda_export_sch_viewer",
        {
            "project_path": str(project_path),
            "output_path": str(out),
            "title": "MCP Sch",
            "include_erc": False,
            "include_grid": False,
        },
    )
    assert res["isError"] is False, res
    payload = json.loads(res["content"][0]["text"])
    assert payload["ok"] is True and payload["project"] == "TwoPage"
    assert payload["summary"]["page_count"] == 2
    assert payload["summary"]["title"] == "MCP Sch" and payload["summary"]["erc_passed"] is None
    assert _embedded(out.read_text(encoding="utf-8"))["options"]["include_grid"] is False
    assert tools["jlceda_export_sch_viewer"]["inputSchema"]["required"] == ["project_path", "output_path"]

    conflict = server.call_tool(
        "jlceda_export_sch_viewer",
        {"project_path": str(project_path), "output_path": str(out)},
    )
    assert conflict["isError"] is True and json.loads(conflict["content"][0]["text"])["code"] == "CONFLICT"
    replaced = server.call_tool(
        "jlceda_export_sch_viewer",
        {"project_path": str(project_path), "output_path": str(out), "overwrite": True},
    )
    assert replaced["isError"] is False
    bad_suffix = server.call_tool(
        "jlceda_export_sch_viewer",
        {"project_path": str(project_path), "output_path": str(tmp_path / "x.txt")},
    )
    assert bad_suffix["isError"] is True
    assert json.loads(bad_suffix["content"][0]["text"])["code"] == "VALIDATION_ERROR"
    bad_page = server.call_tool(
        "jlceda_export_sch_viewer",
        {"project_path": str(project_path), "output_path": str(tmp_path / "p.html"), "page": "zzz"},
    )
    assert bad_page["isError"] is True
    assert json.loads(bad_page["content"][0]["text"])["code"] == "NOT_FOUND"
    schema_bad = server.call_tool(
        "jlceda_export_sch_viewer",
        {"project_path": str(project_path), "output_path": str(tmp_path / "q.html"), "include_erc": "yes"},
    )
    assert schema_bad["isError"] is True


def test_page_selection_by_name_and_uuid() -> None:
    a = SCH_Document(name="Alpha", sheet_number=1)
    b = SCH_Document(name="Beta", sheet_number=2)
    assert build_schematic_viewer_data(
        [a, b], options=SchematicViewerOptions(page_uuid="Beta")
    )["initial_page"] == 1
    assert build_schematic_viewer_data(
        [a, b], options=SchematicViewerOptions(page_uuid=a.doc_uuid)
    )["initial_page"] == 0
    with pytest.raises(NotFoundError):
        build_schematic_viewer_data([a, b], options=SchematicViewerOptions(page_uuid="Gamma"))
    with pytest.raises(ValidationError):
        export_schematic_viewer([a], "out.txt")
