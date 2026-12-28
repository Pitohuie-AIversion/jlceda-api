"""Pure-Python standard Model Context Protocol (MCP) JSON-RPC 2.0 stdio server for jlceda."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import signal
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any, BinaryIO, Literal
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

from jlceda._mcp_tools import tool_definitions
from jlceda._project_io import extract_project_bom_rows, load_project_bundle, project_summary, select_board
from jlceda._version import __version__
from jlceda.catalog import INTERFACE_CATALOG, get_interface_catalog, verify_manifest
from jlceda.core.errors import BridgeError, ConflictError, JlcEdaError, NotFoundError, ValidationError
from jlceda.core.geometry import (
    BBox,
    Point2D,
    distance_point_to_point,
    distance_point_to_segment,
    distance_segment_to_segment,
    rotate_point,
)
from jlceda.dmt.models import DMT_ProjectInfo
from jlceda.dmt.native import (
    ArchiveFormat,
    convert_project,
    detect_archive_format,
    write_native_project,
)
from jlceda.dmt.project import DMT_Project
from jlceda.eda import EdaAPI
from jlceda.lib.lcsc_online import LcscOnlineClient, normalize_lcsc_part
from jlceda.lib.lcsc_pricing import LcscPricingClient
from jlceda.lib.models import (
    LIB_Classification,
    LIB_Device,
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_Symbol,
    PadShape,
    PadType,
)
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.lib.templates import (
    build_footprint_from_template,
    build_grid_symbol,
    normalize_template_name,
)
from jlceda.live.client import LiveEdaClient
from jlceda.pcb.autoroute import (
    AutoPlaceConfig,
    AutoRouteConfig,
    auto_place_components,
    auto_route_board,
)
from jlceda.pcb.dfm_deep import (
    DeepDfmRules,
    FabCapabilityProfile,
    PCB_DfmReviewer,
    format_prototype_review_markdown,
)
from jlceda.pcb.dfm_verify import DfmRules, verify_manufacturing_dir
from jlceda.pcb.document import PCB_Document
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
from jlceda.pcb.primitives import PCB_PrimitiveComponent
from jlceda.pcb.step_export import (
    StepExportOptions,
    export_board_step,
    inspect_step_summary,
    validate_step_text,
)
from jlceda.pcb.viewer import BoardViewerOptions, export_board_viewer
from jlceda.sch.viewer import SchematicViewerOptions, export_schematic_viewer
from jlceda.sch.erc import SCH_DRC
from jlceda.sch.netlist import SCH_Netlist
from jlceda.sch.primitives import SCH_PrimitiveComponent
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
SCH_GRID_MM = 2.54
SCH_STUB_LEN_MM = 5.08
_POWER_RAIL_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?V\d*(?:_[A-Z0-9_]+)?$")
_GND_EXACT_NAMES = frozenset(
    {"GND", "AGND", "DGND", "PGND", "VSS", "AVSS", "DVSS", "EARTH", "GND_EARTH"}
)
_POWER_PREFIXES = (
    "VCC",
    "VDD",
    "VBUS",
    "VBAT",
    "VSYS",
    "VIN",
    "VOUT",
    "AVCC",
    "DVCC",
    "AVDD",
    "DVDD",
    "PVDD",
)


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
    if name in {"jlceda_fetch_lcsc_part", "jlceda_fetch_lcsc_footprint"}:
        if "output_path" in args and not args.get("project_path"):
            raise ValidationError("output_path requires project_path.")
        if "output_path" in args:
            suffix = Path(str(args["output_path"])).suffix.lower()
            if suffix not in (".epro", ".epro2"):
                raise ValidationError("Use .epro for SDK or native V2 and .epro2 for native V3.")
        elif args.get("project_path"):
            proj_path = Path(str(args["project_path"]))
            is_readonly_suffix = proj_path.suffix.lower() in (".eprj2", ".eprj3")
            is_readonly_fmt = False
            if not is_readonly_suffix and proj_path.exists():
                try:
                    is_readonly_fmt = detect_archive_format(proj_path) in (
                        ArchiveFormat.NATIVE_EPRJ2,
                        ArchiveFormat.NATIVE_EPRJ3,
                    )
                except JlcEdaError:
                    is_readonly_fmt = False
            if is_readonly_suffix or is_readonly_fmt:
                raise ValidationError(
                    "Cannot write in-place to read-only .eprj2/.eprj3 project; specify output_path (.epro or .epro2)."
                )
            if not args.get("overwrite"):
                raise ConflictError(
                    f"Output exists: {proj_path}. Specify output_path or explicitly set overwrite=true."
                )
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
    if name == "jlceda_export_and_verify_mfg" and "report_path" in args:
        if not args.get("deep"):
            raise ValidationError("report_path requires deep=True.")
        rpt_path = Path(str(args["report_path"]))
        if rpt_path.suffix.lower() not in (".md", ".markdown", ".json"):
            raise ValidationError("report_path must use a .md, .markdown, or .json extension.")
        if rpt_path.is_symlink() or (rpt_path.exists() and not args.get("overwrite")):
            raise ConflictError(
                f"Output exists: {rpt_path}. Choose a new path or explicitly set overwrite=true."
            )
    if name in ("jlceda_export_viewer", "jlceda_export_sch_viewer"):
        out_raw = args.get("output_path")
        if out_raw is not None:
            dest = Path(str(out_raw))
            if dest.suffix.lower() not in (".html", ".htm"):
                raise ValidationError("output_path must use a .html or .htm extension.")
            if dest.is_symlink():
                raise ConflictError(
                    f"Output exists: {dest}. Choose a new path or explicitly set overwrite=true."
                )
            if dest.is_dir():
                raise ValidationError(
                    f"output_path must be a file path, not a directory: {dest}"
                )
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


def _replace_with_retry(src: Path, dst: Path, *, retries: int = 5, delay: float = 0.05) -> None:
    last_exc: OSError | None = None
    for attempt in range(max(1, retries)):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(delay * (attempt + 1))
    if last_exc is not None:
        raise last_exc


def _classify_net_flag_type(net_name: str) -> Literal["GND", "POWER", "NET_LABEL"]:
    upper = net_name.strip().upper()
    if (
        upper in _GND_EXACT_NAMES
        or upper.startswith("GND")
        or upper.endswith("GND")
        or upper.endswith("VSS")
    ):
        return "GND"
    if upper.startswith(_POWER_PREFIXES) or _POWER_RAIL_RE.match(upper) is not None:
        return "POWER"
    return "NET_LABEL"


def _recommended_lceda_projects_dir() -> str:
    candidates = (
        Path(r"X:\Users\Administrator\Documents\LCEDA-Pro\projects"),
        Path.home() / "Documents" / "LCEDA-Pro" / "projects",
    )
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return str(candidates[1])


def _is_in_lceda_allowed_roots(path: Path) -> bool:
    resolved = path.resolve(strict=False)
    for candidate in (path, resolved):
        parts_lower = [p.lower() for p in candidate.parts]
        for idx, part in enumerate(parts_lower[:-1]):
            if part == "example-projects":
                return True
            if part == "projects" and idx > 0 and parts_lower[idx - 1] == "lceda-pro":
                return True
    return False


def _assess_desktop_import_path(output_path: Path, saved_format: str) -> dict[str, Any]:
    recommended_dir = _recommended_lceda_projects_dir()
    in_allowed_root = _is_in_lceda_allowed_roots(output_path)
    is_epro2 = saved_format == ArchiveFormat.NATIVE_EPRO2.value
    desktop_import_ready = is_epro2 and in_allowed_root
    if desktop_import_ready:
        hint = (
            "Ready for LCEDA-Pro 4.1.128 desktop import "
            "(.epro2 saved inside LCEDA-Pro allowed-roots)."
        )
    elif not is_epro2 and not in_allowed_root:
        hint = (
            f"For LCEDA-Pro 4.1.128 desktop import (/api/client/readFileSync), save as .epro2 "
            f"inside {recommended_dir!r}; external paths return 'outside-allowed-roots'."
        )
    elif not is_epro2:
        hint = (
            f"Path is inside LCEDA-Pro allowed-roots, but saved format is {saved_format!r}; "
            "use .epro2 (target_format='epro2') for direct LCEDA-Pro 4.1.128 desktop import."
        )
    else:
        hint = (
            f"Saved as .epro2 outside LCEDA-Pro allowed-roots; LCEDA-Pro 4.1.128 "
            f"/api/client/readFileSync only reads files inside {recommended_dir!r} "
            "(or example-projects\\) and returns 'outside-allowed-roots' for external paths."
        )
    return {
        "desktop_import_ready": desktop_import_ready,
        "recommended_desktop_dir": recommended_dir,
        "desktop_path_hint": hint,
    }


def _detect_min_component_pad_pitch(board: PCB_Document) -> float | None:
    min_pitch: float | None = None
    for comp in board.list_primitives("component"):
        if not isinstance(comp, PCB_PrimitiveComponent) or len(comp.pads) < 2:
            continue
        centers = [comp.world_pad_position(pad.pad_number) for pad in comp.pads]
        for i in range(len(centers)):
            for j in range(i + 1, len(centers)):
                dist = distance_point_to_point(centers[i], centers[j])
                if dist > 1e-6 and (min_pitch is None or dist < min_pitch):
                    min_pitch = dist
    return min_pitch


def _symbol_body_bounds(
    comp: SCH_PrimitiveComponent,
    sym: LIB_Symbol,
) -> tuple[float, float, float, float] | None:
    origin = Point2D(x=0.0, y=0.0)
    rect_xs: list[float] = []
    rect_ys: list[float] = []
    for item in sym.graphics:
        if isinstance(item, dict) and item.get("type") == "rect":
            for gx, gy in (
                (float(item["x1"]), float(item["y1"])),
                (float(item["x2"]), float(item["y2"])),
                (float(item["x1"]), float(item["y2"])),
                (float(item["x2"]), float(item["y1"])),
            ):
                pt = rotate_point(Point2D(x=gx, y=gy), origin, comp.rotation, mirrored=comp.mirrored)
                rect_xs.append(comp.x + pt.x)
                rect_ys.append(comp.y + pt.y)
    if rect_xs and rect_ys:
        return (min(rect_xs), min(rect_ys), max(rect_xs), max(rect_ys))
    if not sym.pins:
        return None
    w_pins = [comp.world_pin_position(p.pin_number) for p in sym.pins]
    min_x = min(p.x for p in w_pins)
    max_x = max(p.x for p in w_pins)
    min_y = min(p.y for p in w_pins)
    max_y = max(p.y for p in w_pins)
    if max_x - min_x > 4.0 and max_y - min_y > 2.0:
        return (min_x + 2.54, min_y, max_x - 2.54, max_y)
    if max_x - min_x > 4.0:
        return (min_x + 2.54, comp.y - 1.0, max_x - 2.54, comp.y + 1.0)
    return None


def _segment_hits_box(
    a: Point2D,
    b: Point2D,
    box: tuple[float, float, float, float],
) -> bool:
    bx0, by0, bx1, by1 = box
    if bx1 <= bx0 or by1 <= by0:
        return False
    if bx0 - 0.1 <= b.x <= bx1 + 0.1 and by0 - 0.1 <= b.y <= by1 + 0.1:
        return True
    mid_x = 0.5 * (a.x + b.x)
    mid_y = 0.5 * (a.y + b.y)
    if bx0 + 0.05 <= mid_x <= bx1 - 0.05 and by0 + 0.05 <= mid_y <= by1 - 0.05:
        return True
    # Check against inner shrunk box so pins touching the boundary are allowed while crossing through body is blocked
    ix0, iy0, ix1, iy1 = bx0 + 0.1, by0 + 0.1, bx1 - 0.1, by1 - 0.1
    if ix1 > ix0 and iy1 > iy0:
        corners = (
            Point2D(x=ix0, y=iy0),
            Point2D(x=ix1, y=iy0),
            Point2D(x=ix1, y=iy1),
            Point2D(x=ix0, y=iy1),
        )
        for i in range(4):
            if distance_segment_to_segment(a, b, corners[i], corners[(i + 1) % 4]) <= 1e-4:
                return True
    return False


class JlcEdaMcpServer:
    """Standard Model Context Protocol (MCP) JSON-RPC 2.0 server wrapping jlceda."""

    def __init__(
        self,
        *,
        bridge_url: str = _DEFAULT_BRIDGE_URL,
        token: str | None = None,
        custom_parts_path: Path | str | None = None,
        online_client: LcscOnlineClient | None = None,
    ) -> None:
        url = urlsplit(bridge_url)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.query or url.fragment):
            raise ValueError("Use a bridge URL with no credentials, query or fragment.")
        self._bridge_url = bridge_url.rstrip("/")
        if token is None:
            token = os.environ.get("JLCEDA_BRIDGE_TOKEN")
        self._token = (token or "").strip() or None
        self._online_client: LcscOnlineClient | None = online_client

        raw_custom = (
            custom_parts_path
            if custom_parts_path is not None
            else os.environ.get("JLCEDA_CUSTOM_PARTS_PATH")
        )
        clean_custom = str(raw_custom).strip() if raw_custom is not None else ""
        self._custom_parts_path: Path | None = Path(clean_custom) if clean_custom else None
        self._lib_lock = threading.Lock()
        self._custom_library = LIB_LibrariesList(include_standard_parts=False)
        if self._custom_parts_path is not None and self._custom_parts_path.is_file():
            self._load_custom_parts_locked()

        self._handlers = {
            "jlceda_catalog": self._tool_catalog,
            "jlceda_verify_manifest": self._tool_verify_manifest,
            "jlceda_search_parts": self._tool_search_parts,
            "jlceda_fetch_lcsc_part": self._tool_fetch_lcsc_part,
            "jlceda_fetch_lcsc_footprint": self._tool_fetch_lcsc_footprint,
            "jlceda_define_part": self._tool_define_part,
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
            "jlceda_export_viewer": self._tool_export_viewer,
            "jlceda_export_sch_viewer": self._tool_export_sch_viewer,
            "jlceda_quote_bom": self._tool_quote_bom,
            "jlceda_live_desktop": self._tool_live_desktop,
        }
        self._tool_defs = tool_definitions()
        self._validators = {
            tool["name"]: Draft202012Validator(tool["inputSchema"]) for tool in self._tool_defs
        }

    def _load_custom_parts_locked(self) -> None:
        if self._custom_parts_path is None:
            return
        raw_text = self._custom_parts_path.read_text(encoding="utf-8")
        if not raw_text.strip():
            return
        try:
            data = json.loads(raw_text)
        except ValueError as exc:
            raise ValidationError(
                f"Invalid JSON in custom parts file {self._custom_parts_path}: {exc}",
                details={"path": str(self._custom_parts_path)},
            ) from exc
        self._custom_library.import_library(data, overwrite=True)

    def _save_custom_parts_locked(self) -> None:
        if self._custom_parts_path is None:
            return
        dest = self._custom_parts_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            self._custom_library.export_library(),
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
        fd, tmp_name = tempfile.mkstemp(
            dir=str(dest.parent),
            prefix=f".{dest.stem}_",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            _replace_with_retry(tmp_path, dest)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

    def client_config(self) -> dict[str, Any]:
        """Generate a client entry for this interpreter without embedding credentials."""
        args = ["mcp"] if getattr(sys, "frozen", False) else ["-m", "jlceda.mcp_server"]
        if self._bridge_url != _DEFAULT_BRIDGE_URL:
            args.extend(["--bridge-url", self._bridge_url])
        return {"mcpServers": {"jlceda": {"command": sys.executable, "args": args}}}

    def http_client_config(
        self,
        *,
        url: str = "http://127.0.0.1:8766/mcp",
        require_auth: bool = True,
    ) -> dict[str, Any]:
        """Generate a Streamable HTTP client config entry without embedding raw secret tokens."""
        entry: dict[str, Any] = {
            "type": "streamable-http",
            "url": url,
        }
        if require_auth:
            entry["headers"] = {"Authorization": "Bearer ${JLCEDA_MCP_TOKEN}"}
        return {"mcpServers": {"jlceda": entry}}

    def list_tools(self) -> list[dict[str, Any]]:
        """Return all registered MCP tool definitions."""
        return deepcopy(self._tool_defs)

    def list_resources(self) -> list[dict[str, Any]]:
        """Return exposed read-only MCP resources."""
        return [
            {
                "uri": "jlceda://catalog",
                "name": "jlceda API Catalog",
                "description": f"Full machine-readable catalog of all {len(INTERFACE_CATALOG)} jlceda design interfaces.",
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
        builtin_lib = LIB_LibrariesList(include_standard_parts=True)
        cls_raw = args.get("classification")
        cls_filter = LIB_Classification(cls_raw.upper()) if cls_raw else None
        query = str(args.get("query") or "")
        lcsc_part = args.get("lcsc_part")
        limit = int(args.get("limit", 50))

        items: list[dict[str, Any]] = []
        seen_names: set[str] = set()

        with self._lib_lock:
            custom_devices = self._custom_library.search(
                query=query,
                classification=cls_filter,
                lcsc_part=lcsc_part,
                limit=limit,
            )
            for dev in custom_devices:
                sym = self._custom_library.get_symbol(dev.symbol_uuid)
                seen_names.add(dev.name)
                items.append(
                    {
                        "name": dev.name,
                        "uuid": dev.uuid,
                        "source": "custom",
                        "classification": dev.classification.value,
                        "lcsc_part": dev.lcsc_part,
                        "mpn": dev.mpn,
                        "is_virtual": dev.is_virtual,
                        "default_value": dev.attributes.get("value"),
                        "pins": [p.pin_number for p in sym.pins],
                    }
                )

        if len(items) < limit:
            builtin_devices = builtin_lib.search(
                query=query,
                classification=cls_filter,
                lcsc_part=lcsc_part,
                limit=limit,
            )
            for dev in builtin_devices:
                if dev.name in seen_names:
                    continue
                sym = builtin_lib.get_symbol(dev.symbol_uuid)
                items.append(
                    {
                        "name": dev.name,
                        "uuid": dev.uuid,
                        "source": "builtin",
                        "classification": dev.classification.value,
                        "lcsc_part": dev.lcsc_part,
                        "mpn": dev.mpn,
                        "is_virtual": dev.is_virtual,
                        "default_value": dev.attributes.get("value"),
                        "pins": [p.pin_number for p in sym.pins],
                    }
                )
                if len(items) >= limit:
                    break

        return {"count": len(items), "parts": items} if not args.get("include_online") else {
            "count": len(items),
            "parts": items,
            **self._search_online_parts(
                query=query,
                lcsc_part=lcsc_part,
                online_limit=int(args.get("online_limit", 10)),
                timeout=float(args.get("timeout", 10.0)),
            ),
        }

    def _get_online_client(self, timeout: float = 10.0) -> LcscOnlineClient:
        if self._online_client is not None:
            return self._online_client
        return LcscOnlineClient(timeout=timeout)

    def _search_online_parts(
        self,
        *,
        query: str,
        lcsc_part: str | None,
        online_limit: int,
        timeout: float,
    ) -> dict[str, Any]:
        online_query = query.strip() or (str(lcsc_part).strip() if lcsc_part else "")
        if not online_query:
            return {"online_count": 0, "online_parts": []}
        hits = self._get_online_client(timeout).search(online_query, limit=online_limit)
        online_items = [hit.model_dump(mode="json") for hit in hits]
        return {"online_count": len(online_items), "online_parts": online_items}

    def _save_project_preserving_format(
        self,
        project: DMT_Project,
        info: DMT_ProjectInfo,
        source_format: ArchiveFormat,
        dest: Path,
    ) -> tuple[Path, str]:
        dest_suffix = dest.suffix.lower()
        if dest_suffix == ".epro2":
            rep = write_native_project(
                info,
                dest,
                target_format=ArchiveFormat.NATIVE_EPRO2,
                overwrite=True,
            )
            return Path(rep.output_path), rep.target_format.value
        if source_format == ArchiveFormat.NATIVE_EPRO_V2:
            rep = write_native_project(
                info,
                dest,
                target_format=ArchiveFormat.NATIVE_EPRO_V2,
                overwrite=True,
            )
            return Path(rep.output_path), rep.target_format.value
        return project.save_project(dest, overwrite=True), ArchiveFormat.JLCEDA_EPRO.value

    def _tool_fetch_lcsc_part(self, args: dict[str, Any]) -> dict[str, Any]:
        lcsc_part = str(args["lcsc_part"]).strip()
        include_pricing = bool(args.get("include_pricing", True))
        import_to_custom = bool(args.get("import_to_custom_library", False))
        overwrite = bool(args.get("overwrite", False))
        timeout = float(args.get("timeout", 10.0))

        bundle = self._get_online_client(timeout).fetch_component(
            lcsc_part,
            include_pricing=include_pricing,
        )

        if import_to_custom:
            with self._lib_lock:
                backup = self._custom_library.export_library()
                try:
                    self._custom_library.import_lcsc_bundle(bundle, overwrite=overwrite)
                    self._save_custom_parts_locked()
                except Exception:
                    self._custom_library = LIB_LibrariesList(include_standard_parts=False)
                    self._custom_library.import_library(backup, overwrite=True)
                    raise

        saved_path_str: str | None = None
        saved_format: str | None = None
        proj_raw = args.get("project_path")
        if proj_raw:
            proj_path = Path(str(proj_raw))
            project, info, lib_reg, _, _ = load_project_bundle(proj_path)
            try:
                source_format = detect_archive_format(proj_path)
                lib_reg.import_lcsc_bundle(bundle, overwrite=overwrite)
                info.libraries = lib_reg.export_library()
                dest = Path(str(args["output_path"])) if args.get("output_path") else proj_path
                saved_path, saved_format = self._save_project_preserving_format(
                    project, info, source_format, dest
                )
                saved_path_str = str(saved_path)
            finally:
                project.close_project()

        return {
            "ok": True,
            "lcsc_part": bundle.lcsc_part,
            "title": bundle.title,
            "device_name": bundle.device.name,
            "device_uuid": bundle.device.uuid,
            "symbol_name": bundle.symbol.name,
            "symbol_uuid": bundle.symbol.uuid,
            "footprint_name": bundle.footprint.name if bundle.footprint is not None else None,
            "footprint_uuid": bundle.footprint.uuid if bundle.footprint is not None else None,
            "mpn": bundle.mpn,
            "manufacturer": bundle.manufacturer,
            "description": bundle.description,
            "package": bundle.package,
            "classification": bundle.classification.value,
            "jlcpcb_part_class": bundle.jlcpcb_part_class,
            "datasheet_url": bundle.datasheet_url,
            "product_url": bundle.product_url,
            "uuid_3d": bundle.uuid_3d,
            "is_virtual": bundle.device.is_virtual,
            "pin_count": len(bundle.symbol.pins),
            "pad_count": len(bundle.footprint.pads) if bundle.footprint is not None else 0,
            "pins": [p.pin_number for p in bundle.symbol.pins],
            "pads": [p.pad_number for p in bundle.footprint.pads] if bundle.footprint is not None else [],
            "pin_map": dict(bundle.device.pin_map),
            "quote": bundle.quote.model_dump(mode="json") if bundle.quote is not None else None,
            "warnings": list(bundle.warnings),
            "source": bundle.source,
            "imported_to_custom_library": import_to_custom,
            "persisted_path": (
                str(self._custom_parts_path)
                if (import_to_custom and self._custom_parts_path is not None)
                else None
            ),
            "output_path": saved_path_str,
            "format": saved_format,
        }

    def _tool_fetch_lcsc_footprint(self, args: dict[str, Any]) -> dict[str, Any]:
        lcsc_part = str(args["lcsc_part"]).strip()
        code = normalize_lcsc_part(lcsc_part)
        overwrite = bool(args.get("overwrite", False))
        timeout = float(args.get("timeout", 10.0))

        footprint = self._get_online_client(timeout).fetch_footprint(code)

        saved_path_str: str | None = None
        saved_format: str | None = None
        proj_raw = args.get("project_path")
        if proj_raw:
            proj_path = Path(str(proj_raw))
            project, info, lib_reg, _, _ = load_project_bundle(proj_path)
            try:
                source_format = detect_archive_format(proj_path)
                lib_reg.register_footprint(footprint, overwrite=overwrite)
                info.libraries = lib_reg.export_library()
                dest = Path(str(args["output_path"])) if args.get("output_path") else proj_path
                saved_path, saved_format = self._save_project_preserving_format(
                    project, info, source_format, dest
                )
                saved_path_str = str(saved_path)
            finally:
                project.close_project()

        return {
            "ok": True,
            "lcsc_part": code,
            "name": footprint.name,
            "uuid": footprint.uuid,
            "pad_count": len(footprint.pads),
            "pads": [p.model_dump(mode="json") for p in footprint.pads],
            "courtyard": footprint.courtyard.model_dump(mode="json") if footprint.courtyard is not None else None,
            "silkscreen_count": len(footprint.silkscreen),
            "step_model": footprint.step_model,
            "warnings": [],
            "output_path": saved_path_str,
            "format": saved_format,
        }

    def _tool_define_part(self, args: dict[str, Any]) -> dict[str, Any]:
        name = str(args["name"]).strip()
        designator_prefix = str(args.get("designator_prefix") or "U").strip()
        classification = LIB_Classification(str(args.get("classification") or "IC").upper())
        value = args.get("value")
        lcsc_part = args.get("lcsc_part")
        mpn = args.get("mpn")
        manufacturer = args.get("manufacturer")
        pins_spec = list(args["pins"])
        footprint_template = args.get("footprint_template")
        footprint_name_raw = args.get("footprint_name")
        exposed_pad = bool(args.get("exposed_pad", False))
        custom_pads_raw = args.get("custom_pads")
        pin_map_raw = args.get("pin_map")
        overwrite = bool(args.get("overwrite", False))

        if footprint_template and custom_pads_raw:
            raise ValidationError("Specify either footprint_template or custom_pads, not both.")
        if not footprint_template and not custom_pads_raw:
            raise ValidationError("Specify either footprint_template or custom_pads.")

        symbol = build_grid_symbol(f"SYM_{name}", designator_prefix, pins_spec)

        canonical_template: str | None = None
        if footprint_template:
            canonical_template = normalize_template_name(str(footprint_template))
            fp_name = (
                str(footprint_name_raw).strip()
                if footprint_name_raw is not None
                else f"{name}_{canonical_template}"
            )
            footprint = build_footprint_from_template(
                canonical_template,
                name=fp_name,
                exposed_pad=exposed_pad,
            )
        else:
            if exposed_pad:
                raise ValidationError("exposed_pad is only supported with footprint_template.")
            fp_name = (
                str(footprint_name_raw).strip()
                if footprint_name_raw is not None
                else f"{name}_FP"
            )
            pads = [
                LIB_FootprintPad(
                    pad_number=str(p["pad_number"]).strip(),
                    shape=PadShape(str(p.get("shape", "RECT")).upper()),
                    pad_type=PadType(str(p.get("pad_type", "SMD")).upper()),
                    x=float(p["x"]),
                    y=float(p["y"]),
                    width=float(p["width"]),
                    height=float(p["height"]),
                    drill_diameter=float(p.get("drill_diameter", 0.0)),
                    layer=int(p.get("layer", 1)),
                    rotation=float(p.get("rotation", 0.0)),
                )
                for p in custom_pads_raw
            ]
            xs: list[float] = []
            ys: list[float] = []
            for pad in pads:
                xs.extend((pad.x - pad.width * 0.5, pad.x + pad.width * 0.5))
                ys.extend((pad.y - pad.height * 0.5, pad.y + pad.height * 0.5))
            courtyard = BBox(
                min_x=round(min(xs) - 0.25, 4),
                min_y=round(min(ys) - 0.25, 4),
                max_x=round(max(xs) + 0.25, 4),
                max_y=round(max(ys) + 0.25, 4),
            )
            footprint = LIB_Footprint(name=fp_name, pads=pads, courtyard=courtyard)
            fp_issues = footprint.validate_footprint()
            if fp_issues:
                raise ValidationError(
                    f"Invalid custom_pads footprint {fp_name!r}: {'; '.join(fp_issues)}",
                    details={"issues": fp_issues},
                )

        if pin_map_raw is None:
            pin_map = {pin.pin_number: pin.pin_number for pin in symbol.pins}
        else:
            pin_map = {str(k).strip(): str(v).strip() for k, v in pin_map_raw.items()}

        attrs: dict[str, Any] = {}
        if value is not None:
            attrs["value"] = str(value)

        device = LIB_Device(
            name=name,
            lcsc_part=str(lcsc_part).strip() if lcsc_part else None,
            mpn=str(mpn).strip() if mpn else None,
            manufacturer=str(manufacturer).strip() if manufacturer else None,
            classification=classification,
            symbol_uuid=symbol.uuid,
            footprint_uuid=footprint.uuid,
            pin_map=pin_map,
            attributes=attrs,
        )

        # Validate device mapping on an isolated registry first before mutating shared state.
        scratch = LIB_LibrariesList(include_standard_parts=False)
        scratch.register_symbol(symbol)
        scratch.register_footprint(footprint)
        scratch.register_device(device)

        with self._lib_lock:
            if not overwrite:
                try:
                    self._custom_library.get_device(name)
                except NotFoundError:
                    pass
                else:
                    raise ConflictError(
                        f"Custom part {name!r} already exists; set overwrite=true to replace it.",
                        details={"name": name},
                    )
            backup = self._custom_library.export_library()
            try:
                self._custom_library.register_symbol(symbol, overwrite=overwrite)
                self._custom_library.register_footprint(footprint, overwrite=overwrite)
                registered_dev = self._custom_library.register_device(device, overwrite=overwrite)
                self._save_custom_parts_locked()
            except Exception:
                self._custom_library = LIB_LibrariesList(include_standard_parts=False)
                self._custom_library.import_library(backup, overwrite=True)
                raise

        return {
            "ok": True,
            "name": registered_dev.name,
            "uuid": registered_dev.uuid,
            "source": "custom",
            "classification": registered_dev.classification.value,
            "designator_prefix": symbol.designator_prefix,
            "symbol_uuid": symbol.uuid,
            "footprint_uuid": footprint.uuid,
            "footprint_name": footprint.name,
            "footprint_template": canonical_template,
            "exposed_pad": exposed_pad,
            "pin_count": len(symbol.pins),
            "pad_count": len(footprint.pads),
            "pins": [p.pin_number for p in symbol.pins],
            "pads": [p.pad_number for p in footprint.pads],
            "pin_map": dict(registered_dev.pin_map),
            "lcsc_part": registered_dev.lcsc_part,
            "mpn": registered_dev.mpn,
            "manufacturer": registered_dev.manufacturer,
            "persisted_path": str(self._custom_parts_path) if self._custom_parts_path else None,
        }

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
        report = convert_project(
            src,
            dst,
            target_format=None if target_format == "auto" else target_format,
            overwrite=overwrite,
        )
        saved_fmt = str(report.get("target_format") or "")
        return {
            **report,
            **_assess_desktop_import_path(dst, saved_fmt),
        }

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

        with self._lib_lock:
            custom_lib_snapshot = self._custom_library.export_library()

        api = EdaAPI()
        if (
            custom_lib_snapshot.get("devices")
            or custom_lib_snapshot.get("symbols")
            or custom_lib_snapshot.get("footprints")
        ):
            api.lib_LibrariesList.import_library(custom_lib_snapshot, overwrite=True)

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

        # Resolve devices & symbols up front so dynamic 2.54 mm grid pitch prevents collisions.
        resolved_specs: list[tuple[dict[str, Any], LIB_Device, LIB_Symbol]] = []
        seen_designators: set[str] = set()
        max_span_x = 0.0
        max_span_y = 0.0
        for spec in components_spec:
            designator = str(spec["designator"])
            if designator in seen_designators:
                raise ValidationError(f"Duplicate designator: {designator}")
            seen_designators.add(designator)
            part_name = str(spec["part"])
            value = spec.get("value")
            dev = api.lib_LibrariesList.standard_part_for_value(part_name, value)
            sym = api.lib_LibrariesList.get_symbol(dev.symbol_uuid)
            if sym.pins:
                min_px = min(p.x for p in sym.pins)
                max_px = max(p.x for p in sym.pins)
                min_py = min(p.y for p in sym.pins)
                max_py = max(p.y for p in sym.pins)
            else:
                min_px, max_px, min_py, max_py = -5.08, 5.08, -2.54, 2.54
            span_x = (max_px - min_px) + 2.0 * SCH_STUB_LEN_MM
            span_y = (max_py - min_py) + 2.0 * SCH_STUB_LEN_MM
            if span_x > max_span_x:
                max_span_x = span_x
            if span_y > max_span_y:
                max_span_y = span_y
            resolved_specs.append((spec, dev, sym))

        pitch_x = round(max(40.64, math.ceil((max_span_x + SCH_STUB_LEN_MM) / SCH_GRID_MM) * SCH_GRID_MM), 4)
        pitch_y = round(max(40.64, math.ceil((max_span_y + SCH_STUB_LEN_MM) / SCH_GRID_MM) * SCH_GRID_MM), 4)

        placed_sch: dict[str, SCH_PrimitiveComponent] = {}
        unassigned_parts: list[str] = []
        all_pin_positions: list[Point2D] = []
        symbol_bodies: list[tuple[float, float, float, float]] = []

        for idx, (spec, dev, sym) in enumerate(resolved_specs):
            designator = str(spec["designator"])
            value = spec.get("value")
            if not dev.lcsc_part and not dev.is_virtual:
                unassigned_parts.append(designator)
            col = idx % 5
            row = idx // 5
            comp_x = round(8 * SCH_GRID_MM + col * pitch_x, 4)
            comp_y = round(8 * SCH_GRID_MM + row * pitch_y, 4)
            comp = sch_doc.place_device(
                dev,
                sym,
                designator,
                x=comp_x,
                y=comp_y,
                value=str(value) if value is not None else None,
            )
            placed_sch[designator] = comp
            for p in comp.pins:
                all_pin_positions.append(comp.world_pin_position(p.pin_number))
            body_box = _symbol_body_bounds(comp, sym)
            if body_box is not None:
                symbol_bodies.append(body_box)

        placed_stub_ends: list[Point2D] = []
        placed_wires: list[tuple[Point2D, Point2D]] = []
        connected: dict[tuple[str, str], str] = {}
        for conn in connections_spec:
            net_name = str(conn["net"])
            flag_type = _classify_net_flag_type(net_name)
            for des, pin_num in conn["pins"]:
                if des not in placed_sch:
                    raise NotFoundError(f"Component {des!r} not found for net {net_name!r}")
                if (des, pin_num) in connected:
                    raise ValidationError(f"{des}.{pin_num} already assigned to {connected[des, pin_num]}")
                connected[des, pin_num] = net_name
                comp = placed_sch[des]
                pin_pos = comp.world_pin_position(pin_num)

                comp_pin_pts = [comp.world_pin_position(p.pin_number) for p in comp.pins]
                px_span = (
                    max(p.x for p in comp_pin_pts) - min(p.x for p in comp_pin_pts)
                    if comp_pin_pts
                    else 0.0
                )
                py_span = (
                    max(p.y for p in comp_pin_pts) - min(p.y for p in comp_pin_pts)
                    if comp_pin_pts
                    else 0.0
                )
                if len(comp_pin_pts) > 1 and px_span <= 1e-6:
                    preferred_dirs = [(-1.0, 0.0), (1.0, 0.0), (0.0, -1.0), (0.0, 1.0)]
                elif (
                    len(comp_pin_pts) > 1
                    and py_span <= 1e-6
                    and any(abs(p.x - comp.x) <= 1e-6 and abs(p.y - comp.y) <= 1e-6 for p in comp_pin_pts)
                ):
                    preferred_dirs = [(0.0, -1.0), (0.0, 1.0), (-1.0, 0.0), (1.0, 0.0)]
                else:
                    dx = pin_pos.x - comp.x
                    dy = pin_pos.y - comp.y
                    if abs(dx) >= abs(dy):
                        primary_dir = (1.0 if dx >= 0.0 else -1.0, 0.0)
                    else:
                        primary_dir = (0.0, 1.0 if dy >= 0.0 else -1.0)
                    preferred_dirs = [primary_dir]
                    for d in ((-1.0, 0.0), (1.0, 0.0), (0.0, -1.0), (0.0, 1.0)):
                        if d not in preferred_dirs:
                            preferred_dirs.append(d)

                def _stub_is_clear(candidate_end: Point2D) -> bool:
                    for other_pin in all_pin_positions:
                        if distance_point_to_point(other_pin, pin_pos) <= 1e-4:
                            continue
                        if distance_point_to_segment(other_pin, pin_pos, candidate_end) <= 0.1:
                            return False
                    for prev_end in placed_stub_ends:
                        if distance_point_to_point(candidate_end, prev_end) <= 0.1:
                            return False
                    for wa, wb in placed_wires:
                        if distance_segment_to_segment(pin_pos, candidate_end, wa, wb) <= 0.1:
                            return False
                    for box in symbol_bodies:
                        if _segment_hits_box(pin_pos, candidate_end, box):
                            return False
                    return True

                chosen_end: Point2D | None = None
                for ux, uy in preferred_dirs:
                    cand = Point2D(
                        x=round(pin_pos.x + ux * SCH_STUB_LEN_MM, 4),
                        y=round(pin_pos.y + uy * SCH_STUB_LEN_MM, 4),
                    )
                    if _stub_is_clear(cand):
                        chosen_end = cand
                        break
                if chosen_end is None:
                    for mult in (3, 4, 5, 6, 8):
                        ext_len = mult * SCH_GRID_MM
                        for ux, uy in preferred_dirs:
                            cand = Point2D(
                                x=round(pin_pos.x + ux * ext_len, 4),
                                y=round(pin_pos.y + uy * ext_len, 4),
                            )
                            if _stub_is_clear(cand):
                                chosen_end = cand
                                break
                        if chosen_end is not None:
                            break
                if chosen_end is None:
                    ux, uy = preferred_dirs[0]
                    chosen_end = Point2D(
                        x=round(pin_pos.x + ux * SCH_STUB_LEN_MM, 4),
                        y=round(pin_pos.y + uy * SCH_STUB_LEN_MM, 4),
                    )

                placed_stub_ends.append(chosen_end)
                placed_wires.append((pin_pos, chosen_end))
                sch_doc.create_wire([pin_pos, chosen_end], net_name=net_name)
                sch_doc.create_net_flag(net_name, chosen_end.x, chosen_end.y, flag_type=flag_type)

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
            min_pitch = _detect_min_component_pad_pitch(pcb_doc)
            if min_pitch is not None and min_pitch <= 0.65 + 1e-6:
                route_cfg = AutoRouteConfig(
                    grid_mm=0.10,
                    trace_width_mm=0.1524,
                    clearance_mm=0.1524,
                    max_ripup_passes=5,
                )
            else:
                route_cfg = AutoRouteConfig()
            route_report = auto_route_board(pcb_doc, route_cfg).model_dump(mode="json")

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
            **_assess_desktop_import_path(saved_path, saved_format),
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
        deep = bool(args.get("deep", False))
        expansion = float(args.get("solder_mask_expansion_mm", 0.0))
        rules = DfmRules(
            min_aperture_mm=float(args.get("min_aperture_mm", 0.08)),
            min_drill_mm=float(args.get("min_drill_mm", 0.15)),
        )
        exported_files: list[str] = []
        board_for_deep: PCB_Document | None = None
        lib_for_deep: LIB_LibrariesList | None = None
        if not verify_only:
            proj_raw = args.get("project_path")
            if not proj_raw:
                raise ValidationError("project_path is required when verify_only is False.")
            project, info, lib_reg, _, pcb_docs = load_project_bundle(Path(str(proj_raw)))
            try:
                _, board = select_board(info, pcb_docs, args.get("board"))
                written = PCB_ManufactureData().export_all(
                    board, out_dir, solder_mask_expansion_mm=expansion
                )
                exported_files = sorted(written.keys())
                if deep:
                    board_for_deep = board
                    lib_for_deep = lib_reg
            finally:
                project.close_project()
        dfm_report = verify_manufacturing_dir(out_dir, rules=rules)
        result: dict[str, Any] = {
            "output_dir": str(out_dir),
            "exported_files": exported_files,
            "dfm": dfm_report.model_dump(mode="json"),
        }
        if not deep:
            return result

        fab_tier = str(args.get("fab_tier", "standard")).strip().lower()
        thickness = float(args.get("board_thickness_mm", 1.6))
        profile = (
            FabCapabilityProfile.precision(board_thickness_mm=thickness)
            if fab_tier == "precision"
            else FabCapabilityProfile.standard(board_thickness_mm=thickness)
        )
        deep_rules = DeepDfmRules(
            min_aperture_mm=float(args.get("min_aperture_mm", 0.08)),
            min_trace_width_mm=args.get("min_trace_width_mm"),
            min_trace_space_mm=args.get("min_trace_space_mm"),
            min_drill_mm=args.get("min_drill_mm"),
            min_annular_ring_mm=args.get("min_annular_ring_mm"),
            min_solder_mask_bridge_mm=args.get("min_solder_mask_bridge_mm"),
        )
        reviewer = PCB_DfmReviewer(profile=profile, rules=deep_rules)
        if board_for_deep is not None:
            proto_report = reviewer.review_prototype(
                board_for_deep,
                output_dir=out_dir,
                lib_registry=lib_for_deep,
                solder_mask_expansion_mm=expansion,
            )
        else:
            proto_report = reviewer.review_manufacturing_dir(out_dir)
        result["prototype_review"] = proto_report.model_dump(mode="json")

        rpt_raw = args.get("report_path")
        if rpt_raw:
            rpt_path = Path(str(rpt_raw))
            rpt_path.parent.mkdir(parents=True, exist_ok=True)
            if rpt_path.suffix.lower() == ".json":
                rpt_path.write_text(
                    json.dumps(
                        proto_report.model_dump(mode="json"),
                        ensure_ascii=False,
                        indent=2,
                        allow_nan=False,
                    ),
                    encoding="utf-8",
                )
            else:
                rpt_path.write_text(
                    format_prototype_review_markdown(proto_report),
                    encoding="utf-8",
                )
            result["report_path"] = str(rpt_path.resolve())
        return result

    def _tool_export_step(self, args: dict[str, Any]) -> dict[str, Any]:
        proj_path = Path(str(args["project_path"]))
        out_path = Path(str(args["output_path"]))
        opts = StepExportOptions(
            board_thickness_mm=float(args.get("board_thickness_mm", 1.6)),
            default_component_height_mm=float(args.get("default_component_height_mm", 1.2)),
            include_components=bool(args.get("include_components", True)),
            output_path=out_path,
            detail_level=str(args.get("detail_level", "standard")),  # type: ignore[arg-type]
            include_holes=bool(args.get("include_holes", True)),
            include_colors=bool(args.get("include_colors", True)),
        )
        project, info, _, _, pcb_docs = load_project_bundle(proj_path)
        try:
            entry, board = select_board(info, pcb_docs, args.get("board"))
            step_text, export_rep = export_board_step(board, opts)
            val_rep = validate_step_text(step_text)
            geom_summary = inspect_step_summary(step_text)
            return {
                "board": entry.name,
                "export": export_rep.model_dump(mode="json"),
                "validation": val_rep.model_dump(mode="json"),
                "geometry_summary": geom_summary,
            }
        finally:
            project.close_project()

    def _tool_export_viewer(self, args: dict[str, Any]) -> dict[str, Any]:
        proj_path = Path(str(args["project_path"]))
        out_path = Path(str(args["output_path"]))
        opts = BoardViewerOptions(
            title=args.get("title"),
            output_path=out_path,
            include_clipped_pours=bool(args.get("include_clipped_pours", True)),
            include_removed_islands=bool(args.get("include_removed_islands", True)),
            include_drc=bool(args.get("include_drc", True)),
            include_dfm=bool(args.get("include_dfm", True)),
            fab_tier=str(args.get("fab_tier", "standard")),  # type: ignore[arg-type]
            board_thickness_mm=float(args.get("board_thickness_mm", 1.6)),
            solder_mask_expansion_mm=float(args.get("solder_mask_expansion_mm", 0.0)),
            include_ratsnest=bool(args.get("include_ratsnest", True)),
            include_silkscreen_vectors=True,
            use_system_font=True,
            overwrite=bool(args.get("overwrite", False)),
        )
        project, info, lib_reg, _, pcb_docs = load_project_bundle(proj_path)
        try:
            entry, board = select_board(info, pcb_docs, args.get("board"))
            _, summary = export_board_viewer(board, options=opts, lib_registry=lib_reg)
            return {
                "ok": True,
                "board": entry.name,
                "board_uuid": entry.uuid,
                "output_path": summary.output_path,
                "summary": summary.model_dump(mode="json"),
            }
        finally:
            project.close_project()

    def _tool_export_sch_viewer(self, args: dict[str, Any]) -> dict[str, Any]:
        proj_path = Path(str(args["project_path"]))
        out_path = Path(str(args["output_path"]))
        opts = SchematicViewerOptions(
            title=args.get("title"),
            include_erc=bool(args.get("include_erc", True)),
            include_net_labels=bool(args.get("include_net_labels", True)),
            include_pin_numbers=bool(args.get("include_pin_numbers", True)),
            include_grid=bool(args.get("include_grid", True)),
            page_uuid=args.get("page"),
        )
        project, info, lib_reg, sch_docs, _ = load_project_bundle(proj_path)
        try:
            _, summary = export_schematic_viewer(
                sch_docs,
                out_path,
                lib_registry=lib_reg,
                project_name=info.name,
                options=opts,
            )
            return {
                "ok": True,
                "project": info.name,
                "output_path": summary.output_path,
                "summary": summary.model_dump(mode="json"),
            }
        finally:
            project.close_project()

    def _tool_quote_bom(self, args: dict[str, Any]) -> dict[str, Any]:
        proj_path = Path(str(args["project_path"]))
        qty = int(args.get("boards_qty", 10))
        out_csv = args.get("output_csv")
        online = bool(args.get("online", True))
        strict_online = bool(args.get("strict_online", False))
        timeout = float(args.get("timeout", 10.0))
        project, _, lib_reg, sch_docs, pcb_docs = load_project_bundle(proj_path)
        try:
            bom_rows = extract_project_bom_rows(sch_docs, pcb_docs, lib_reg)
            client = LcscPricingClient(
                online=online,
                fallback_to_offline=not strict_online,
                online_client=self._online_client,
                timeout=timeout,
            )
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

    def _local_library_search(
        self,
        query: str = "",
        lcsc_part: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        clean_q = str(query or "").strip()
        clean_lcsc = str(lcsc_part).strip() if lcsc_part else None
        if not clean_q and not clean_lcsc:
            return []
        res = self._tool_search_parts(
            {"query": clean_q, "lcsc_part": clean_lcsc, "limit": max(1, int(limit))}
        )
        return list(res.get("parts") or [])

    def _tool_live_desktop(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args["action"])
        timeout = float(args.get("timeout", 10.0))
        fallback_to_local = bool(args.get("fallback_to_local", True))

        if action == "search_library":
            query = str(args.get("query") or "")
            lcsc_part = args.get("lcsc_part")
            kind = str(args.get("kind") or "device")
            limit = int(args.get("limit") or 10)
            if not query.strip() and not (isinstance(lcsc_part, str) and lcsc_part.strip()):
                raise ValidationError("search_library requires non-empty query or lcsc_part.")
            guidance = (
                "Use local_matches for offline design, or define custom parts with "
                "jlceda_define_part and generate/sync via jlceda_create_project + sync_project."
            )
            with LiveEdaClient(base_url=self._bridge_url, token=self._token, timeout=timeout) as client:
                try:
                    res = client.search_library(
                        query,
                        lcsc_part=lcsc_part,
                        kind=kind,  # type: ignore[arg-type]
                        limit=limit,
                    )
                except BridgeError as exc:
                    if exc.code == "BRIDGE_UNAUTHORIZED" or not fallback_to_local:
                        raise
                    return {
                        "ok": False,
                        "supported": False,
                        "fallback_recommended": True,
                        "fallback_used": True,
                        "fallback_reason": exc.message,
                        "kind": kind,
                        "items": [],
                        "local_matches": self._local_library_search(query, lcsc_part, limit),
                        "guidance": guidance,
                    }
            if (res.get("fallback_recommended") or not res.get("ok")) and fallback_to_local:
                return {
                    **res,
                    "fallback_used": True,
                    "local_matches": self._local_library_search(query, lcsc_part, limit),
                    "guidance": guidance,
                }
            return {**res, "fallback_used": False}

        if action == "place_component":
            domain = str(args.get("domain") or "pcb")
            component = args.get("component")
            lcsc_part = args.get("lcsc_part")
            query = args.get("query")
            x = float(args.get("x", 0.0))
            y = float(args.get("y", 0.0))
            rotation = float(args.get("rotation", 0.0))
            layer = int(args.get("layer", 1))
            designator = args.get("designator")
            value = args.get("value")
            if component is None and not (isinstance(lcsc_part, str) and lcsc_part.strip()) and not (
                isinstance(query, str) and query.strip()
            ):
                raise ValidationError("place_component requires component, lcsc_part, or query.")
            search_hint = str(query or (component.get("name") if isinstance(component, dict) else "") or "")
            guidance = (
                "Define any missing custom part with jlceda_define_part, create a .epro2 project "
                "inside LCEDA-Pro\\projects\\ via jlceda_create_project, then sync to the live canvas "
                "with jlceda_live_desktop(action='sync_project')."
            )
            with LiveEdaClient(base_url=self._bridge_url, token=self._token, timeout=timeout) as client:
                try:
                    res = client.place_native_component(
                        domain=domain,  # type: ignore[arg-type]
                        component=component,
                        lcsc_part=lcsc_part,
                        query=query,
                        x=x,
                        y=y,
                        rotation=rotation,
                        layer=layer,
                        designator=designator,
                        value=value,
                    )
                except BridgeError as exc:
                    if exc.code == "BRIDGE_UNAUTHORIZED" or not fallback_to_local:
                        raise
                    return {
                        "placed": False,
                        "primitiveId": None,
                        "designator": designator,
                        "name": search_hint or None,
                        "fallback_recommended": True,
                        "fallback_used": True,
                        "reason": exc.message,
                        "local_matches": self._local_library_search(search_hint, lcsc_part, 5),
                        "guidance": guidance,
                    }
            if (res.get("fallback_recommended") or not res.get("placed")) and fallback_to_local:
                return {
                    **res,
                    "fallback_used": True,
                    "local_matches": self._local_library_search(search_hint, lcsc_part, 5),
                    "guidance": guidance,
                }
            return {**res, "fallback_used": False}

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


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            enc = getattr(stream, "encoding", None)
            reconf = getattr(stream, "reconfigure", None)
            if callable(reconf) and (not enc or enc.lower() != "utf-8"):
                reconf(encoding="utf-8", errors="replace")
        except Exception:
            continue


def _wait_and_stop_server(
    server: Any,
    *,
    stop_event: threading.Event | None = None,
    poll_interval: float = 0.2,
) -> None:
    event = stop_event if stop_event is not None else threading.Event()
    wait_timeout = max(0.01, float(poll_interval))
    previous_handlers: dict[int, Any] = {}

    if threading.current_thread() is threading.main_thread():
        signals_to_hook: list[int] = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGBREAK"):
            signals_to_hook.append(int(getattr(signal, "SIGBREAK")))

        def _handle_signal(_signum: int, _frame: Any) -> None:
            event.set()

        for sig in signals_to_hook:
            try:
                previous_handlers[sig] = signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                continue

    try:
        while not event.is_set():
            event.wait(timeout=wait_timeout)
    except KeyboardInterrupt:
        event.set()
    finally:
        for sig, prev in previous_handlers.items():
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                continue
        server.stop()


def main(argv: Sequence[str] | None = None) -> int:
    """Standalone console entrypoint (`jlceda-mcp` / `python -m jlceda.mcp_server`)."""
    parser = argparse.ArgumentParser(description="jlceda standard MCP JSON-RPC 2.0 server")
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
    parser.add_argument(
        "--http",
        action="store_true",
        help="Launch Streamable HTTP MCP server instead of stdio.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host address for --http mode (loopback only unless --allow-remote is set).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8766,
        help="TCP port for --http mode (0..65535; 0 assigns an ephemeral port).",
    )
    parser.add_argument(
        "--path",
        default="/mcp",
        help="HTTP endpoint path for --http mode (default: /mcp).",
    )
    parser.add_argument(
        "--auth-token",
        default=os.environ.get("JLCEDA_MCP_TOKEN"),
        help="Bearer token for --http mode (defaults to JLCEDA_MCP_TOKEN env var; auto-generated if omitted).",
    )
    parser.add_argument(
        "--auth-config",
        default=os.environ.get("JLCEDA_MCP_USERS_FILE"),
        help="Path to multi-user hashed API key JSON config for --http mode (RBAC + workspace sandboxing).",
    )
    parser.add_argument(
        "--init-users",
        default=None,
        help="Generate a bootstrap multi-user hashed API key JSON file and exit.",
    )
    parser.add_argument(
        "--no-auth",
        action="store_true",
        help="Disable Bearer authentication on loopback --http (rejected with --allow-remote or --auth-config).",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Allow binding --http to non-loopback host addresses (requires authentication).",
    )
    parser.add_argument(
        "--allowed-origin",
        action="append",
        default=None,
        help="Repeatable allowed HTTP(S) Origin for CORS/CSRF protection (or JLCEDA_MCP_ALLOWED_ORIGINS CSV).",
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=None,
        help="Repeatable allowed HTTP Host pattern for DNS-rebinding defense (or JLCEDA_MCP_ALLOWED_HOSTS CSV).",
    )
    parser.add_argument(
        "--rate-limit-rpm",
        type=int,
        default=int(os.environ["JLCEDA_MCP_RATE_LIMIT_RPM"])
        if os.environ.get("JLCEDA_MCP_RATE_LIMIT_RPM")
        else None,
        help="Optional per-user (or per-IP) sliding-window request limit per minute for --http mode.",
    )
    parser.add_argument(
        "--audit-log",
        default=os.environ.get("JLCEDA_MCP_AUDIT_LOG"),
        help="Optional JSONL audit log path for --http mode.",
    )
    parser.add_argument(
        "--tls-cert",
        default=os.environ.get("JLCEDA_MCP_TLS_CERT"),
        help="Optional TLS certificate PEM file for native HTTPS in --http mode.",
    )
    parser.add_argument(
        "--tls-key",
        default=os.environ.get("JLCEDA_MCP_TLS_KEY"),
        help="Optional TLS private key PEM file for native HTTPS in --http mode.",
    )
    parser.add_argument(
        "--trust-proxy-headers",
        action="store_true",
        help="Trust first valid IP in X-Forwarded-For behind a reverse proxy.",
    )
    parser.add_argument(
        "--custom-parts-file",
        default=os.environ.get("JLCEDA_CUSTOM_PARTS_PATH"),
        help="Optional JSON file path to persist custom parts defined via jlceda_define_part.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit newline-delimited JSON lifecycle events on --http startup and shutdown.",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--print-config", action="store_true", help="Print mcpServers JSON for this interpreter.")
    modes.add_argument(
        "--list-tools",
        action="store_true",
        help="Print available MCP tool schemas as JSON and exit.",
    )
    ns = parser.parse_args(list(argv) if argv is not None else None)

    from jlceda.mcp_auth import ApiKeyStore, init_users_config_file

    if ns.init_users:
        _configure_stdio_utf8()
        try:
            dest_path, key_id, raw_admin_token = init_users_config_file(ns.init_users)
        except JlcEdaError as exc:
            sys.stderr.write(f"Error [{exc.code}]: {exc.message}\n")
            sys.stderr.flush()
            return 1
        if ns.as_json:
            print(
                json.dumps(
                    {
                        "event": "users_initialized",
                        "path": str(dest_path.resolve()),
                        "user_id": "admin",
                        "key_id": key_id,
                        "generated_admin_token": raw_admin_token,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
        else:
            print(f"Initialized auth config -> {dest_path.resolve()}")
            print(f"  User / Key ID: admin ({key_id})")
            print(f"  Admin Token:   {raw_admin_token} (shown once; SHA-256 stored)", flush=True)
        return 0

    if ns.no_auth and ns.allow_remote:
        parser.error("Cannot combine --no-auth with --allow-remote.")
    if ns.no_auth and ns.auth_config:
        parser.error("Cannot combine --no-auth with --auth-config.")

    try:
        server = JlcEdaMcpServer(
            bridge_url=ns.bridge_url,
            token=ns.token,
            custom_parts_path=ns.custom_parts_file,
        )
    except ValueError as exc:
        parser.error(str(exc))
    except JlcEdaError as exc:
        _configure_stdio_utf8()
        sys.stderr.write(f"Error [{exc.code}]: {exc.message}\n")
        sys.stderr.flush()
        return 1

    if ns.list_tools:
        sys.stdout.buffer.write(
            (json.dumps(server.list_tools(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        )
        sys.stdout.buffer.flush()
        return 0

    if not ns.http:
        if ns.print_config:
            sys.stdout.buffer.write(
                (json.dumps(server.client_config(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            )
            sys.stdout.buffer.flush()
            return 0
        server.run_stdio()
        return 0

    if not (0 <= ns.port <= 65535):
        parser.error(f"--port must be an integer in [0, 65535], got {ns.port}")

    effective_auth_token: str | None = None
    if not ns.no_auth and ns.auth_token is not None:
        stripped_auth = ns.auth_token.strip()
        if not stripped_auth:
            parser.error("--auth-token must not be empty or whitespace-only.")
        effective_auth_token = stripped_auth

    if ns.auth_config and effective_auth_token is not None:
        parser.error("Cannot combine --auth-config with --auth-token / JLCEDA_MCP_TOKEN.")

    def _csv_env(name: str) -> list[str] | None:
        raw = os.environ.get(name)
        if not raw:
            return None
        items = [part.strip() for part in raw.split(",") if part.strip()]
        return items or None

    effective_origins = (
        ns.allowed_origin
        if ns.allowed_origin is not None
        else _csv_env("JLCEDA_MCP_ALLOWED_ORIGINS")
    )
    effective_hosts = (
        ns.allowed_host
        if ns.allowed_host is not None
        else _csv_env("JLCEDA_MCP_ALLOWED_HOSTS")
    )

    from jlceda.mcp_http import JlcEdaHttpMcpServer

    http_server: JlcEdaHttpMcpServer | None = None
    auth_store: ApiKeyStore | None = None
    try:
        if ns.auth_config:
            auth_store = ApiKeyStore.from_json_file(ns.auth_config)
        http_server = JlcEdaHttpMcpServer(
            server,
            host=ns.host,
            port=ns.port,
            path=ns.path,
            auth_token=effective_auth_token,
            auth_store=auth_store,
            require_auth=not ns.no_auth,
            allow_remote=ns.allow_remote,
            allowed_origins=effective_origins,
            allowed_hosts=effective_hosts,
            rate_limit_rpm=ns.rate_limit_rpm,
            audit_log_path=ns.audit_log,
            tls_certfile=ns.tls_cert,
            tls_keyfile=ns.tls_key,
            trust_proxy_headers=ns.trust_proxy_headers,
        )
        if ns.print_config:
            payload = server.http_client_config(
                url=http_server.mcp_url,
                require_auth=not ns.no_auth,
            )
            sys.stdout.buffer.write(
                (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            )
            sys.stdout.buffer.flush()
            return 0
        bound_url = http_server.start()
        bound_port = http_server.port
        mcp_url = http_server.mcp_url
    except ValueError as exc:
        if http_server is not None:
            http_server.stop()
        parser.error(str(exc))
    except (JlcEdaError, OSError) as exc:
        if http_server is not None:
            http_server.stop()
        _configure_stdio_utf8()
        sys.stderr.write(f"Error: {exc}\n")
        sys.stderr.flush()
        return 1

    auto_generated = (
        http_server.auth_mode == "single_token" and effective_auth_token is None
    )
    _configure_stdio_utf8()
    try:
        if ns.as_json:
            event_payload: dict[str, Any] = {
                "event": "listening",
                "url": bound_url,
                "mcp_url": mcp_url,
                "host": http_server.host,
                "port": bound_port,
                "path": http_server.path,
                "auth_enabled": http_server.require_auth,
                "auth_mode": http_server.auth_mode,
                "tls_enabled": http_server.tls_enabled,
            }
            if auth_store is not None:
                event_payload["users_count"] = len(auth_store.list_users())
            if ns.rate_limit_rpm is not None:
                event_payload["rate_limit_rpm"] = ns.rate_limit_rpm
            if auto_generated and http_server.auth_token:
                event_payload["generated_auth_token"] = http_server.auth_token
            print(json.dumps(event_payload, ensure_ascii=False), flush=True)
        else:
            if http_server.auth_mode == "multi_user" and auth_store is not None:
                auth_label = f"multi-user ({len(auth_store.list_users())} keys)"
            elif http_server.require_auth:
                auth_label = "enabled (Bearer)"
            else:
                auth_label = "disabled (--no-auth)"
            print(f"jlceda Streamable HTTP MCP listening at {bound_url}")
            print(f"  MCP Endpoint: {mcp_url}")
            print(f"  Health:       {bound_url}/health")
            print(f"  Auth:         {auth_label}")
            print(f"  TLS:          {'enabled' if http_server.tls_enabled else 'disabled'}")
            if ns.rate_limit_rpm is not None:
                print(f"  Rate Limit:   {ns.rate_limit_rpm} req/min")
            if ns.audit_log:
                print(f"  Audit Log:    {ns.audit_log}")
            if auto_generated and http_server.auth_token:
                print(
                    f"  Bearer Token: {http_server.auth_token} "
                    "(one-time generated token; pass via Authorization: Bearer <token>)"
                )
            if ns.custom_parts_file:
                print(f"  Custom Parts: {ns.custom_parts_file}")
            print("Press Ctrl+C to stop.", flush=True)

        _wait_and_stop_server(http_server)
    except BaseException:
        http_server.stop()
        raise

    if ns.as_json:
        print(
            json.dumps(
                {
                    "event": "stopped",
                    "url": bound_url,
                    "mcp_url": mcp_url,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    else:
        print(f"jlceda Streamable HTTP MCP stopped ({mcp_url}).", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
