"""Protocol, tool and end-to-end checks for the MCP stdio server."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from jlceda import EdaAPI
from jlceda.mcp_server import JlcEdaMcpServer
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

    # Tools list: 16 valid schemas
    tools_resp = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
    assert tools_resp is not None
    tools = tools_resp["result"]["tools"]
    assert len(tools) == 16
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
    assert len(catalog_data) == 190

    stat_read = server.handle_message(
        {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "jlceda://status"}}
    )
    assert stat_read is not None
    status_data = json.loads(stat_read["result"]["contents"][0]["text"])
    assert status_data["manifest_ok"] is True
    assert status_data["verified_entries"] == 190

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
    assert len(r_list["result"]["tools"]) == 16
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
    assert len(json.loads(p_cli.stdout)) == 16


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
        ("jlceda_quote_bom", "output_csv", project),
        ("jlceda_export_and_verify_mfg", "output_dir", tmp_path),
    ):
        result = server.call_tool(name, {"project_path": str(project), field: str(dest)})
        assert result["isError"] and _parse_tool_json(result)["code"] == "CONFLICT"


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
