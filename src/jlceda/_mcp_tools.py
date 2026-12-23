"""JSON Schemas advertised to MCP clients and enforced before dispatch."""

from typing import Any

from jlceda.pcb.length_tuning import DiffPairSpec, LengthMatchGroup


def tool_definitions() -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "name": "jlceda_catalog",
            "description": "List jlceda design API interfaces filtered by optional domain or keyword.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "domain": {
                        "type": "string",
                        "description": "Optional domain: eda, sys, dmt, lib, sch, or pcb.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Optional case-insensitive substring filter.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 50,
                    },
                },
            },
        },
        {
            "name": "jlceda_verify_manifest",
            "description": "Verify all 190 cataloged jlceda interfaces and scan for AST stubs.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "strict": {"type": "boolean", "default": True},
                },
            },
        },
        {
            "name": "jlceda_search_parts",
            "description": "Search built-in jlceda standard library components (resistors, capacitors, ICs, connectors, power symbols).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "classification": {"type": "string"},
                    "lcsc_part": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                },
            },
        },
        {
            "name": "jlceda_inspect_project",
            "description": "List pages, boards, and warnings for supported projects (.epro, .epro2, .eprj2, .eprj3).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                },
                "required": ["project_path"],
            },
        },
        {
            "name": "jlceda_convert_project",
            "description": "Convert between jlceda .epro, native V2 .epro, native V3 .epro2, .eprj2 (read-only input), and .eprj3 (read-only input).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "src_path": {"type": "string"},
                    "dst_path": {"type": "string"},
                    "target_format": {
                        "type": "string",
                        "description": "jlceda = SDK .epro, epro = native V2 .epro, epro2 = native V3 .epro2",
                        "enum": ["auto", "jlceda", "epro", "epro2"],
                        "default": "auto",
                    },
                },
                "required": ["src_path", "dst_path"],
            },
        },
        {
            "name": "jlceda_create_project",
            "description": "Create a complete schematic + PCB project from components and net connections, optionally auto-placing, auto-routing, running ERC/DRC, and saving.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "output_path": {"type": "string"},
                    "name": {"type": "string"},
                    "board_width_mm": {"type": "number", "exclusiveMinimum": 0, "default": 50.0},
                    "board_height_mm": {"type": "number", "exclusiveMinimum": 0, "default": 40.0},
                    "copper_layers": {"type": "integer", "enum": [2, 4, 6], "default": 2},
                    "components": {
                        "type": "array",
                        "minItems": 1,
                        "description": "PCB x/y in mm, rotation in degrees. Explicit positions stay fixed during placement.",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "designator": {"type": "string"},
                                "part": {"type": "string", "description": "Device name from jlceda_search_parts, e.g. R_0603"},
                                "value": {"type": "string"},
                                "x": {"type": "number"},
                                "y": {"type": "number"},
                                "rotation": {"type": "number"},
                                "layer": {"type": "integer", "enum": [1, 2], "description": "1 top, 2 bottom"},
                            },
                            "required": ["designator", "part"],
                        },
                    },
                    "connections": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "net": {"type": "string"},
                                "pins": {
                                    "type": "array",
                                    "minItems": 1,
                                    "description": 'Pairs of [designator, pin number], e.g. [["R1", "2"], ["D1", "1"]]',
                                    "items": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "minItems": 2,
                                        "maxItems": 2,
                                    },
                                },
                            },
                            "required": ["net", "pins"],
                        },
                    },
                    "auto_place": {"type": "boolean", "default": True},
                    "auto_route": {"type": "boolean", "default": True},
                    "target_format": {
                        "type": "string",
                        "description": "jlceda = SDK .epro, epro = native V2 .epro, epro2 = native V3 .epro2",
                        "enum": ["auto", "jlceda", "epro", "epro2"],
                        "default": "auto",
                    },
                },
                "required": ["output_path", "name", "components"],
            },
        },
        {
            "name": "jlceda_run_erc",
            "description": "Run schematic Electrical Rule Check (ERC001-ERC008) across all pages of a project.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                },
                "required": ["project_path"],
            },
        },
        {
            "name": "jlceda_run_drc",
            "description": "Run PCB Design Rule Check (DRC001-DRC009 including KEEPOUT and CUTOUT checks).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                    "board": {"type": "string"},
                },
                "required": ["project_path"],
            },
        },
        {
            "name": "jlceda_export_spice",
            "description": "Export and structurally validate a SPICE netlist with multi-ground tie modes and unit normalization.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                    "ground_mode": {
                        "type": "string",
                        "enum": ["strict", "merge_all", "star_tie"],
                        "default": "strict",
                    },
                    "analyses": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "output_path": {"type": "string"},
                },
                "required": ["project_path"],
            },
        },
        {
            "name": "jlceda_autoroute",
            "description": "Run optional auto-placement and multi-layer 3D grid A* auto-routing with rip-up-and-reroute.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                    "output_path": {"type": "string"},
                    "board": {"type": "string"},
                    "auto_place": {"type": "boolean", "default": False},
                    "grid_mm": {"type": "number", "exclusiveMinimum": 0, "default": 0.25},
                    "trace_width_mm": {"type": "number", "exclusiveMinimum": 0, "default": 0.20},
                    "clearance_mm": {"type": "number", "exclusiveMinimum": 0, "default": 0.20},
                },
                "required": ["project_path", "output_path"],
            },
        },
        {
            "name": "jlceda_length_tuning",
            "description": "Measure net lengths and check differential pairs or matched groups. Supply tune_net and target_length_mm together. Omit output_path to preview tuning.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                    "board": {"type": "string"},
                    "measure_nets": {"type": "array", "items": {"type": "string"}},
                    "diff_pairs": {"type": "array", "items": DiffPairSpec.model_json_schema()},
                    "match_groups": {"type": "array", "items": LengthMatchGroup.model_json_schema()},
                    "tune_net": {"type": "string", "pattern": r"\S"},
                    "target_length_mm": {"type": "number", "exclusiveMinimum": 0},
                    "output_path": {"type": "string"},
                },
                "required": ["project_path"],
            },
        },
        {
            "name": "jlceda_panelize",
            "description": "Generate a V-Cut or mousebites PCB panel with breakaway rails, tooling holes, and fiducials.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                    "output_path": {"type": "string"},
                    "board": {"type": "string"},
                    "rows": {"type": "integer", "minimum": 1, "default": 2},
                    "cols": {"type": "integer", "minimum": 1, "default": 2},
                    "mode": {"type": "string", "enum": ["vcut", "mousebites"], "default": "vcut"},
                    "rail_width_mm": {"type": "number", "minimum": 0, "default": 5.0},
                    "spacing_x_mm": {"type": "number", "minimum": 0, "default": 0.0},
                    "spacing_y_mm": {"type": "number", "minimum": 0, "default": 0.0},
                },
                "required": ["project_path", "output_path"],
            },
        },
        {
            "name": "jlceda_export_and_verify_mfg",
            "description": "Export Gerber, Excellon, BOM, CPL and netlist from project_path, then run DFM. Set verify_only to check an existing output_dir without exporting.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                    "output_dir": {"type": "string"},
                    "board": {"type": "string"},
                    "min_aperture_mm": {"type": "number", "exclusiveMinimum": 0, "default": 0.08},
                    "min_drill_mm": {"type": "number", "exclusiveMinimum": 0, "default": 0.15},
                    "verify_only": {"type": "boolean", "default": False},
                },
                "required": ["output_dir"],
            },
        },
        {
            "name": "jlceda_export_step",
            "description": "Export and validate an ISO-10303-21 STEP AP214 3D model of a PCB and its components.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                    "output_path": {"type": "string"},
                    "board": {"type": "string"},
                    "board_thickness_mm": {"type": "number", "exclusiveMinimum": 0, "default": 1.6},
                    "include_components": {"type": "boolean", "default": True},
                },
                "required": ["project_path", "output_path"],
            },
        },
        {
            "name": "jlceda_quote_bom",
            "description": "Quote a project BOM with tiered offline LCSC pricing and stock warnings.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                    "boards_qty": {"type": "integer", "minimum": 1, "default": 10},
                    "output_csv": {"type": "string"},
                },
                "required": ["project_path"],
            },
        },
        {
            "name": "jlceda_live_desktop",
            "description": "Use the configured desktop bridge. Check project_info first. sync_project edits the canvas (replace clears it). export requires output_path.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "ping",
                            "health",
                            "project_info",
                            "current_doc",
                            "selected",
                            "toast",
                            "sync_project",
                            "run_drc",
                            "export",
                        ],
                    },
                    "message": {"type": "string"},
                    "domain": {"type": "string", "enum": ["sch", "pcb"], "default": "pcb"},
                    "project_path": {"type": "string"},
                    "mode": {"type": "string", "enum": ["upsert", "replace"], "default": "upsert"},
                    "export_kind": {
                        "type": "string",
                        "enum": ["gerber", "bom", "cpl", "pdf", "step", "dxf", "ipc_netlist", "sch_bom", "sch_netlist", "sch_pdf", "sch_png", "sch_svg"],
                    },
                    "output_path": {"type": "string"},
                    "timeout": {"type": "number", "exclusiveMinimum": 0, "default": 10.0},
                },
                "required": ["action"],
            },
        },
    ]
    for tool in tools:
        schema = tool["inputSchema"]
        schema["additionalProperties"] = False
        properties = schema["properties"]
        for field in ("project_path", "src_path", "dst_path", "output_path", "output_csv", "output_dir"):
            if field in properties:
                properties[field].update(pattern=r"\S", description="Local path, preferably absolute.")
        if "board" in properties:
            properties["board"]["description"] = "Board name or UUID. Required for multi-board projects."
        writes = any(field in properties for field in ("dst_path", "output_path", "output_csv", "output_dir"))
        if writes:
            properties["overwrite"] = {
                "type": "boolean",
                "default": False,
                "description": "Allow replacing existing output files. Only enable when explicitly requested.",
            }
        tool["annotations"] = {
            "readOnlyHint": not writes,
            "destructiveHint": writes,
            "openWorldHint": tool["name"] == "jlceda_live_desktop",
        }
    return tools
