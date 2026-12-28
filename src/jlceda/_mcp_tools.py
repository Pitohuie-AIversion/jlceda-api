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
            "description": "Verify all 217 cataloged jlceda interfaces and scan for AST stubs.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "strict": {"type": "boolean", "default": True},
                },
            },
        },
        {
            "name": "jlceda_search_parts",
            "description": "Search built-in jlceda standard library components, custom parts defined via jlceda_define_part, and optionally the online LCSC / EasyEDA Pro catalog.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "classification": {"type": "string"},
                    "lcsc_part": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                    "include_online": {
                        "type": "boolean",
                        "default": False,
                        "description": "Also query the online LCSC / EasyEDA Pro catalog and return hits under online_parts.",
                    },
                    "online_limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "default": 10,
                        "description": "Maximum online LCSC results to return when include_online=true.",
                    },
                    "timeout": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "default": 10.0,
                        "description": "HTTP timeout in seconds when include_online=true.",
                    },
                },
            },
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": True,
            },
        },
        {
            "name": "jlceda_fetch_lcsc_part",
            "description": "Fetch an online LCSC component (symbol, footprint, device, and optional USD pricing/stock), optionally importing it into the custom library or a project archive.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "lcsc_part": {
                        "type": "string",
                        "pattern": r"\S",
                        "description": "LCSC part code (e.g. C25804, C6186).",
                    },
                    "include_pricing": {
                        "type": "boolean",
                        "default": True,
                        "description": "Include live USD pricing and stock lookup.",
                    },
                    "import_to_custom_library": {
                        "type": "boolean",
                        "default": False,
                        "description": "Register and persist the fetched device into the MCP custom parts library for jlceda_create_project.",
                    },
                    "project_path": {
                        "type": "string",
                        "description": "Optional source project path (.epro, .epro2, .eprj2, .eprj3) to import the fetched component into.",
                    },
                    "output_path": {
                        "type": "string",
                        "description": "Optional .epro or .epro2 output path when importing into project_path (omit to update project_path in-place with overwrite=true).",
                    },
                    "timeout": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "default": 10.0,
                        "description": "HTTP timeout in seconds for online LCSC requests.",
                    },
                },
                "required": ["lcsc_part"],
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "openWorldHint": True,
            },
        },
        {
            "name": "jlceda_fetch_lcsc_footprint",
            "description": "Fetch an online LCSC component's PCB footprint (pads, courtyard, silkscreen, 3D model ref), optionally importing it into a project archive.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "lcsc_part": {
                        "type": "string",
                        "pattern": r"\S",
                        "description": "LCSC part code (e.g. C25804, C7950).",
                    },
                    "project_path": {
                        "type": "string",
                        "description": "Optional source project path (.epro, .epro2, .eprj2, .eprj3) to import the fetched footprint into.",
                    },
                    "output_path": {
                        "type": "string",
                        "description": "Optional .epro or .epro2 output path when importing into project_path (omit to update project_path in-place with overwrite=true).",
                    },
                    "timeout": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "default": 10.0,
                        "description": "HTTP timeout in seconds for online LCSC requests.",
                    },
                },
                "required": ["lcsc_part"],
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "openWorldHint": True,
            },
        },
        {
            "name": "jlceda_define_part",
            "description": "Define and register a custom schematic symbol, IPC-7351 footprint (or custom pads), and device in the jlceda custom library.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "pattern": r"\S",
                        "description": "Unique custom device/part name, e.g. ESP32_S3_MINI.",
                    },
                    "designator_prefix": {
                        "type": "string",
                        "pattern": r"\S",
                        "default": "U",
                        "description": "Reference designator prefix (e.g. U, R, C, J, Q, D).",
                    },
                    "classification": {
                        "type": "string",
                        "enum": [
                            "RESISTOR",
                            "CAPACITOR",
                            "INDUCTOR",
                            "DIODE",
                            "TRANSISTOR",
                            "IC",
                            "CONNECTOR",
                            "POWER",
                            "MECHANICAL",
                            "OTHER",
                        ],
                        "default": "IC",
                        "description": "Library component classification.",
                    },
                    "value": {
                        "type": "string",
                        "description": "Optional default value shown in schematic and BOM.",
                    },
                    "lcsc_part": {
                        "type": "string",
                        "description": "Optional LCSC supplier part code, e.g. C2913202.",
                    },
                    "mpn": {
                        "type": "string",
                        "description": "Optional manufacturer part number.",
                    },
                    "manufacturer": {
                        "type": "string",
                        "description": "Optional manufacturer name.",
                    },
                    "pins": {
                        "type": "array",
                        "minItems": 1,
                        "description": "Schematic symbol pins (aligned automatically to 2.54 mm grid).",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "number": {"type": "string", "pattern": r"\S"},
                                "name": {"type": "string", "pattern": r"\S"},
                                "electrical_type": {
                                    "type": "string",
                                    "enum": [
                                        "INPUT",
                                        "OUTPUT",
                                        "BIDIRECTIONAL",
                                        "POWER_IN",
                                        "POWER_OUT",
                                        "PASSIVE",
                                        "OPEN_COLLECTOR",
                                        "NC",
                                        "UNSPECIFIED",
                                    ],
                                    "default": "PASSIVE",
                                },
                                "side": {
                                    "type": "string",
                                    "enum": ["left", "right", "top", "bottom"],
                                },
                            },
                            "required": ["number"],
                        },
                    },
                    "footprint_template": {
                        "type": "string",
                        "description": "IPC-7351 footprint template name/alias (e.g. 0603_SMD, SOT-23, SOIC-8, TSSOP-16, QFN-24, LQFP-48, DIP-8, HDR-1x4). Mutually exclusive with custom_pads.",
                    },
                    "footprint_name": {
                        "type": "string",
                        "pattern": r"\S",
                        "description": "Optional footprint name override.",
                    },
                    "exposed_pad": {
                        "type": "boolean",
                        "default": False,
                        "description": "Include center exposed thermal pad 'EP' (supported on QFN-16, QFN-24, QFN-32).",
                    },
                    "custom_pads": {
                        "type": "array",
                        "minItems": 1,
                        "description": "Explicit custom footprint pads. Mutually exclusive with footprint_template.",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "pad_number": {"type": "string", "pattern": r"\S"},
                                "x": {"type": "number"},
                                "y": {"type": "number"},
                                "width": {"type": "number", "exclusiveMinimum": 0},
                                "height": {"type": "number", "exclusiveMinimum": 0},
                                "shape": {
                                    "type": "string",
                                    "enum": ["RECT", "ROUND", "OVAL", "POLYGON"],
                                    "default": "RECT",
                                },
                                "pad_type": {
                                    "type": "string",
                                    "enum": ["SMD", "THT", "NPTH"],
                                    "default": "SMD",
                                },
                                "drill_diameter": {"type": "number", "minimum": 0, "default": 0.0},
                                "layer": {"type": "integer", "default": 1},
                                "rotation": {"type": "number", "default": 0.0},
                            },
                            "required": ["pad_number", "x", "y", "width", "height"],
                        },
                    },
                    "pin_map": {
                        "type": "object",
                        "additionalProperties": {"type": "string", "pattern": r"\S"},
                        "description": "Optional mapping from symbol pin number to footprint pad number (defaults to 1:1).",
                    },
                    "overwrite": {
                        "type": "boolean",
                        "default": False,
                        "description": "Allow replacing an existing custom part with the same name.",
                    },
                },
                "required": ["name", "pins"],
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "openWorldHint": False,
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
            "description": "Create a complete schematic + PCB project from components and net connections, optionally auto-placing, auto-routing, running ERC/DRC, and saving. For LCEDA-Pro 4.1.128 desktop import, save as .epro2 inside LCEDA-Pro\\projects\\ (allowed-roots).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "output_path": {
                        "type": "string",
                        "description": "Local path, preferably absolute. Recommend .epro2 inside LCEDA-Pro\\projects\\ (allowed-roots) for LCEDA-Pro 4.1.128 desktop import.",
                    },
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
            "description": "Export Gerber, Excellon, BOM, CPL and netlist from project_path, then run DFM (and optional deep prototype review when deep=true). Set verify_only to check an existing output_dir without exporting.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                    "output_dir": {"type": "string"},
                    "board": {"type": "string"},
                    "min_aperture_mm": {"type": "number", "exclusiveMinimum": 0, "default": 0.08},
                    "min_drill_mm": {"type": "number", "exclusiveMinimum": 0, "default": 0.15},
                    "verify_only": {"type": "boolean", "default": False},
                    "deep": {
                        "type": "boolean",
                        "default": False,
                        "description": "Run production-grade deep Gerber/Excellon & complex board DFM prototype review.",
                    },
                    "fab_tier": {
                        "type": "string",
                        "enum": ["standard", "precision"],
                        "default": "standard",
                        "description": "Fabrication capability profile used when deep=true.",
                    },
                    "board_thickness_mm": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "default": 1.6,
                        "description": "Board thickness in mm for drill aspect-ratio checks when deep=true.",
                    },
                    "min_trace_width_mm": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "description": "Optional trace width override in mm when deep=true.",
                    },
                    "min_trace_space_mm": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "description": "Optional copper spacing override in mm when deep=true.",
                    },
                    "min_annular_ring_mm": {
                        "type": "number",
                        "minimum": 0,
                        "description": "Optional annular ring override in mm when deep=true.",
                    },
                    "min_solder_mask_bridge_mm": {
                        "type": "number",
                        "minimum": 0,
                        "description": "Optional solder mask bridge override in mm when deep=true.",
                    },
                    "solder_mask_expansion_mm": {
                        "type": "number",
                        "minimum": 0,
                        "default": 0.0,
                        "description": "Solder mask opening expansion per side in mm when exporting Gerbers.",
                    },
                    "report_path": {
                        "type": "string",
                        "description": "Optional .md, .markdown, or .json prototype review output path (requires deep=true).",
                    },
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
                    "detail_level": {
                        "type": "string",
                        "enum": ["standard", "detailed"],
                        "default": "standard",
                        "description": "STEP detail level: 'standard' (single solid per component) or 'detailed' (multi-part bodies, leads, holes, AP214 colors).",
                    },
                    "include_holes": {
                        "type": "boolean",
                        "default": True,
                        "description": "Cut board cutouts and drill holes into substrate in detailed mode.",
                    },
                    "include_colors": {
                        "type": "boolean",
                        "default": True,
                        "description": "Emit AP214 surface colors in detailed mode.",
                    },
                    "default_component_height_mm": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "default": 1.2,
                        "description": "Fallback component height in mm when package height is unspecified.",
                    },
                },
                "required": ["project_path", "output_path"],
            },
        },
        {
            "name": "jlceda_export_viewer",
            "description": "Export a PCB board to a self-contained offline interactive HTML5 2D viewer with clipped copper pours, thermal spokes, silkscreen vectors, ratsnest, DRC, and DFM overlays.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                    "output_path": {
                        "type": "string",
                        "description": "Destination HTML5 viewer file path (.html or .htm).",
                    },
                    "board": {"type": "string"},
                    "title": {
                        "type": "string",
                        "pattern": r"\S",
                        "description": "Optional custom viewer title.",
                    },
                    "include_clipped_pours": {
                        "type": "boolean",
                        "default": True,
                        "description": "Render boolean-clipped copper pours and thermal spokes.",
                    },
                    "include_removed_islands": {
                        "type": "boolean",
                        "default": True,
                        "description": "Include removed dead-copper islands overlay.",
                    },
                    "include_drc": {
                        "type": "boolean",
                        "default": True,
                        "description": "Include DRC violation overlay.",
                    },
                    "include_dfm": {
                        "type": "boolean",
                        "default": True,
                        "description": "Include deep prototype DFM issue overlay.",
                    },
                    "fab_tier": {
                        "type": "string",
                        "enum": ["standard", "precision"],
                        "default": "standard",
                        "description": "Fabrication capability profile used when include_dfm=true.",
                    },
                    "board_thickness_mm": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "default": 1.6,
                        "description": "Board thickness in mm for drill aspect-ratio checks.",
                    },
                    "solder_mask_expansion_mm": {
                        "type": "number",
                        "minimum": 0,
                        "default": 0.0,
                        "description": "Solder mask opening expansion per side in mm.",
                    },
                    "include_ratsnest": {
                        "type": "boolean",
                        "default": True,
                        "description": "Include unrouted MST airwires overlay.",
                    },
                },
                "required": ["project_path", "output_path"],
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "openWorldHint": False,
            },
        },
        {
            "name": "jlceda_export_sch_viewer",
            "description": "Export all schematic pages of a project to a self-contained offline interactive HTML5 2D viewer with multi-page tabs, symbol graphics, pin-to-net tables, cross-page net highlighting, search, and an ERC overlay.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                    "output_path": {
                        "type": "string",
                        "description": "Destination HTML5 viewer file path (.html or .htm).",
                    },
                    "title": {
                        "type": "string",
                        "pattern": r"\S",
                        "description": "Optional custom viewer title.",
                    },
                    "page": {
                        "type": "string",
                        "pattern": r"\S",
                        "description": "Schematic page UUID or name to show first (defaults to the first page).",
                    },
                    "include_erc": {
                        "type": "boolean",
                        "default": True,
                        "description": "Include the ERC violation overlay and issue list.",
                    },
                    "include_net_labels": {
                        "type": "boolean",
                        "default": True,
                        "description": "Show net labels, power and ground flags initially.",
                    },
                    "include_pin_numbers": {
                        "type": "boolean",
                        "default": True,
                        "description": "Show pin numbers initially.",
                    },
                    "include_grid": {
                        "type": "boolean",
                        "default": True,
                        "description": "Show the 2.54 mm (100 mil) schematic grid initially.",
                    },
                    "overwrite": {
                        "type": "boolean",
                        "default": False,
                        "description": "Allow replacing an existing output_path file.",
                    },
                },
                "required": ["project_path", "output_path"],
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "openWorldHint": False,
            },
        },
        {
            "name": "jlceda_quote_bom",
            "description": "Quote a project BOM with live LCSC online pricing and stock (falling back to the offline catalog unless strict_online=true).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_path": {"type": "string"},
                    "boards_qty": {"type": "integer", "minimum": 1, "default": 10},
                    "output_csv": {"type": "string"},
                    "online": {
                        "type": "boolean",
                        "default": True,
                        "description": "Fetch live pricing and stock from LCSC online (falls back to offline catalog unless strict_online=true).",
                    },
                    "strict_online": {
                        "type": "boolean",
                        "default": False,
                        "description": "Fail with an error instead of falling back to the offline catalog when online pricing cannot be reached.",
                    },
                    "timeout": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "default": 10.0,
                        "description": "HTTP timeout in seconds for online LCSC requests.",
                    },
                },
                "required": ["project_path"],
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "openWorldHint": True,
            },
        },
        {
            "name": "jlceda_live_desktop",
            "description": "Use the configured desktop bridge. Check project_info first. sync_project edits the canvas (replace clears it). search_library and place_component support fallback_to_local=true when offline or unsupported. export requires output_path.",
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
                            "search_library",
                            "place_component",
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
                    "query": {"type": "string", "description": "Search keyword for search_library or place_component."},
                    "lcsc_part": {"type": "string", "description": "LCSC part code (e.g. C25804) for search_library or place_component."},
                    "kind": {"type": "string", "enum": ["device", "footprint", "symbol"], "default": "device", "description": "Library item kind for search_library."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10, "description": "Maximum results for search_library."},
                    "component": {"type": "object", "additionalProperties": True, "description": "Device/component descriptor ({uuid, libraryUuid?, ...}) for place_component."},
                    "x": {"type": "number", "default": 0.0, "description": "X coordinate in mm for place_component."},
                    "y": {"type": "number", "default": 0.0, "description": "Y coordinate in mm for place_component."},
                    "rotation": {"type": "number", "default": 0.0, "description": "Rotation in degrees for place_component."},
                    "layer": {"type": "integer", "enum": [1, 2], "default": 1, "description": "PCB layer (1=Top, 2=Bottom) for place_component."},
                    "designator": {"type": "string", "description": "Optional reference designator override for place_component."},
                    "value": {"type": "string", "description": "Optional component value override for place_component."},
                    "fallback_to_local": {"type": "boolean", "default": True, "description": "Degrade gracefully to local library matches and workflow guidance when bridge is offline or unsupported."},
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
        for field in (
            "project_path",
            "src_path",
            "dst_path",
            "output_path",
            "output_csv",
            "output_dir",
            "report_path",
        ):
            if field in properties:
                properties[field]["pattern"] = r"\S"
                properties[field].setdefault("description", "Local path, preferably absolute.")
        if "board" in properties:
            properties["board"]["description"] = "Board name or UUID. Required for multi-board projects."
        writes = any(field in properties for field in ("dst_path", "output_path", "output_csv", "output_dir"))
        if writes:
            properties["overwrite"] = {
                "type": "boolean",
                "default": False,
                "description": "Allow replacing existing output files. Only enable when explicitly requested.",
            }
        if "annotations" not in tool:
            tool["annotations"] = {
                "readOnlyHint": not writes,
                "destructiveHint": writes,
                "openWorldHint": tool["name"] == "jlceda_live_desktop",
            }
    return tools
