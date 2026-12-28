"""Protocol, tool and end-to-end checks for the MCP stdio server."""

from __future__ import annotations

import io
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from jlceda import EdaAPI
from jlceda._mcp_tools import tool_definitions
from jlceda.catalog import INTERFACE_CATALOG
from jlceda.core.geometry import distance_point_to_point
from jlceda.mcp_server import JlcEdaMcpServer, SCH_GRID_MM, SCH_STUB_LEN_MM, _classify_net_flag_type
from jlceda.sch.primitives import SCH_PrimitiveComponent, SCH_PrimitiveNetFlag, SCH_PrimitiveWire
from tests.live_stub import LiveDesktopStub


def _parse_tool_json(result: dict[str, Any]) -> dict[str, Any]:
    assert "content" in result and len(result["content"]) == 1
    assert result["content"][0]["type"] == "text"
    return json.loads(result["content"][0]["text"])


# ---------------------------------------------------------------------------
# MCP Protocol & Framing
# ---------------------------------------------------------------------------


def test_mcp_protocol_handshake_resources_and_errors() -> None:
    server = JlcEdaMcpServer()

    # Protocol negotiation (2025-03-26 & fallback)
    init_2025 = server.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
    )
    assert init_2025 is not None
    assert init_2025["result"]["protocolVersion"] == "2025-03-26"
    assert init_2025["result"]["serverInfo"]["name"] == "jlceda-mcp"

    init_old = server.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2020-01-01"}}
    )
    assert init_old is not None
    assert init_old["result"]["protocolVersion"] == "2025-11-25"

    # Notification returns None
    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    # Ping
    assert server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "ping"}) == {
        "jsonrpc": "2.0",
        "id": 3,
        "result": {},
    }

    # Tools list: all tool definitions have valid schemas
    tools_resp = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
    assert tools_resp is not None
    tools = tools_resp["result"]["tools"]
    assert len(tools) == len(tool_definitions()) == 21
    tool_names = {t["name"] for t in tools}
    assert {
        "jlceda_fetch_lcsc_part",
        "jlceda_fetch_lcsc_footprint",
        "jlceda_export_viewer",
        "jlceda_export_sch_viewer",
    }.issubset(tool_names)
    for tool in tools:
        assert tool["name"].startswith("jlceda_")
        assert tool["inputSchema"]["type"] == "object"
        Draft202012Validator.check_schema(tool["inputSchema"])

    # Resources list & read
    res_list = server.handle_message({"jsonrpc": "2.0", "id": 5, "method": "resources/list"})
    assert res_list is not None
    uris = [r["uri"] for r in res_list["result"]["resources"]]
    assert set(uris) == {"jlceda://catalog", "jlceda://status"}

    cat_read = server.handle_message(
        {"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": "jlceda://catalog"}}
    )
    assert cat_read is not None
    catalog_data = json.loads(cat_read["result"]["contents"][0]["text"])
    assert len(catalog_data) == len(INTERFACE_CATALOG) == 217

    stat_read = server.handle_message(
        {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "jlceda://status"}}
    )
    assert stat_read is not None
    status_data = json.loads(stat_read["result"]["contents"][0]["text"])
    assert status_data["manifest_ok"] is True
    assert status_data["verified_entries"] == len(INTERFACE_CATALOG) == 217

    # Unknown resource -> -32002
    bad_res = server.handle_message(
        {"jsonrpc": "2.0", "id": 8, "method": "resources/read", "params": {"uri": "jlceda://nope"}}
    )
    assert bad_res is not None
    assert bad_res["error"]["code"] == -32002

    # Unknown method -> -32601
    bad_method = server.handle_message({"jsonrpc": "2.0", "id": 9, "method": "nope/method"})
    assert bad_method is not None
    assert bad_method["error"]["code"] == -32601

    # Invalid request -> -32600
    bad_req = server.handle_message({"hello": "world"})
    assert bad_req is not None
    assert bad_req["error"]["code"] == -32600

    # Unknown tools use a protocol error, unlike a known tool with invalid inputs.
    unk_tool = server.handle_message(
        {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "jlceda_missing"}}
    )
    assert unk_tool is not None
    assert unk_tool["error"]["code"] == -32602


def test_mcp_stdio_ndjson_and_content_length_framing() -> None:
    server = JlcEdaMcpServer()

    # NDJSON framing
    ndjson_in = io.BytesIO(
        b"{bad json\n"
        + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
        + b"\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8")
        + b"\n"
    )
    ndjson_out = io.BytesIO()
    server.run_stdio(stdin=ndjson_in, stdout=ndjson_out)
    lines = [ln for ln in ndjson_out.getvalue().decode("utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2
    assert json.loads(lines[0])["error"]["code"] == -32700
    assert json.loads(lines[1])["result"] == {}

    # Content-Length framing
    body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode("utf-8")
    framed_in = io.BytesIO(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    framed_out = io.BytesIO()
    server.run_stdio(stdin=framed_in, stdout=framed_out)
    raw = framed_out.getvalue()
    assert raw.startswith(b"Content-Length: ")
    hdr, payload = raw.split(b"\r\n\r\n", 1)
    expected_len = int(hdr.split(b":", 1)[1].strip())
    assert len(payload) == expected_len
    assert json.loads(payload.decode("utf-8"))["result"] == {}


# ---------------------------------------------------------------------------
# Full Tool E2E Workflow
# ---------------------------------------------------------------------------


def test_mcp_all_tools_end_to_end(tmp_path: Path) -> None:
    server = JlcEdaMcpServer()

    # Catalog, manifest, parts
    cat = server.call_tool("jlceda_catalog", {"domain": "pcb", "limit": 10})
    assert cat["isError"] is False
    assert _parse_tool_json(cat)["returned"] == 10

    man = server.call_tool("jlceda_verify_manifest", {"strict": True})
    assert man["isError"] is False
    assert _parse_tool_json(man)["ok"] is True

    parts = server.call_tool("jlceda_search_parts", {"query": "R_0603"})
    assert parts["isError"] is False
    assert _parse_tool_json(parts)["count"] >= 1

    # Create full routed 2-part LED/resistor board
    proj_path = tmp_path / "led_demo.epro"
    created = server.call_tool(
        "jlceda_create_project",
        {
            "output_path": str(proj_path),
            "name": "McpLedDemo",
            "board_width_mm": 40.0,
            "board_height_mm": 30.0,
            "components": [
                {"designator": "R1", "part": "R_0603", "value": "1k"},
                {"designator": "D1", "part": "LED_0603"},
            ],
            "connections": [
                {"net": "VCC_3V3", "pins": [["R1", "1"]]},
                {"net": "LED_A", "pins": [["R1", "2"], ["D1", "1"]]},
                {"net": "GND", "pins": [["D1", "2"]]},
            ],
            "auto_place": True,
            "auto_route": True,
        },
    )
    assert created["isError"] is False, created
    created_data = _parse_tool_json(created)
    assert proj_path.is_file()
    assert created_data["erc_errors"] == 0
    assert created_data["remaining_airwires"] == 0
    assert created_data["drc_passed"] is True

    # Inspect, ERC, DRC
    insp = server.call_tool("jlceda_inspect_project", {"project_path": str(proj_path)})
    assert insp["isError"] is False
    assert _parse_tool_json(insp)["name"] == "McpLedDemo"

    erc = server.call_tool("jlceda_run_erc", {"project_path": str(proj_path)})
    assert erc["isError"] is False
    assert _parse_tool_json(erc)["passed"] is True

    drc = server.call_tool("jlceda_run_drc", {"project_path": str(proj_path)})
    assert drc["isError"] is False
    assert _parse_tool_json(drc)["passed"] is True

    # SPICE export
    spice_path = tmp_path / "led.sp"
    spice_res = server.call_tool(
        "jlceda_export_spice",
        {
            "project_path": str(proj_path),
            "ground_mode": "star_tie",
            "analyses": [".OP"],
            "output_path": str(spice_path),
        },
    )
    assert spice_res["isError"] is False
    assert spice_path.is_file()
    assert ".OP" in _parse_tool_json(spice_res)["spice"]

    # Convert to native V3 .epro2
    epro2_path = tmp_path / "led_native.epro2"
    conv = server.call_tool(
        "jlceda_convert_project",
        {"src_path": str(proj_path), "dst_path": str(epro2_path), "target_format": "epro2"},
    )
    assert conv["isError"] is False
    assert epro2_path.is_file()

    # Autoroute tool
    routed_path = tmp_path / "led_routed.epro"
    ar = server.call_tool(
        "jlceda_autoroute",
        {"project_path": str(proj_path), "output_path": str(routed_path)},
    )
    assert ar["isError"] is False
    assert routed_path.is_file()

    # Length tuning measurement tool
    lt = server.call_tool(
        "jlceda_length_tuning",
        {"project_path": str(proj_path), "measure_nets": ["LED_A"]},
    )
    assert lt["isError"] is False
    assert "LED_A" in _parse_tool_json(lt)["measured"]

    # Panelize tool
    panel_path = tmp_path / "led_panel.epro"
    pan = server.call_tool(
        "jlceda_panelize",
        {
            "project_path": str(proj_path),
            "output_path": str(panel_path),
            "rows": 2,
            "cols": 2,
            "mode": "vcut",
        },
    )
    assert pan["isError"] is False
    assert _parse_tool_json(pan)["panel"]["board_count"] == 4

    # Export and verify manufacturing bundle
    mfg_dir = tmp_path / "mfg_out"
    mfg = server.call_tool(
        "jlceda_export_and_verify_mfg",
        {"project_path": str(proj_path), "output_dir": str(mfg_dir)},
    )
    assert mfg["isError"] is False
    assert _parse_tool_json(mfg)["dfm"]["passed"] is True

    # STEP export
    step_path = tmp_path / "led.step"
    step_res = server.call_tool(
        "jlceda_export_step",
        {"project_path": str(proj_path), "output_path": str(step_path)},
    )
    assert step_res["isError"] is False
    assert _parse_tool_json(step_res)["validation"]["valid"] is True

    # HTML5 PCB Viewer export
    viewer_path = tmp_path / "led_viewer.html"
    view_res = server.call_tool(
        "jlceda_export_viewer",
        {"project_path": str(proj_path), "output_path": str(viewer_path)},
    )
    assert view_res["isError"] is False, view_res
    view_data = _parse_tool_json(view_res)
    assert view_data["ok"] is True
    assert view_data["summary"]["component_count"] == 2
    assert viewer_path.is_file()

    # HTML5 schematic viewer export
    sch_viewer_path = tmp_path / "led_sch_viewer.html"
    sch_view_res = server.call_tool(
        "jlceda_export_sch_viewer",
        {"project_path": str(proj_path), "output_path": str(sch_viewer_path)},
    )
    assert sch_view_res["isError"] is False, sch_view_res
    sch_view_data = _parse_tool_json(sch_view_res)
    assert sch_view_data["ok"] is True
    assert sch_view_data["summary"]["component_count"] == 2
    assert sch_view_data["summary"]["page_count"] >= 1
    assert sch_view_data["output_path"] == str(sch_viewer_path.resolve())
    assert sch_viewer_path.is_file()
    assert "jlceda-viewer-data" in sch_viewer_path.read_text(encoding="utf-8")

    # BOM quote
    quote_csv = tmp_path / "quote.csv"
    quote = server.call_tool(
        "jlceda_quote_bom",
        {"project_path": str(proj_path), "boards_qty": 10, "output_csv": str(quote_csv)},
    )
    assert quote["isError"] is False
    assert quote_csv.is_file()
    assert _parse_tool_json(quote)["quote"]["priced_lines"] == 2
    # The base R_0603 is 10k. The requested 1k resistor needs its own part.
    for csv_file in (quote_csv, mfg_dir / "BOM.csv"):
        text = csv_file.read_text(encoding="utf-8")
        assert "C21190" in text and "C25804" not in text

    # Read-only DFM verification is allowed even though the directory is populated.
    verify = server.call_tool("jlceda_export_and_verify_mfg", {"output_dir": str(mfg_dir), "verify_only": True})
    assert _parse_tool_json(verify)["dfm"]["passed"] is True

    with LiveDesktopStub(token="local-test") as desktop:
        live = JlcEdaMcpServer(bridge_url=desktop.url, token=desktop.token)

        def action(name: str, **kwargs: Any) -> dict[str, Any]:
            result = live.call_tool("jlceda_live_desktop", {"action": name, **kwargs})
            assert not result["isError"], result
            return _parse_tool_json(result)

        assert action("health")["ok"]
        assert action("ping")["has_eda"]
        assert action("project_info")["project"]["name"] == desktop.project_name
        assert action("current_doc")["document"]
        assert action("selected", domain="pcb")["ids"] == []
        action("toast", message="hi")
        assert "hi" in desktop.toasts
        sync = action("sync_project", project_path=str(proj_path))
        assert sync["mode"] == "upsert"
        assert sync["boards_synced"] == sync["schematic_pages_synced"] == 1
        assert action("run_drc", domain="pcb")["passed"]
        assert action("run_drc", domain="sch")["passed"]
        export = action("export", export_kind="gerber", output_path=str(tmp_path / "live.zip"))
        assert Path(export["saved_path"]).stat().st_size == export["size"]


# ---------------------------------------------------------------------------
# Subprocess Smoke Tests
# ---------------------------------------------------------------------------


def test_mcp_cli_and_module_stdio_subprocess() -> None:
    # Module stdio NDJSON session — zero stdout pollution
    payload = (
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        + "\n"
        + json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "jlceda_verify_manifest", "arguments": {"strict": True}},
            }
        )
        + "\n"
    )
    proc = subprocess.run(
        [sys.executable, "-m", "jlceda.mcp_server"],
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert not proc.stderr, proc.stderr
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(lines) == 3
    r_init, r_list, r_call = (json.loads(ln) for ln in lines)
    assert r_init["result"]["protocolVersion"] == "2025-03-26"
    assert len(r_list["result"]["tools"]) == len(tool_definitions()) == 21
    assert r_call["result"]["isError"] is False
    assert json.loads(r_call["result"]["content"][0]["text"])["ok"] is True

    # CLI `jlceda mcp --list-tools`
    p_cli = subprocess.run(
        ["jlceda", "mcp", "--list-tools"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert p_cli.returncode == 0, p_cli.stderr
    assert len(json.loads(p_cli.stdout)) == len(tool_definitions()) == 21


def test_modern_discovery_and_version_errors() -> None:
    server = JlcEdaMcpServer()
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
    request = {"jsonrpc": "2.0", "method": "server/discover", "id": "req", "params": {"_meta": meta}}
    result = server.handle_message(request)["result"]
    assert result["resultType"] == "complete"
    assert result["supportedVersions"][0] == "2026-07-28"
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "jlceda-mcp"
    for method in ("tools/list", "resources/list", "resources/templates/list"):
        result = server.handle_message({**request, "method": method})["result"]
        assert result["resultType"] == "complete"
        assert (result["cacheScope"], result["ttlMs"]) == ("private", 0)
    meta["io.modelcontextprotocol/protocolVersion"] = "2099-01-01"
    error = server.handle_message(request)["error"]
    assert error["code"] == -32022 and error["data"]["requested"] == "2099-01-01"
    for bad_id in (None, True, [], 1.5):
        assert server.handle_message({**request, "id": bad_id})["error"]["code"] == -32600


def test_config_does_not_disclose_credentials_or_allow_tool_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JLCEDA_BRIDGE_TOKEN", "bridge-test-secret")
    server = JlcEdaMcpServer(bridge_url="http://127.0.0.1:9876")
    config = server.client_config()
    entry = config["mcpServers"]["jlceda"]
    assert entry["command"] == sys.executable
    assert entry["args"] == ["-m", "jlceda.mcp_server", "--bridge-url", "http://127.0.0.1:9876"]
    assert "bridge-test-secret" not in json.dumps([config, server.read_resource("jlceda://status")])
    result = server.call_tool("jlceda_live_desktop", {"action": "health", "bridge_url": "http://localhost:1"})
    assert result["isError"] and _parse_tool_json(result)["code"] == "VALIDATION_ERROR"
    with pytest.raises(ValueError):
        JlcEdaMcpServer(bridge_url="http://name:password@localhost:1234")


@pytest.mark.parametrize("args", [
    {"board_width_mm": -10},
    {"overwrite": "false"},
    {"components": [{"designator": "R1", "part": "R_0603", "layer": 15}]},
    {"components": [{"designator": "R1", "part": "R_0603", "extra": 1}]},
    {"connections": [{"net": "VCC", "pins": [["R1"]]}]},
    {"connections": [{"net": net, "pins": [["R1", "1"]]} for net in ["GND", "VCC"]]},
    {"target_format": "epro2"},
])
def test_invalid_create_does_not_write(args: dict[str, Any], tmp_path: Path) -> None:
    path = tmp_path / "bad.epro"
    requested = {
        "name": "Bad",
        "components": [{"designator": "R1", "part": "R_0603"}],
        "output_path": str(path),
        **args,
    }
    result = JlcEdaMcpServer().call_tool("jlceda_create_project", requested)
    assert result["isError"] and _parse_tool_json(result)["code"] == "VALIDATION_ERROR"
    assert not path.exists()


def test_fixed_position_native_output_and_conflicts(tmp_path: Path) -> None:
    server = JlcEdaMcpServer()
    project = tmp_path / "含空格 工程.epro"
    args = {
        "name": "定位",
        "components": [
            {"designator": "R1", "part": "R_0603", "x": 10, "y": 14, "rotation": 90, "layer": 2},
            {"designator": "R2", "part": "R_0603"},
        ],
        "copper_layers": 4,
        "auto_route": False,
        "output_path": str(project),
    }
    project.write_bytes(b"existing")
    result = server.call_tool("jlceda_create_project", args)
    assert result["isError"] and _parse_tool_json(result)["code"] == "CONFLICT"
    assert project.read_bytes() == b"existing"
    created = server.call_tool("jlceda_create_project", {**args, "overwrite": True})
    assert not created["isError"], created
    assert _parse_tool_json(created)["auto_place"]["components_locked"] == 1
    api = EdaAPI(workspace_root=tmp_path)
    api.load_project(project)
    components = {c.designator: c for c in api.pcb_Document.list_primitives("component")}
    r1 = components["R1"]
    assert (r1.x, r1.y, r1.layer, r1.rotation, r1.locked) == (10, 14, 2, 90, False)
    assert api.pcb_Document.copper_layers == 4
    native = tmp_path / "native.epro2"
    created = server.call_tool("jlceda_create_project", {**args, "output_path": str(native)})
    assert _parse_tool_json(created)["format"] == "native_epro2"
    v2 = tmp_path / "native.epro"
    converted = server.call_tool("jlceda_convert_project", {
        "src_path": str(project), "dst_path": str(v2), "target_format": "epro"
    })
    assert not converted["isError"]
    for path in (project, native, v2):
        report = server.call_tool("jlceda_inspect_project", {"project_path": str(path)})
        cli = subprocess.check_output(["jlceda", "inspect", str(path), "--json"], timeout=30)
        assert _parse_tool_json(report) == json.loads(cli)
    for name, field, dest in (
        ("jlceda_export_spice", "output_path", project),
        ("jlceda_export_step", "output_path", project),
        ("jlceda_export_viewer", "output_path", tmp_path / "existing_viewer.html"),
        ("jlceda_export_sch_viewer", "output_path", tmp_path / "existing_viewer.html"),
        ("jlceda_quote_bom", "output_csv", project),
        ("jlceda_export_and_verify_mfg", "output_dir", tmp_path),
    ):
        if dest.name == "existing_viewer.html":
            dest.write_text("existing", encoding="utf-8")
        result = server.call_tool(name, {"project_path": str(project), field: str(dest)})
        assert result["isError"] is True and _parse_tool_json(result)["code"] == "CONFLICT"


def test_unmatched_passive_does_not_inherit_default_price(tmp_path: Path) -> None:
    server = JlcEdaMcpServer()
    project = str(tmp_path / "passives.epro")
    result = server.call_tool("jlceda_create_project", {
        "name": "PassiveValues", "output_path": project, "auto_route": False,
        "components": [
            {"designator": "R1", "part": "R_0603", "value": "47k"},
            {"designator": "R2", "part": "R_0603"},
            {"designator": "R3", "part": "R_0603", "value": "1KΩ"},
        ],
    })
    assert _parse_tool_json(result)["unassigned_lcsc_parts"] == ["R1"]
    quote = _parse_tool_json(server.call_tool("jlceda_quote_bom", {"project_path": project}))["quote"]
    assert (quote["priced_lines"], quote["unpriced_lines"]) == (2, 1)
    api = EdaAPI(workspace_root=tmp_path)
    api.load_project(project)
    parts = {c.designator: c.lcsc_part for c in api.pcb_Document.list_primitives("component")}
    assert parts == {"R1": None, "R2": "C25804", "R3": "C21190"}


# ---------------------------------------------------------------------------
# Milestone M1b: jlceda_define_part, Schematic Grid/Stubs, Fine-Pitch & Live
# ---------------------------------------------------------------------------


def test_define_part_templates_custom_pads_overwrite_and_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_json = tmp_path / "custom_parts.json"
    server = JlcEdaMcpServer(custom_parts_path=custom_json)

    # 1. QFN-24 with exposed_pad=True and EP pin
    qfn_pins = [
        {
            "number": str(i),
            "name": "VCC" if i == 1 else f"IO{i}",
            "electrical_type": "POWER_IN" if i == 1 else "PASSIVE",
            "side": "left" if i <= 12 else "right",
        }
        for i in range(1, 25)
    ] + [{"number": "EP", "name": "GND", "electrical_type": "POWER_IN", "side": "bottom"}]
    res_qfn = server.call_tool(
        "jlceda_define_part",
        {
            "name": "MY_MCU_QFN24",
            "designator_prefix": "U",
            "classification": "IC",
            "value": "STM32G030K8",
            "lcsc_part": "C529309",
            "mpn": "STM32G030K8T6",
            "manufacturer": "STMicroelectronics",
            "pins": qfn_pins,
            "footprint_template": "QFN-24",
            "exposed_pad": True,
        },
    )
    assert res_qfn["isError"] is False, res_qfn
    qfn_data = _parse_tool_json(res_qfn)
    assert qfn_data["footprint_template"] == "QFN-24"
    assert qfn_data["exposed_pad"] is True
    assert qfn_data["pin_count"] == 25
    assert qfn_data["pad_count"] == 25
    assert "EP" in qfn_data["pads"]
    assert qfn_data["pin_map"]["EP"] == "EP"
    assert custom_json.is_file()

    # Duplicate without overwrite -> CONFLICT
    dup_res = server.call_tool(
        "jlceda_define_part",
        {
            "name": "MY_MCU_QFN24",
            "pins": qfn_pins,
            "footprint_template": "QFN-24",
            "exposed_pad": True,
        },
    )
    assert dup_res["isError"] is True
    assert _parse_tool_json(dup_res)["code"] == "CONFLICT"

    # Overwrite=True succeeds
    ov_res = server.call_tool(
        "jlceda_define_part",
        {
            "name": "MY_MCU_QFN24",
            "value": "STM32G030K8_REV2",
            "pins": qfn_pins,
            "footprint_template": "QFN-24",
            "exposed_pad": True,
            "overwrite": True,
        },
    )
    assert ov_res["isError"] is False, ov_res

    # 2. LQFP-48 & SOIC-8 templates
    lqfp_pins = [
        {"number": str(i), "name": f"P{i}", "side": ["left", "bottom", "right", "top"][(i - 1) // 12]}
        for i in range(1, 49)
    ]
    res_lqfp = server.call_tool(
        "jlceda_define_part",
        {
            "name": "MY_LQFP48_IC",
            "pins": lqfp_pins,
            "footprint_template": "lqfp48",
        },
    )
    assert res_lqfp["isError"] is False, res_lqfp
    assert _parse_tool_json(res_lqfp)["footprint_template"] == "LQFP-48"

    soic_pins = [{"number": str(i), "name": f"PIN{i}"} for i in range(1, 9)]
    res_soic = server.call_tool(
        "jlceda_define_part",
        {
            "name": "MY_SOIC8_AMP",
            "pins": soic_pins,
            "footprint_template": "SOIC-8",
        },
    )
    assert res_soic["isError"] is False, res_soic
    assert _parse_tool_json(res_soic)["pad_count"] == 8

    # 3. custom_pads
    res_custom = server.call_tool(
        "jlceda_define_part",
        {
            "name": "CUSTOM_2P_SHUNT",
            "designator_prefix": "R",
            "classification": "RESISTOR",
            "pins": [{"number": "1", "name": "A"}, {"number": "2", "name": "B"}],
            "custom_pads": [
                {"pad_number": "P1", "x": -2.0, "y": 0.0, "width": 1.5, "height": 2.0},
                {"pad_number": "P2", "x": 2.0, "y": 0.0, "width": 1.5, "height": 2.0},
            ],
            "pin_map": {"1": "P1", "2": "P2"},
        },
    )
    assert res_custom["isError"] is False, res_custom
    assert _parse_tool_json(res_custom)["pin_map"] == {"1": "P1", "2": "P2"}

    # Mutually exclusive footprint_template & custom_pads
    bad_both = server.call_tool(
        "jlceda_define_part",
        {
            "name": "BAD_BOTH",
            "pins": [{"number": "1"}],
            "footprint_template": "0603_SMD",
            "custom_pads": [{"pad_number": "1", "x": 0, "y": 0, "width": 1, "height": 1}],
        },
    )
    assert bad_both["isError"] is True
    assert _parse_tool_json(bad_both)["code"] == "VALIDATION_ERROR"

    # Search parts merges custom and builtin with source tag
    search_all = _parse_tool_json(server.call_tool("jlceda_search_parts", {"limit": 100}))
    sources = {p["name"]: p["source"] for p in search_all["parts"]}
    assert sources["MY_MCU_QFN24"] == "custom"
    assert sources["MY_LQFP48_IC"] == "custom"
    assert sources["R_0603"] == "builtin"

    # Reload via JLCEDA_CUSTOM_PARTS_PATH env var on a fresh server instance
    monkeypatch.setenv("JLCEDA_CUSTOM_PARTS_PATH", str(custom_json))
    reloaded = JlcEdaMcpServer()
    reloaded_search = _parse_tool_json(
        reloaded.call_tool("jlceda_search_parts", {"query": "MY_MCU_QFN24"})
    )
    assert reloaded_search["count"] == 1
    assert reloaded_search["parts"][0]["source"] == "custom"
    assert reloaded_search["parts"][0]["default_value"] == "STM32G030K8_REV2"


def test_create_project_grid_stubs_power_flags_fine_pitch_and_desktop_hints(
    tmp_path: Path,
) -> None:
    assert _classify_net_flag_type("GND") == "GND"
    assert _classify_net_flag_type("AGND") == "GND"
    assert _classify_net_flag_type("DVSS") == "GND"
    assert _classify_net_flag_type("VCC_3V3") == "POWER"
    assert _classify_net_flag_type("VDD_IO") == "POWER"
    assert _classify_net_flag_type("+5V") == "POWER"
    assert _classify_net_flag_type("+3.3V") == "POWER"
    assert _classify_net_flag_type("3V3") == "POWER"
    assert _classify_net_flag_type("VBUS") == "POWER"
    assert _classify_net_flag_type("LED_A") == "NET_LABEL"

    server = JlcEdaMcpServer()
    qfn_pins = [
        {
            "number": str(i),
            "name": "VCC" if i == 1 else ("IO_A" if i == 2 else ("IO_B" if i == 13 else f"P{i}")),
            "electrical_type": "POWER_IN" if i == 1 else "PASSIVE",
            "side": "left" if i <= 12 else "right",
        }
        for i in range(1, 25)
    ] + [{"number": "EP", "name": "GND", "electrical_type": "POWER_IN", "side": "bottom"}]
    def_res = server.call_tool(
        "jlceda_define_part",
        {
            "name": "QFN24_DEMO_IC",
            "pins": qfn_pins,
            "footprint_template": "QFN-24",
            "exposed_pad": True,
        },
    )
    assert def_res["isError"] is False, def_res

    allowed_dir = tmp_path / "LCEDA-Pro" / "projects"
    allowed_dir.mkdir(parents=True)
    epro2_allowed = allowed_dir / "qfn24_fine_pitch.epro2"

    created = server.call_tool(
        "jlceda_create_project",
        {
            "output_path": str(epro2_allowed),
            "name": "Qfn24FinePitch",
            "board_width_mm": 45.0,
            "board_height_mm": 35.0,
            "components": [
                {"designator": "U1", "part": "QFN24_DEMO_IC"},
                {"designator": "R1", "part": "R_0603", "value": "1k"},
                {"designator": "C1", "part": "C_0603", "value": "100nF"},
            ],
            "connections": [
                {"net": "VDD_IO", "pins": [["U1", "1"], ["C1", "1"]]},
                {"net": "GND", "pins": [["U1", "EP"], ["C1", "2"], ["R1", "2"]]},
                {"net": "SIG_TX", "pins": [["U1", "13"], ["R1", "1"]]},
            ],
            "auto_place": True,
            "auto_route": True,
        },
    )
    assert created["isError"] is False, created
    data = _parse_tool_json(created)
    assert data["format"] == "native_epro2"
    assert data["desktop_import_ready"] is True
    assert data["erc_passed"] is True
    assert data["erc_errors"] == 0
    assert data["drc_passed"] is True
    assert data["drc_errors"] == 0
    assert data["remaining_airwires"] == 0

    # Inspect the schematic inside the generated .epro2 archive
    api = EdaAPI(workspace_root=tmp_path)
    api.load_project(epro2_allowed)
    sch_doc = api.sch_Document
    sch_comps = [p for p in sch_doc.list_primitives("component") if isinstance(p, SCH_PrimitiveComponent)]
    sch_wires = [p for p in sch_doc.list_primitives("wire") if isinstance(p, SCH_PrimitiveWire)]
    sch_flags = [p for p in sch_doc.list_primitives("net_flag") if isinstance(p, SCH_PrimitiveNetFlag)]

    # 1. Dynamic 2.54 mm grid origins & non-overlapping cell pitch
    xs = sorted(c.x for c in sch_comps)
    for c in sch_comps:
        assert math.isclose(c.x, round(c.x / SCH_GRID_MM) * SCH_GRID_MM, abs_tol=1e-4)
        assert math.isclose(c.y, round(c.y / SCH_GRID_MM) * SCH_GRID_MM, abs_tol=1e-4)
    assert xs[1] - xs[0] >= 40.64 - 1e-4

    # 2. Every connected pin has a >= 5.08 mm outward stub wire ending at a net flag,
    # and no net flag overlaps any component pin.
    all_pins = [c.world_pin_position(p.pin_number) for c in sch_comps for p in c.pins]
    assert len(sch_wires) == 7
    assert len(sch_flags) == 7
    for wire in sch_wires:
        assert distance_point_to_point(wire.points[0], wire.points[-1]) >= SCH_STUB_LEN_MM - 1e-4
    for flag in sch_flags:
        for pin_pt in all_pins:
            assert math.hypot(flag.x - pin_pt.x, flag.y - pin_pt.y) >= SCH_STUB_LEN_MM - 1e-4

    flag_types = {f.net_name: f.flag_type for f in sch_flags}
    assert flag_types["VDD_IO"] == "POWER"
    assert flag_types["GND"] == "GND"
    assert flag_types["SIG_TX"] == "NET_LABEL"

    # External path or .epro inside allowed dir should set desktop_import_ready=False
    epro_allowed = allowed_dir / "not_epro2.epro"
    res_epro = _parse_tool_json(
        server.call_tool(
            "jlceda_create_project",
            {
                "output_path": str(epro_allowed),
                "name": "NotEpro2",
                "components": [{"designator": "R1", "part": "R_0603"}],
                "auto_route": False,
            },
        )
    )
    assert res_epro["desktop_import_ready"] is False
    assert "outside-allowed-roots" not in res_epro["desktop_path_hint"] or "epro2" in res_epro["desktop_path_hint"]

    outside_epro2 = tmp_path / "external_board.epro2"
    res_ext = _parse_tool_json(
        server.call_tool(
            "jlceda_create_project",
            {
                "output_path": str(outside_epro2),
                "name": "OutsideAllowed",
                "components": [{"designator": "R1", "part": "R_0603"}],
                "auto_route": False,
            },
        )
    )
    assert res_ext["desktop_import_ready"] is False
    assert "outside-allowed-roots" in res_ext["desktop_path_hint"]


def test_live_desktop_search_place_and_fallback(tmp_path: Path) -> None:
    with LiveDesktopStub(token="live-token") as desktop:
        server = JlcEdaMcpServer(bridge_url=desktop.url, token=desktop.token)

        # search_library (device, footprint, symbol)
        dev_res = _parse_tool_json(
            server.call_tool(
                "jlceda_live_desktop",
                {"action": "search_library", "query": "R_0603", "kind": "device", "limit": 5},
            )
        )
        assert dev_res["ok"] is True
        assert dev_res["fallback_used"] is False
        assert len(dev_res["items"]) >= 1

        fp_res = _parse_tool_json(
            server.call_tool(
                "jlceda_live_desktop",
                {"action": "search_library", "query": "QFN-24", "kind": "footprint", "limit": 5},
            )
        )
        assert fp_res["ok"] is True
        assert any("QFN-24" in item.get("name", "") for item in fp_res["items"])

        # place_component on PCB and SCH
        pcb_place = _parse_tool_json(
            server.call_tool(
                "jlceda_live_desktop",
                {
                    "action": "place_component",
                    "domain": "pcb",
                    "lcsc_part": "C25804",
                    "x": 12.7,
                    "y": 10.16,
                    "rotation": 90.0,
                    "layer": 1,
                    "designator": "R10",
                    "value": "1k",
                },
            )
        )
        assert pcb_place["placed"] is True
        assert pcb_place["fallback_used"] is False
        assert pcb_place["designator"] == "R10"

        # Wrong document type triggers graceful fallback_used=True when domain='sch' while PCB tab is active
        sch_mismatch = _parse_tool_json(
            server.call_tool(
                "jlceda_live_desktop",
                {
                    "action": "place_component",
                    "domain": "sch",
                    "query": "R_0603",
                    "x": 25.4,
                    "y": 25.4,
                    "fallback_to_local": True,
                },
            )
        )
        assert sch_mismatch["placed"] is False
        assert sch_mismatch["fallback_used"] is True
        assert len(sch_mismatch["local_matches"]) >= 1
        assert "jlceda_create_project" in sch_mismatch["guidance"]

        # Switch stub to SCH tab and place on schematic
        desktop.active_tab_id = "tab-sch-1"
        sch_place = _parse_tool_json(
            server.call_tool(
                "jlceda_live_desktop",
                {
                    "action": "place_component",
                    "domain": "sch",
                    "query": "R_0603",
                    "x": 25.4,
                    "y": 25.4,
                    "designator": "R11",
                },
            )
        )
        assert sch_place["placed"] is True
        assert sch_place["designator"] == "R11"

        # Simulate LCEDA-Pro offline/unsupported library API -> fallback_to_local returns local matches
        desktop.set_offline_library(True, raises=True)
        offline_search = _parse_tool_json(
            server.call_tool(
                "jlceda_live_desktop",
                {"action": "search_library", "query": "R_0603", "kind": "device"},
            )
        )
        assert offline_search["ok"] is False
        assert offline_search["fallback_used"] is True
        assert any(m["name"] == "R_0603" for m in offline_search["local_matches"])

    # Unreachable bridge URL -> fallback_to_local=True degrades gracefully, False errors
    offline_server = JlcEdaMcpServer(bridge_url="http://127.0.0.1:1")
    graceful = offline_server.call_tool(
        "jlceda_live_desktop",
        {"action": "search_library", "query": "R_0603", "timeout": 0.5, "fallback_to_local": True},
    )
    assert graceful["isError"] is False
    graceful_data = _parse_tool_json(graceful)
    assert graceful_data["fallback_used"] is True
    assert any(m["name"] == "R_0603" for m in graceful_data["local_matches"])

    strict_fail = offline_server.call_tool(
        "jlceda_live_desktop",
        {"action": "search_library", "query": "R_0603", "timeout": 0.5, "fallback_to_local": False},
    )
    assert strict_fail["isError"] is True


def test_create_project_fine_pitch_epro2_roundtrip_erc_and_drc_clean(tmp_path: Path) -> None:
    """Regression: fine-pitch .epro2 exported by jlceda_create_project must still pass DRC after reload."""
    server = JlcEdaMcpServer()
    qfn_pins = [
        {
            "number": str(i),
            "name": "VCC" if i == 1 else f"IO{i}",
            "electrical_type": "POWER_IN" if i == 1 else "PASSIVE",
            "side": "left" if i <= 12 else "right",
        }
        for i in range(1, 25)
    ] + [{"number": "EP", "name": "GND", "electrical_type": "POWER_IN", "side": "bottom"}]
    def_qfn = server.call_tool(
        "jlceda_define_part",
        {
            "name": "REGR_QFN24_IC",
            "pins": qfn_pins,
            "footprint_template": "QFN-24",
            "exposed_pad": True,
        },
    )
    assert def_qfn["isError"] is False, def_qfn

    lqfp_pins = [
        {
            "number": str(i),
            "name": "VCC" if i == 1 else ("GND" if i == 24 else f"P{i}"),
            "electrical_type": "POWER_IN" if i in (1, 24) else "PASSIVE",
            "side": ["left", "bottom", "right", "top"][(i - 1) // 12],
        }
        for i in range(1, 49)
    ]
    def_lqfp = server.call_tool(
        "jlceda_define_part",
        {
            "name": "REGR_LQFP48_IC",
            "pins": lqfp_pins,
            "footprint_template": "LQFP-48",
        },
    )
    assert def_lqfp["isError"] is False, def_lqfp

    out_epro2 = tmp_path / "LCEDA-Pro" / "projects" / "fine_pitch_roundtrip.epro2"
    out_epro2.parent.mkdir(parents=True)
    created = server.call_tool(
        "jlceda_create_project",
        {
            "output_path": str(out_epro2),
            "name": "FinePitchRoundtrip",
            "board_width_mm": 70.0,
            "board_height_mm": 55.0,
            "components": [
                {"designator": "U1", "part": "REGR_LQFP48_IC"},
                {"designator": "U2", "part": "REGR_QFN24_IC"},
                {"designator": "U3", "part": "OPAMP_LM358"},
                {"designator": "J1", "part": "HDR_1x4"},
                {"designator": "R1", "part": "R_0603", "value": "1k"},
            ],
            "connections": [
                {"net": "VCC_3V3", "pins": [["U1", "1"], ["U2", "1"], ["J1", "1"]]},
                {"net": "+5V", "pins": [["U3", "8"], ["J1", "2"]]},
                {"net": "GND", "pins": [["U1", "24"], ["U2", "EP"], ["U3", "4"], ["J1", "4"]]},
                {"net": "SIG_A", "pins": [["U1", "2"], ["U2", "2"], ["R1", "1"]]},
                {"net": "SIG_B", "pins": [["U3", "1"], ["J1", "3"], ["R1", "2"]]},
            ],
            "auto_place": True,
            "auto_route": True,
        },
    )
    assert created["isError"] is False, created
    create_data = _parse_tool_json(created)
    assert create_data["erc_errors"] == 0
    assert create_data["drc_errors"] == 0
    assert create_data["remaining_airwires"] == 0

    erc_reloaded = _parse_tool_json(
        server.call_tool("jlceda_run_erc", {"project_path": str(out_epro2)})
    )
    assert erc_reloaded["error_count"] == 0, erc_reloaded["violations"]

    drc_reloaded = _parse_tool_json(
        server.call_tool("jlceda_run_drc", {"project_path": str(out_epro2)})
    )
    assert drc_reloaded["error_count"] == 0, drc_reloaded["violations"]

