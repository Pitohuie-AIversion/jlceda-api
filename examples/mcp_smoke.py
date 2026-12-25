"""Check a local installation through the official MCP Python 2.x client."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from mcp import Client, StdioServerParameters


async def run(command: list[str]) -> None:
    config = json.loads(subprocess.check_output([*command, "--print-config"], timeout=30))
    server = StdioServerParameters(**config["mcpServers"]["jlceda"])
    for mode in ("auto", "legacy"):
        async with Client(server, mode=mode, read_timeout_seconds=30) as client:
            tools = (await client.list_tools()).tools
            resources = (await client.list_resources()).resources
            assert len(tools) == 17 and len(resources) == 2
            assert not (await client.list_resource_templates()).resource_templates
            status = await client.read_resource("jlceda://status")
            assert json.loads(status.contents[0].text)["manifest_ok"]
            result = await client.call_tool("jlceda_search_parts", {"query": "LED_0603"})
            assert not result.is_error and json.loads(result.content[0].text)["count"] > 0
            with tempfile.TemporaryDirectory() as tmp:
                project = Path(tmp) / "指示灯 demo.epro"
                result = await client.call_tool(
                    "jlceda_create_project",
                    {
                        "name": "指示灯",
                        "output_path": str(project),
                        "components": [
                            {"designator": "R1", "part": "R_0603", "value": "1k"},
                            {"designator": "D1", "part": "LED_0603"},
                        ],
                        "connections": [
                            {"net": "VCC_3V3", "pins": [["R1", "1"]]},
                            {"net": "LED_A", "pins": [["R1", "2"], ["D1", "1"]]},
                            {"net": "GND", "pins": [["D1", "2"]]},
                        ],
                    },
                )
                assert not result.is_error, result.content
                created = json.loads(result.content[0].text)
                assert project.is_file() and created["remaining_airwires"] == 0
                for check in ("jlceda_run_erc", "jlceda_run_drc"):
                    report = await client.call_tool(check, {"project_path": str(project)})
                    assert not report.is_error and json.loads(report.content[0].text)["passed"]
            print(f"{client.protocol_version} | {len(tools)} tools | {len(resources)} resources | LED ERC/DRC passed")


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1:] or ["jlceda", "mcp"]))
