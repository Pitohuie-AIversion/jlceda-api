"""Pure-Python standard Model Context Protocol (MCP) JSON-RPC 2.0 stdio server for jlceda."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

from jlceda._mcp_tools import tool_definitions
from jlceda._project_io import extract_project_bom_rows, load_project_bundle, project_summary, select_board
from jlceda._version import __version__
from jlceda.catalog import get_interface_catalog, verify_manifest
from jlceda.core.errors import ConflictError, JlcEdaError, NotFoundError, ValidationError
from jlceda.dmt.models import DMT_ProjectInfo
from jlceda.dmt.native import (
    ArchiveFormat,
    convert_project,
    detect_archive_format,
    write_native_project,
)
from jlceda.dmt.project import DMT_Project
from jlceda.eda import EdaAPI
from jlceda.lib.lcsc_pricing import LcscPricingClient
from jlceda.lib.models import LIB_Classification
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.live.client import LiveEdaClient
from jlceda.pcb.autoroute import (
    AutoPlaceConfig,
    AutoRouteConfig,
    auto_place_components,
    auto_route_board,
)
from jlceda.pcb.dfm_verify import DfmRules, verify_manufacturing_dir
from jlceda.pcb.drc import PCB_DRC
from jlceda.pcb.length_tuning import (
    DiffPairSpec,
    LengthMatchGroup,
    MeanderConfig,
    check_diff_pairs,
    check_matched_lengths,
    measure_net_length,
    tune_net_length,
)
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.pcb.panelize import PanelConfig, PanelSeparationMode, panelize_board
from jlceda.pcb.step_export import StepExportOptions, export_board_step, validate_step_text
from jlceda.sch.erc import SCH_DRC
from jlceda.sch.netlist import SCH_Netlist
from jlceda.sch.spice import (
    GroundTieMode,
    SpiceExportOptions,
    export_spice_netlist,
    validate_spice_netlist,
)

_MODERN_VERSION = "2026-07-28"
_LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SUPPORTED_PROTOCOL_VERSIONS = (_MODERN_VERSION, *_LEGACY_VERSIONS)
DEFAULT_PROTOCOL_VERSION = _LEGACY_VERSIONS[0]
_DEFAULT_BRIDGE_URL = "http://127.0.0.1:8765"
_SERVER_NAME = "jlceda-mcp"
_MAX_FRAMED_BYTES = 50 * 1024 * 1024


def _rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_result(payload: dict[str, Any], *, failed: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str, allow_nan=False)}],
        "isError": failed,
    }


def _check_outputs(name: str, args: dict[str, Any]) -> None:
    if name == "jlceda_length_tuning":
        if ("tune_net" in args) != ("target_length_mm" in args):
            raise ValidationError("Specify tune_net and target_length_mm together.")
        if "output_path" in args and "tune_net" not in args:
            raise ValidationError("output_path requires tune_net and target_length_mm.")
    if name in {
        "jlceda_convert_project", "jlceda_create_project", "jlceda_autoroute",
        "jlceda_length_tuning", "jlceda_panelize",
    }:
        output = args.get("dst_path") or args.get("output_path")
        if output:
            suffix = Path(output).suffix.lower()
            fmt = args.get("target_format", "auto")
            if suffix not in (".epro", ".epro2") or (
                fmt != "auto" and (fmt == "epro2") != (suffix == ".epro2")
            ):
                raise ValidationError("Use .epro for SDK or native V2 and .epro2 for native V3.")
    if args.get("overwrite") or args.get("verify_only"):
        return
    for key in ("dst_path", "output_path", "output_csv", "output_dir"):
        if key not in args:
            continue
        dest = Path(args[key])
        if dest.is_symlink() or (
            dest.exists() and (key != "output_dir" or not dest.is_dir() or any(dest.iterdir()))
        ):
            raise ConflictError(f"Output exists: {dest}. Choose a new path or explicitly set overwrite=true.")


def _save_project_with_format(
    project: DMT_Project,
    info: DMT_ProjectInfo,
    output_path: Path,
    *,
    target_format: str = "auto",
    overwrite: bool = False,
) -> tuple[Path, str]:
    if target_format == "auto":
        target_format = "epro2" if output_path.suffix.lower() == ".epro2" else "jlceda"
    if target_format == "jlceda":
        return project.save_project(output_path, overwrite=overwrite), ArchiveFormat.JLCEDA_EPRO.value
    report = write_native_project(
        info,
        output_path,
        target_format={"epro": ArchiveFormat.NATIVE_EPRO_V2, "epro2": ArchiveFormat.NATIVE_EPRO2}[target_format],
        overwrite=overwrite,
    )
    return Path(report.output_path), report.target_format.value


class JlcEdaMcpServer:
    """Standard Model Context Protocol (MCP) JSON-RPC 2.0 server wrapping jlceda."""

    def __init__(
        self,
        *,
        bridge_url: str = _DEFAULT_BRIDGE_URL,
        token: str | None = None,
    ) -> None:
        url = urlsplit(bridge_url)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.query or url.fragment):
            raise ValueError("Use a bridge URL with no credentials, query or fragment.")
        self._bridge_url = bridge_url.rstrip("/")
        if token is None:
            token = os.environ.get("JLCEDA_BRIDGE_TOKEN")
        self._token = (token or "").strip() or None
        self._handlers = {
            "jlceda_catalog": self._tool_catalog,
            "jlceda_verify_manifest": self._tool_verify_manifest,
            "jlceda_search_parts": self._tool_search_parts,
            "jlceda_inspect_project": self._tool_inspect_project,
            "jlceda_convert_project": self._tool_convert_project,
            "jlceda_create_project": self._tool_create_project,
            "jlceda_run_erc": self._tool_run_erc,
            "jlceda_run_drc": self._tool_run_drc,
            "jlceda_export_spice": self._tool_export_spice,
            "jlceda_autoroute": self._tool_autoroute,
            "jlceda_length_tuning": self._tool_length_tuning,
            "jlceda_panelize": self._tool_panelize,
            "jlceda_export_and_verify_mfg": self._tool_export_and_verify_mfg,
            "jlceda_export_step": self._tool_export_step,
            "jlceda_quote_bom": self._tool_quote_bom,
            "jlceda_live_desktop": self._tool_live_desktop,
        }
        self._tool_defs = tool_definitions()
        self._validators = {
            tool["name"]: Draft202012Validator(tool["inputSchema"]) for tool in self._tool_defs
        }

    def client_config(self) -> dict[str, Any]:
        """Generate a client entry for this interpreter without embedding credentials."""
        args = ["mcp"] if getattr(sys, "frozen", False) else ["-m", "jlceda.mcp_server"]
        if self._bridge_url != _DEFAULT_BRIDGE_URL:
            args.extend(["--bridge-url", self._bridge_url])
        return {"mcpServers": {"jlceda": {"command": sys.executable, "args": args}}}

    def list_tools(self) -> list[dict[str, Any]]:
        """Return all registered MCP tool definitions."""
        return deepcopy(self._tool_defs)

    def list_resources(self) -> list[dict[str, Any]]:
        """Return exposed read-only MCP resources."""
        return [
            {
                "uri": "jlceda://catalog",
                "name": "jlceda API Catalog",
                "description": "Full machine-readable catalog of all 190 jlceda design interfaces.",
                "mimeType": "application/json",
            },
            {
                "uri": "jlceda://status",
                "name": "jlceda Runtime Status",
                "description": "Package version, manifest verification status, and configured desktop bridge URL.",
                "mimeType": "application/json",
            },
        ]

    def read_resource(self, uri: str) -> dict[str, Any]:
        """Read an exposed MCP resource by URI."""
        if uri == "jlceda://catalog":
            payload: Any = [entry.model_dump(mode="json") for entry in get_interface_catalog()]
        elif uri == "jlceda://status":
            manifest = verify_manifest(strict=False)
            payload = {
                "server": _SERVER_NAME,
                "version": __version__,
                "bridge_url": self._bridge_url,
                "auth_configured": self._token is not None,
                "manifest_ok": bool(manifest.get("ok")),
                "verified_entries": manifest.get("verified_entries"),
                "total_entries": manifest.get("total_entries"),
            }
        else:
            raise NotFoundError(f"Unknown MCP resource URI: {uri!r}", details={"uri": uri})
        return {
            "contents": [{
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(payload, ensure_ascii=False),
            }]
        }

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Dispatch an MCP tool invocation and wrap result or error as MCP content."""
        args = arguments if arguments is not None else {}
        try:
            if name not in self._handlers:
                raise ValidationError(f"Unknown tool: {name}", code="UNKNOWN_TOOL")
            error = next(self._validators[name].iter_errors(args), None)
            if error is not None:
                raise ValidationError(f"{error.json_path}: {error.message}")
            _check_outputs(name, args)
            result = self._handlers[name](args)
            return _tool_result(result)
        except JlcEdaError as exc:
            return _tool_result(
                {"ok": False, "code": exc.code, "error": exc.message, "details": exc.details},
                failed=True,
            )
        except (ValueError, TypeError, KeyError, OSError, ArithmeticError) as exc:
            return _tool_result(
                {"ok": False, "code": type(exc).__name__, "error": str(exc)}, failed=True
            )

    def _tool_catalog(self, args: dict[str, Any]) -> dict[str, Any]:
        domain = args.get("domain")
        query = str(args.get("query") or "").strip().lower()
        limit = int(args.get("limit", 50))
        entries = get_interface_catalog(domain=domain)
        if query:
            entries = [
                e
                for e in entries
                if query in e.interface_id.lower()
                or query in e.summary.lower()
                or query in e.class_name.lower()
                or query in e.method_name.lower()
            ]
        total = len(entries)
        sliced = entries[: max(1, limit)]
        return {
            "total": total,
            "returned": len(sliced),
            "entries": [e.model_dump(mode="json") for e in sliced],
        }

    def _tool_verify_manifest(self, args: dict[str, Any]) -> dict[str, Any]:
        strict = bool(args.get("strict", True))
        return verify_manifest(strict=strict)

    def _tool_search_parts(self, args: dict[str, Any]) -> dict[str, Any]:
        lib = LIB_LibrariesList(include_standard_parts=True)
        cls_raw = args.get("classification")
        cls_filter = LIB_Classification(cls_raw.upper()) if cls_raw else None
        devices = lib.search(
            query=str(args.get("query") or ""),
            classification=cls_filter,
            lcsc_part=args.get("lcsc_part"),
            limit=int(args.get("limit", 50)),
        )
        items: list[dict[str, Any]] = []
        for dev in devices:
            sym = lib.get_symbol(dev.symbol_uuid)
            items.append(
                {
                    "name": dev.name,
                    "uuid": dev.uuid,
                    "classification": dev.classification.value,
                    "lcsc_part": dev.lcsc_part,
                    "mpn": dev.mpn,
                    "is_virtual": dev.is_virtual,
                    "default_value": dev.attributes.get("value"),
                    "pins": [p.pin_number for p in sym.pins],
                }
            )
        return {"count": len(items), "parts": items}

    def _tool_inspect_project(self, args: dict[str, Any]) -> dict[str, Any]:
        path = Path(str(args["project_path"]))
        project, info, lib_reg, sch_docs, pcb_docs = load_project_bundle(path)
        try:
            return project_summary(detect_archive_format(path), info, lib_reg, sch_docs, pcb_docs)
        finally:
            project.close_project()

    def _tool_convert_project(self, args: dict[str, Any]) -> dict[str, Any]:
        src = Path(str(args["src_path"]))
        dst = Path(str(args["dst_path"]))
        target_format = str(args.get("target_format", "auto"))
        overwrite = bool(args.get("overwrite", False))
        return convert_project(
            src,
            dst,
            target_format=None if target_format == "auto" else target_format,
            overwrite=overwrite,
        )

    def _tool_create_project(self, args: dict[str, Any]) -> dict[str, Any]:
        out_path = Path(str(args["output_path"]))
        proj_name = str(args["name"])
        board_w = float(args.get("board_width_mm", 50.0))
        board_h = float(args.get("board_height_mm", 40.0))
        copper_layers = int(args.get("copper_layers", 2))
        components_spec = list(args.get("components") or [])
        connections_spec = list(args.get("connections") or [])
        do_auto_place = bool(args.get("auto_place", True))
        do_auto_route = bool(args.get("auto_route", True))
        target_format = str(args.get("target_format", "auto"))
        overwrite = bool(args.get("overwrite", False))

        api = EdaAPI()
        info = api.dmt_Project.create_project(proj_name)
        sch = api.dmt_Project.create_schematic("Main")
        board_entry = api.dmt_Project.create_board("MainPCB", schematic_uuid=sch.uuid)
        sch_doc = api.bind_schematic(sch.pages[0].uuid)
        pcb_doc = api.bind_board(board_entry.uuid)
        if copper_layers != pcb_doc.copper_layers:
            pcb_doc.layer_stack.set_copper_layers(copper_layers)
        pcb_doc.set_board_outline(
            [(0.0, 0.0), (board_w, 0.0), (board_w, board_h), (0.0, board_h)],
            auto_close=True,
        )

        placed_sch: dict[str, Any] = {}
        unassigned_parts: list[str] = []
        for idx, spec in enumerate(components_spec):
            designator = str(spec["designator"])
            if designator in placed_sch:
                raise ValidationError(f"Duplicate designator: {designator}")
            part_name = str(spec["part"])
            value = spec.get("value")
            dev = api.lib_LibrariesList.standard_part_for_value(part_name, value)
            if not dev.lcsc_part and not dev.is_virtual:
                unassigned_parts.append(designator)
            sym = api.lib_LibrariesList.get_symbol(dev.symbol_uuid)
            comp = sch_doc.place_device(
                dev,
                sym,
                designator,
                x=20.0 + (idx % 5) * 30.0,
                y=20.0 + (idx // 5) * 25.0,
                value=str(value) if value is not None else None,
            )
            placed_sch[designator] = comp

        connected: dict[tuple[str, str], str] = {}
        for conn in connections_spec:
            net_name = str(conn["net"])
            flag_type = "GND" if net_name.upper() in {"GND", "AGND", "DGND", "PGND"} else "NET_LABEL"
            for des, pin_num in conn["pins"]:
                if des not in placed_sch:
                    raise NotFoundError(f"Component {des!r} not found for net {net_name!r}")
                if (des, pin_num) in connected:
                    raise ValidationError(f"{des}.{pin_num} already assigned to {connected[des, pin_num]}")
                connected[des, pin_num] = net_name
                pos = placed_sch[des].world_pin_position(pin_num)
                sch_doc.create_net_flag(net_name, pos.x, pos.y, flag_type=flag_type)

        eco_summary = api.sync_schematic_to_pcb(auto_place_missing=True)

        # The placer respects locked components. Restore the original lock flags before saving.
        components = {comp.designator: comp for comp in pcb_doc.list_primitives("component")}
        fixed = []
        for spec in components_spec:
            comp = components.get(spec["designator"])
            if comp is None:  # A virtual schematic part may have no PCB footprint.
                continue
            if spec.get("layer", comp.layer) != comp.layer:
                pcb_doc.flip_component(comp.uuid)
            if any(key in spec for key in ("x", "y", "rotation")):
                pcb_doc.move_component(
                    comp.uuid, spec.get("x", comp.x), spec.get("y", comp.y), rotation=spec.get("rotation")
                )
            if "x" in spec or "y" in spec:
                fixed.append(comp)
                comp.locked = True

        place_report = None
        if do_auto_place and len(fixed) < len(components):
            place_report = auto_place_components(pcb_doc, AutoPlaceConfig()).model_dump(mode="json")
        for comp in fixed:
            comp.locked = False

        route_report = None
        if do_auto_route:
            route_report = auto_route_board(pcb_doc, AutoRouteConfig()).model_dump(mode="json")

        erc_report = SCH_DRC().check(sch_doc, lib_registry=api.lib_LibrariesList)
        drc_report = PCB_DRC().check(pcb_doc)

        api.sync_active_to_project()
        saved_path, saved_format = _save_project_with_format(
            api.dmt_Project,
            info,
            out_path,
            target_format=target_format,
            overwrite=overwrite,
        )
        return {
            "ok": True,
            "name": proj_name,
            "output_path": str(saved_path),
            "format": saved_format,
            "eco": eco_summary,
            "unassigned_lcsc_parts": unassigned_parts,
            "auto_place": place_report,
            "auto_route": route_report,
            "erc_passed": erc_report.passed,
            "erc_errors": sum(1 for v in erc_report.violations if v.severity.value == "ERROR"),
            "erc_warnings": sum(1 for v in erc_report.violations if v.severity.value == "WARNING"),
            "drc_passed": drc_report.passed,
            "drc_errors": sum(1 for v in drc_report.violations if v.severity.value == "ERROR"),
            "drc_warnings": sum(1 for v in drc_report.violations if v.severity.value == "WARNING"),
            "remaining_airwires": len(pcb_doc.compute_ratsnest()),
        }

    def _tool_run_erc(self, args: dict[str, Any]) -> dict[str, Any]:
        path = Path(str(args["project_path"]))
        project, _, lib_reg, sch_docs, _ = load_project_bundle(path)
        try:
            report = SCH_DRC().check(sch_docs, lib_registry=lib_reg)
            return report.model_dump(mode="json")
        finally:
            project.close_project()

    def _tool_run_drc(self, args: dict[str, Any]) -> dict[str, Any]:
        path = Path(str(args["project_path"]))
        project, info, _, _, pcb_docs = load_project_bundle(path)
        try:
            entry, board = select_board(info, pcb_docs, args.get("board"))
            report = PCB_DRC().check(board)
            return {"board": entry.name, **report.model_dump(mode="json")}
        finally:
            project.close_project()

    def _tool_export_spice(self, args: dict[str, Any]) -> dict[str, Any]:
        path = Path(str(args["project_path"]))
        ground_mode = GroundTieMode(str(args.get("ground_mode", "strict")))
        analyses = [str(a) for a in (args.get("analyses") or [])]
        out_raw = args.get("output_path")

        project, info, lib_reg, sch_docs, _ = load_project_bundle(path)
        try:
            nl = SCH_Netlist().extract(sch_docs, lib_registry=lib_reg, schematic_name=info.name)
            spice_text = export_spice_netlist(
                nl,
                lib_registry=lib_reg,
                options=SpiceExportOptions(ground_mode=ground_mode, analyses=analyses),
            )
            validation = validate_spice_netlist(spice_text)
            saved_path: str | None = None
            if out_raw:
                dest = Path(str(out_raw))
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(spice_text, encoding="utf-8")
                saved_path = str(dest)
            return {
                "spice": spice_text,
                "output_path": saved_path,
                "validation": validation.model_dump(mode="json"),
            }
        finally:
            project.close_project()

    def _tool_autoroute(self, args: dict[str, Any]) -> dict[str, Any]:
        proj_path = Path(str(args["project_path"]))
        out_path = Path(str(args["output_path"]))
        overwrite = bool(args.get("overwrite", False))
        do_place = bool(args.get("auto_place", False))
        cfg = AutoRouteConfig(
            grid_mm=float(args.get("grid_mm", 0.25)),
            trace_width_mm=float(args.get("trace_width_mm", 0.20)),
            clearance_mm=float(args.get("clearance_mm", 0.20)),
        )
        project, info, _, _, pcb_docs = load_project_bundle(proj_path)
        try:
            entry, board = select_board(info, pcb_docs, args.get("board"))
            place_rep = auto_place_components(board).model_dump(mode="json") if do_place else None
            route_rep = auto_route_board(board, cfg).model_dump(mode="json")
            project.update_board_data(entry.uuid, board.to_dict())
            saved_path, saved_format = _save_project_with_format(
                project, info, out_path, target_format="auto", overwrite=overwrite
            )
            return {
                "board": entry.name,
                "output_path": str(saved_path),
                "format": saved_format,
                "auto_place": place_rep,
                "auto_route": route_rep,
            }
        finally:
            project.close_project()

    def _tool_length_tuning(self, args: dict[str, Any]) -> dict[str, Any]:
        proj_path = Path(str(args["project_path"]))
        project, info, _, _, pcb_docs = load_project_bundle(proj_path)
        try:
            entry, board = select_board(info, pcb_docs, args.get("board"))
            measured: dict[str, Any] = {}
            for net_name in args.get("measure_nets") or []:
                measured[str(net_name)] = measure_net_length(board, str(net_name)).model_dump(mode="json")

            diff_report = None
            raw_pairs = args.get("diff_pairs")
            if raw_pairs:
                specs = [DiffPairSpec.model_validate(item) for item in raw_pairs]
                diff_report = check_diff_pairs(board, specs).model_dump(mode="json")

            match_report = None
            raw_groups = args.get("match_groups")
            if raw_groups:
                groups = [LengthMatchGroup.model_validate(item) for item in raw_groups]
                match_report = check_matched_lengths(board, groups).model_dump(mode="json")

            tune_report = None
            saved_path: str | None = None
            if args.get("tune_net") and args.get("target_length_mm") is not None:
                res = tune_net_length(
                    board,
                    str(args["tune_net"]),
                    float(args["target_length_mm"]),
                    MeanderConfig(),
                )
                tune_report = res.model_dump(mode="json")
                if args.get("output_path"):
                    project.update_board_data(entry.uuid, board.to_dict())
                    dest, _ = _save_project_with_format(
                        project,
                        info,
                        Path(str(args["output_path"])),
                        target_format="auto",
                        overwrite=args.get("overwrite", False),
                    )
                    saved_path = str(dest)

            return {
                "board": entry.name,
                "measured": measured,
                "diff_pairs": diff_report,
                "match_groups": match_report,
                "tune": tune_report,
                "output_path": saved_path,
            }
        finally:
            project.close_project()

    def _tool_panelize(self, args: dict[str, Any]) -> dict[str, Any]:
        proj_path = Path(str(args["project_path"]))
        out_path = Path(str(args["output_path"]))
        overwrite = bool(args.get("overwrite", False))
        cfg = PanelConfig(
            rows=int(args.get("rows", 2)),
            cols=int(args.get("cols", 2)),
            separation_mode=PanelSeparationMode(str(args.get("mode", "vcut"))),
            rail_width_mm=float(args.get("rail_width_mm", 5.0)),
            spacing_x_mm=float(args.get("spacing_x_mm", 0.0)),
            spacing_y_mm=float(args.get("spacing_y_mm", 0.0)),
        )
        project, info, _, _, pcb_docs = load_project_bundle(proj_path)
        try:
            entry, board = select_board(info, pcb_docs, args.get("board"))
            panel_doc, panel_rep = panelize_board(board, cfg)
            project.update_board_data(entry.uuid, panel_doc.to_dict())
            saved_path, saved_format = _save_project_with_format(
                project, info, out_path, target_format="auto", overwrite=overwrite
            )
            return {
                "board": entry.name,
                "output_path": str(saved_path),
                "format": saved_format,
                "panel": panel_rep.model_dump(mode="json"),
            }
        finally:
            project.close_project()

    def _tool_export_and_verify_mfg(self, args: dict[str, Any]) -> dict[str, Any]:
        out_dir = Path(str(args["output_dir"]))
        verify_only = bool(args.get("verify_only", False))
        rules = DfmRules(
            min_aperture_mm=float(args.get("min_aperture_mm", 0.08)),
            min_drill_mm=float(args.get("min_drill_mm", 0.15)),
        )
        exported_files: list[str] = []
        if not verify_only:
            proj_raw = args.get("project_path")
            if not proj_raw:
                raise ValidationError("project_path is required when verify_only is False.")
            project, info, _, _, pcb_docs = load_project_bundle(Path(str(proj_raw)))
            try:
                _, board = select_board(info, pcb_docs, args.get("board"))
                written = PCB_ManufactureData().export_all(board, out_dir)
                exported_files = sorted(written.keys())
            finally:
                project.close_project()
        dfm_report = verify_manufacturing_dir(out_dir, rules=rules)
        return {
            "output_dir": str(out_dir),
            "exported_files": exported_files,
            "dfm": dfm_report.model_dump(mode="json"),
        }

    def _tool_export_step(self, args: dict[str, Any]) -> dict[str, Any]:
        proj_path = Path(str(args["project_path"]))
        out_path = Path(str(args["output_path"]))
        opts = StepExportOptions(
            board_thickness_mm=float(args.get("board_thickness_mm", 1.6)),
            include_components=bool(args.get("include_components", True)),
            output_path=out_path,
        )
        project, info, _, _, pcb_docs = load_project_bundle(proj_path)
        try:
            entry, board = select_board(info, pcb_docs, args.get("board"))
            step_text, export_rep = export_board_step(board, opts)
            val_rep = validate_step_text(step_text)
            return {
                "board": entry.name,
                "export": export_rep.model_dump(mode="json"),
                "validation": val_rep.model_dump(mode="json"),
            }
        finally:
            project.close_project()

    def _tool_quote_bom(self, args: dict[str, Any]) -> dict[str, Any]:
        proj_path = Path(str(args["project_path"]))
        qty = int(args.get("boards_qty", 10))
        out_csv = args.get("output_csv")
        project, _, lib_reg, sch_docs, pcb_docs = load_project_bundle(proj_path)
        try:
            bom_rows = extract_project_bom_rows(sch_docs, pcb_docs, lib_reg)
            client = LcscPricingClient()
            report = client.quote_bom(bom_rows, boards_qty=qty)
            csv_path: str | None = None
            if out_csv:
                dest = Path(str(out_csv))
                client.export_quote_csv(report, output_path=dest)
                csv_path = str(dest)
            return {
                "output_csv": csv_path,
                "quote": report.model_dump(mode="json"),
            }
        finally:
            project.close_project()

    def _tool_live_desktop(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args["action"])
        timeout = float(args.get("timeout", 10.0))

        with LiveEdaClient(base_url=self._bridge_url, token=self._token, timeout=timeout) as client:
            if action == "health":
                return client.health().model_dump(mode="json")
            if action == "ping":
                return client.ping().model_dump(mode="json")
            if action == "project_info":
                proj = client.get_project_info()
                return {"project": proj.model_dump(mode="json") if proj else None}
            if action == "current_doc":
                doc = client.get_current_document()
                return {"document": doc.model_dump(mode="json") if doc else None}
            if action == "toast":
                return client.toast(str(args.get("message") or ""))
            if action == "selected":
                domain = str(args.get("domain", "pcb"))
                if domain == "sch":
                    return {"domain": "sch", "ids": client.sch.get_selected_ids()}
                return {"domain": "pcb", "ids": client.pcb.get_selected_ids()}
            if action == "sync_project":
                proj_raw = args.get("project_path")
                if not proj_raw:
                    raise ValidationError("project_path is required for sync_project.")
                res = client.sync_project(str(proj_raw), mode=args.get("mode", "upsert"))
                return res.model_dump(mode="json")
            if action == "run_drc":
                domain = str(args.get("domain", "pcb"))
                if domain == "sch":
                    return client.sch.check_drc().model_dump(mode="json")
                return client.pcb.check_drc().model_dump(mode="json")
            if action == "export":
                kind = str(args.get("export_kind") or "gerber")
                if "output_path" not in args:
                    raise ValidationError("output_path is required for desktop export.")
                out_path = Path(args["output_path"])
                exporters = {
                    "gerber": lambda: client.pcb.export_gerber(output_path=out_path),
                    "bom": lambda: client.pcb.export_bom(output_path=out_path),
                    "cpl": lambda: client.pcb.export_pick_and_place(output_path=out_path),
                    "pdf": lambda: client.pcb.export_pdf(output_path=out_path),
                    "step": lambda: client.pcb.export_step(output_path=out_path),
                    "dxf": lambda: client.pcb.export_dxf(output_path=out_path),
                    "ipc_netlist": lambda: client.pcb.export_ipc_netlist(output_path=out_path),
                    "sch_bom": lambda: client.sch.export_bom(output_path=out_path),
                    "sch_netlist": lambda: client.sch.export_netlist(output_path=out_path),
                    "sch_pdf": lambda: client.sch.export_pdf(output_path=out_path),
                    "sch_png": lambda: client.sch.export_png(output_path=out_path),
                    "sch_svg": lambda: client.sch.export_svg(output_path=out_path),
                }
                fn = exporters.get(kind)
                if fn is None:
                    raise ValidationError(f"Unsupported export_kind: {kind!r}")
                exp = fn()
                return {
                    "name": exp.name,
                    "mime_type": exp.mime_type,
                    "size": exp.size,
                    "saved_path": exp.saved_path,
                }
            raise ValidationError(f"Unsupported live action: {action!r}")

    # ------------------------------------------------------------------
    # MCP JSON-RPC 2.0 router & stdio transport
    # ------------------------------------------------------------------

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        """Process a single parsed JSON-RPC 2.0 MCP message."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _rpc_error(None, -32600, "Invalid Request")
        method = msg.get("method")
        req_id = msg.get("id")
        if "id" in msg and type(req_id) not in (str, int):
            return _rpc_error(None, -32600, "Invalid request ID")
        if not isinstance(method, str) or not method:
            return _rpc_error(req_id, -32600, "Invalid Request: missing method")
        if "id" not in msg:
            return None  # Notifications never execute tools or produce a response.
        params = msg.get("params", {})
        if not isinstance(params, dict) or not isinstance(params.get("_meta", {}), dict):
            return _rpc_error(req_id, -32602, "Invalid params: expected object")

        version = params.get("_meta", {}).get("io.modelcontextprotocol/protocolVersion")
        if version is not None and version != _MODERN_VERSION:
            return _rpc_error(req_id, -32022, "Unsupported protocol version", {
                "supported": list(SUPPORTED_PROTOCOL_VERSIONS), "requested": version,
            })

        def success(result: dict[str, Any]) -> dict[str, Any]:
            if version or method == "server/discover":
                result["resultType"] = "complete"
                if method == "server/discover" or method.endswith("/list"):
                    result.update(cacheScope="private", ttlMs=0)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        info = {"name": _SERVER_NAME, "version": __version__}
        capabilities = {"tools": {"listChanged": False}, "resources": {"listChanged": False}}
        if method == "server/discover":
            return success({
                "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
                "capabilities": capabilities,
                "_meta": {"io.modelcontextprotocol/serverInfo": info},
            })
        if method == "initialize":
            requested = params.get("protocolVersion")
            if not isinstance(requested, str):
                return _rpc_error(req_id, -32602, "Missing protocolVersion")
            return success({
                "protocolVersion": requested if requested in _LEGACY_VERSIONS else DEFAULT_PROTOCOL_VERSION,
                "capabilities": capabilities,
                "serverInfo": info,
            })
        if method == "ping":
            return success({})
        if method == "tools/list":
            return success({"tools": self.list_tools()})
        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or tool_name not in self._validators:
                return _rpc_error(req_id, -32602, f"Unknown tool: {tool_name}")
            tool_args = params.get("arguments", {})
            if not isinstance(tool_args, dict):
                return _rpc_error(req_id, -32602, "Invalid params: arguments must be an object")
            return success(self.call_tool(tool_name, tool_args))
        if method == "resources/list":
            return success({"resources": self.list_resources()})
        if method == "resources/templates/list":
            return success({"resourceTemplates": []})
        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                return _rpc_error(req_id, -32602, "Invalid params: missing resource uri")
            try:
                return success(self.read_resource(uri))
            except NotFoundError as exc:
                return _rpc_error(req_id, -32002, exc.message, {"uri": uri})
        return _rpc_error(req_id, -32601, f"Method not found: {method}")

    def _write_message(self, out: BinaryIO, payload: dict[str, Any], *, framed: bool) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if framed:
            header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
            out.write(header + encoded)
        else:
            out.write(encoded + b"\n")
        out.flush()

    def run_stdio(self, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> None:
        """Serve MCP JSON-RPC 2.0 over stdio supporting both NDJSON and Content-Length framing."""
        in_stream = stdin if stdin is not None else sys.stdin.buffer
        out_stream = stdout if stdout is not None else sys.stdout.buffer
        try:
            while True:
                line = in_stream.readline(_MAX_FRAMED_BYTES + 1)
                if len(line) > _MAX_FRAMED_BYTES:
                    self._write_message(out_stream, _rpc_error(None, -32600, "Message too large"), framed=False)
                    while line and not line.endswith(b"\n"):
                        line = in_stream.readline(65536)
                    continue
                if not line:
                    break
                stripped = line.strip()
                if not stripped:
                    continue

                framed = False
                if stripped.lower().startswith(b"content-length:"):
                    framed = True
                    try:
                        length = int(stripped.split(b":", 1)[1].strip())
                    except ValueError:
                        self._write_message(out_stream, _rpc_error(None, -32700, "Invalid Content-Length"), framed=True)
                        continue
                    if length < 0 or length > _MAX_FRAMED_BYTES:
                        self._write_message(out_stream, _rpc_error(None, -32600, "Invalid frame size"), framed=True)
                        return
                    # Consume headers until blank line
                    while True:
                        hdr = in_stream.readline(8193)
                        if len(hdr) > 8192:
                            return
                        if not hdr or hdr in (b"\r\n", b"\n"):
                            break
                    raw_bytes = in_stream.read(length)
                    if len(raw_bytes) != length:
                        break
                else:
                    raw_bytes = stripped

                try:
                    msg = json.loads(raw_bytes.decode("utf-8"))
                    # Reject nonfinite numbers and lone surrogates before invoking a tool.
                    json.dumps(msg, allow_nan=False, ensure_ascii=False).encode("utf-8")
                except (ValueError, RecursionError) as exc:
                    self._write_message(out_stream, _rpc_error(None, -32700, f"Parse error: {exc}"), framed=framed)
                    continue

                try:
                    response = self.handle_message(msg)
                except Exception as exc:
                    # One malformed project must not take down the client's stdio process.
                    req_id = msg.get("id") if isinstance(msg, dict) else None
                    response = _rpc_error(req_id, -32603, f"Internal error: {type(exc).__name__}")
                if response is not None:
                    self._write_message(out_stream, response, framed=framed)
        except (KeyboardInterrupt, BrokenPipeError):
            return


def main(argv: Sequence[str] | None = None) -> int:
    """Standalone console entrypoint (`jlceda-mcp` / `python -m jlceda.mcp_server`)."""
    parser = argparse.ArgumentParser(description="jlceda standard MCP JSON-RPC 2.0 stdio server")
    parser.add_argument(
        "--bridge-url",
        default=_DEFAULT_BRIDGE_URL,
        help="Default local EasyEDA Pro RPC bridge URL for jlceda_live_desktop.",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Optional Bearer token (defaults to JLCEDA_BRIDGE_TOKEN env var).",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--print-config", action="store_true", help="Print mcpServers JSON for this interpreter.")
    modes.add_argument(
        "--list-tools",
        action="store_true",
        help="Print available MCP tool schemas as JSON and exit.",
    )
    ns = parser.parse_args(list(argv) if argv is not None else None)
    try:
        server = JlcEdaMcpServer(bridge_url=ns.bridge_url, token=ns.token)
    except ValueError as exc:
        parser.error(str(exc))
    if ns.list_tools or ns.print_config:
        payload = server.list_tools() if ns.list_tools else server.client_config()
        sys.stdout.buffer.write(
            (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        )
        sys.stdout.buffer.flush()
        return 0
    server.run_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
