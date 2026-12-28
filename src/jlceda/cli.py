"""Command-line interface (`jlceda`) for catalog, manifest verification, ERC/DRC, and export."""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from jlceda._project_io import extract_project_bom_rows, load_project_bundle, project_summary
from jlceda.catalog import get_interface_catalog, verify_manifest
from jlceda.core.errors import ConflictError, JlcEdaError, ValidationError
from jlceda.core.validation import require_non_negative, require_positive
from jlceda.dmt.models import DMT_Board, DMT_ProjectInfo
from jlceda.dmt.native import ArchiveFormat, convert_project, detect_archive_format, write_native_project
from jlceda.dmt.project import DMT_Project
from jlceda.eda import EdaAPI
from jlceda.lib.lcsc_online import LcscOnlineClient
from jlceda.lib.lcsc_pricing import LcscPricingClient
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.live.client import LiveEdaClient
from jlceda.pcb.autoroute import (
    AutoPlaceReport,
    AutoRouteConfig,
    auto_place_components,
    auto_route_board,
)
from jlceda.pcb.dfm_deep import (
    DeepDfmRules,
    FabCapabilityProfile,
    PCB_DfmReviewer,
    PrototypeReviewReport,
    format_prototype_review_markdown,
)
from jlceda.pcb.dfm_verify import DfmRules, DfmVerifyReport, verify_manufacturing_dir
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.drc import DrcReport, PCB_DRC
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.pcb.panelize import PanelConfig, PanelSeparationMode, panelize_board
from jlceda.pcb.step_export import StepExportOptions, export_board_step
from jlceda.pcb.viewer import BoardViewerOptions, export_board_viewer
from jlceda.sch.document import SCH_Document
from jlceda.sch.erc import ErcReport, SCH_DRC
from jlceda.sch.viewer import SchematicViewerOptions, export_schematic_viewer
from jlceda.sys.rpc_server import SYS_RpcServer

app = typer.Typer(
    name="jlceda",
    help="嘉立创EDA (EasyEDA Pro) Core Design Interfaces CLI",
    no_args_is_help=True,
)
live_app = typer.Typer(
    name="live",
    help="Interact with a live EasyEDA Pro desktop session via the RPC bridge.",
    no_args_is_help=True,
)
app.add_typer(live_app, name="live")


def _configure_utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            enc = getattr(stream, "encoding", None)
            reconf = getattr(stream, "reconfigure", None)
            if callable(reconf) and (not enc or enc.lower() != "utf-8"):
                reconf(encoding="utf-8", errors="replace")
        except Exception:
            continue


def _console(stderr: bool = False) -> Console:
    _configure_utf8_streams()
    return Console(stderr=stderr, force_terminal=False)


def _emit_json(payload: Any) -> None:
    _configure_utf8_streams()
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))


def _load_project_bundle(
    epro_path: Path,
) -> tuple[DMT_Project, DMT_ProjectInfo, LIB_LibrariesList, list[SCH_Document], list[PCB_Document]]:
    try:
        return load_project_bundle(epro_path)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc


def _select_board(
    project: DMT_Project,
    project_info: DMT_ProjectInfo,
    pcb_docs: list[PCB_Document],
    board_selector: str | None,
) -> tuple[DMT_Board, PCB_Document]:
    if not project_info.boards:
        _console(stderr=True).print("[red]Error: No PCB boards found in project.[/red]")
        raise typer.Exit(code=1)

    if board_selector is None:
        if len(project_info.boards) == 1:
            return project_info.boards[0], pcb_docs[0]
        available = ", ".join(f"{b.name} ({b.uuid})" for b in project_info.boards)
        _console(stderr=True).print(
            f"[red]Error: Multiple boards found ({len(project_info.boards)}). "
            f"Specify --board <uuid_or_name>. Available: {available}[/red]"
        )
        raise typer.Exit(code=1)

    try:
        selected = project.get_board(board_selector)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc

    for idx, brd in enumerate(project_info.boards):
        if brd.uuid == selected.uuid:
            return selected, pcb_docs[idx]

    _console(stderr=True).print(f"[red]Error: Board not found: {board_selector}[/red]")
    raise typer.Exit(code=1)


@app.command("catalog")
def cmd_catalog(
    domain: str | None = typer.Option(
        None,
        "--domain",
        "-d",
        help="Filter entries by domain (eda, sys, dmt, lib, sch, pcb).",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Output catalog as JSON.",
    ),
) -> None:
    """List declared jlceda core design interfaces."""
    try:
        entries = get_interface_catalog(domain=domain)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        _emit_json([entry.model_dump(mode="json") for entry in entries])
        return

    console = _console()
    table = Table(title=f"jlceda Interface Catalog ({len(entries)} entries)")
    table.add_column("Interface ID", style="cyan", no_wrap=True)
    table.add_column("Domain", style="green")
    table.add_column("Signature")
    table.add_column("Summary")
    for entry in entries:
        table.add_row(entry.interface_id, entry.domain, entry.signature, entry.summary)
    console.print(table)


@app.command("verify-manifest")
def cmd_verify_manifest(
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit non-zero if any manifest, signature, AST stub, or EdaAPI check fails.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Output verification report as JSON.",
    ),
) -> None:
    """Verify interface catalog bindings, zero AST stubs, and EdaAPI facade attributes."""
    report = verify_manifest(strict=False)
    if as_json:
        _emit_json(report)
    else:
        console = _console()
        status = "[green]PASSED[/green]" if report["ok"] else "[red]FAILED[/red]"
        console.print(f"Manifest Verification: {status}")
        console.print(
            f"Verified entries: {report['verified_entries']}/{report['total_entries']} "
            f"| Missing: {len(report['missing'])} "
            f"| Signature mismatches: {len(report['signature_mismatches'])} "
            f"| AST stubs: {len(report['stubs'])} "
            f"| Missing EdaAPI attrs: {len(report['missing_eda_attrs'])}"
        )
        if not report["ok"]:
            console.print_json(data=report)
    if strict and not report["ok"]:
        raise typer.Exit(code=1)


@app.command("inspect")
def cmd_inspect(
    epro_path: Path = typer.Argument(
        ...,
        help="Path to project archive (.epro, .epro2, .eprj2) or .eprj3 directory.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output project inspection as JSON."),
) -> None:
    """Inspect structure, format, sheets, boards, and libraries inside a project archive."""
    _, project_info, lib_registry, sch_docs, pcb_docs = _load_project_bundle(epro_path)
    try:
        detected_format = detect_archive_format(epro_path)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc

    summary = project_summary(detected_format, project_info, lib_registry, sch_docs, pcb_docs)
    if as_json:
        _emit_json(summary)
        return

    console = _console()
    console.print(f"[bold]Project:[/bold] {summary['name']} ({summary['uuid']})")
    console.print(
        f"Format: {summary['format']} | Native warnings: {summary['native_warnings_count']} | "
        f"Unit: {summary['unit']} | Version: {summary['version']} | "
        f"Schematics: {len(summary['schematics'])} ({summary['schematic_page_count']} pages) | "
        f"Boards: {summary['board_count']} | Devices: {summary['library_devices']}"
    )
    for brd in summary["boards"]:
        console.print(
            f"  - Board {brd['name']} ({brd['uuid']}): "
            f"{brd['copper_layers']} layers, {brd['primitives']} primitives, {brd['nets']} nets"
        )


@app.command("convert")
def cmd_convert(
    src: Path = typer.Argument(
        ...,
        help="Source project archive (.epro, .epro2, .eprj2) or .eprj3 directory.",
    ),
    dst: Path = typer.Argument(
        ...,
        help="Destination archive path (.epro or .epro2).",
    ),
    target_format: str = typer.Option(
        "auto",
        "--format",
        "-f",
        help="Target format: auto, jlceda, epro (native V2), or epro2 (native V3).",
    ),
    overwrite: bool = typer.Option(
        True,
        "--overwrite/--no-overwrite",
        help="Overwrite destination file if it already exists.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Output conversion summary as JSON.",
    ),
) -> None:
    """Convert a project between jlceda .epro and EasyEDA Pro native formats (.epro, .epro2, .eprj2, .eprj3)."""
    clean_format = target_format.strip().lower()
    if clean_format not in ("auto", "jlceda", "epro", "epro2"):
        _console(stderr=True).print(
            f"[red]Error: --format must be one of auto, jlceda, epro, epro2; got {target_format!r}[/red]"
        )
        raise typer.Exit(code=1)

    try:
        result = convert_project(
            src,
            dst,
            target_format=None if clean_format == "auto" else clean_format,
            overwrite=overwrite,
        )
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        _emit_json(result)
        return

    console = _console()
    console.print(
        f"[green]Converted {result['project_name']}[/green]: "
        f"{result['source_format']} -> {result['target_format']} ({result['dst']})"
    )
    console.print(
        f"  Schematics: {result['schematics']} ({result['sheets']} sheets) | "
        f"Boards: {result['boards']} | Devices: {result['devices']} | "
        f"Warnings: {result['warning_count']}"
    )


@app.command("erc")
def cmd_erc(
    epro_path: Path = typer.Argument(..., help="Path to .epro project archive."),
    as_json: bool = typer.Option(False, "--json", help="Output ERC report as JSON."),
) -> None:
    """Run Electrical Rule Check (ERC001-ERC008) across all schematic pages in an .epro project."""
    _, _, lib_registry, sch_docs, _ = _load_project_bundle(epro_path)
    if not sch_docs:
        _console(stderr=True).print("[red]Error: No schematic pages found in project.[/red]")
        raise typer.Exit(code=1)

    report: ErcReport = SCH_DRC().check(
        sch_docs,
        lib_registry=lib_registry,
        raise_on_error=False,
    )
    if as_json:
        _emit_json(report.model_dump(mode="json"))
    else:
        console = _console()
        status = "[green]PASSED[/green]" if report.passed else "[red]FAILED[/red]"
        console.print(
            f"ERC {status}: {report.error_count} error(s), {report.warning_count} warning(s)"
        )
        for v in report.violations:
            console.print(f"  [{v.severity.value}] {v.rule_id} ({v.sheet_name}): {v.message}")

    if not report.passed:
        raise typer.Exit(code=1)


@app.command("drc")
def cmd_drc(
    epro_path: Path = typer.Argument(..., help="Path to .epro project archive."),
    board: str | None = typer.Option(
        None,
        "--board",
        "-b",
        help="Board UUID or name (defaults to the single board if exactly one exists).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output DRC report as JSON."),
) -> None:
    """Run Design Rule Check (DRC001-DRC009) on a PCB board in an .epro project."""
    project, project_info, _, _, pcb_docs = _load_project_bundle(epro_path)
    selected_meta, pcb_doc = _select_board(project, project_info, pcb_docs, board)

    report: DrcReport = PCB_DRC().check(pcb_doc, raise_on_error=False)
    if as_json:
        payload = report.model_dump(mode="json")
        payload["board_uuid"] = selected_meta.uuid
        payload["board_name"] = selected_meta.name
        _emit_json(payload)
    else:
        console = _console()
        status = "[green]PASSED[/green]" if report.passed else "[red]FAILED[/red]"
        console.print(
            f"DRC [{selected_meta.name}] {status}: "
            f"{report.error_count} error(s), {report.warning_count} warning(s)"
        )
        for v in report.violations:
            console.print(f"  [{v.severity.value}] {v.rule_id}: {v.message}")

    if not report.passed:
        raise typer.Exit(code=1)


@app.command("validate")
def cmd_validate(
    epro_path: Path = typer.Argument(..., help="Path to .epro project archive."),
    as_json: bool = typer.Option(False, "--json", help="Output full validation report as JSON."),
) -> None:
    """Validate project schema, run ERC across all schematics, and run DRC across all boards."""
    _, project_info, lib_registry, sch_docs, pcb_docs = _load_project_bundle(epro_path)

    erc_report: ErcReport | None = None
    if sch_docs:
        erc_report = SCH_DRC().check(
            sch_docs,
            lib_registry=lib_registry,
            raise_on_error=False,
        )

    drc_reports: list[dict[str, Any]] = []
    drc_all_passed = True
    for brd_meta, pcb_doc in zip(project_info.boards, pcb_docs):
        rep = PCB_DRC().check(pcb_doc, raise_on_error=False)
        if not rep.passed:
            drc_all_passed = False
        drc_reports.append(
            {
                "board_uuid": brd_meta.uuid,
                "board_name": brd_meta.name,
                "report": rep.model_dump(mode="json"),
            }
        )

    erc_passed = True if erc_report is None else erc_report.passed
    overall_passed = erc_passed and drc_all_passed
    result = {
        "passed": overall_passed,
        "project_uuid": project_info.uuid,
        "project_name": project_info.name,
        "schematic_pages": len(sch_docs),
        "boards": len(pcb_docs),
        "erc": erc_report.model_dump(mode="json") if erc_report is not None else None,
        "drc": drc_reports,
    }

    if as_json:
        _emit_json(result)
    else:
        console = _console()
        status = "[green]PASSED[/green]" if overall_passed else "[red]FAILED[/red]"
        console.print(f"Project Validation [{project_info.name}]: {status}")
        if erc_report is not None:
            console.print(
                f"  ERC: {'PASSED' if erc_report.passed else 'FAILED'} "
                f"({erc_report.error_count} errors, {erc_report.warning_count} warnings)"
            )
        for item in drc_reports:
            rep_d = item["report"]
            console.print(
                f"  DRC [{item['board_name']}]: {'PASSED' if rep_d['passed'] else 'FAILED'} "
                f"({rep_d['error_count']} errors, {rep_d['warning_count']} warnings)"
            )

    if not overall_passed:
        raise typer.Exit(code=1)


@app.command("export-mfg")
def cmd_export_mfg(
    epro_path: Path = typer.Argument(..., help="Path to .epro project archive."),
    out: Path = typer.Option(
        ...,
        "--out",
        "-o",
        help="Output directory for Gerber, Excellon drill, BOM, CPL, and netlist report.",
    ),
    board: str | None = typer.Option(
        None,
        "--board",
        "-b",
        help="Board UUID or name (defaults to the single board if exactly one exists).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output exported file paths as JSON."),
) -> None:
    """Export PCB manufacturing outputs (Gerber RS-274X, Excellon, BOM, CPL, netlist) from .epro."""
    project, project_info, _, _, pcb_docs = _load_project_bundle(epro_path)
    selected_meta, pcb_doc = _select_board(project, project_info, pcb_docs, board)

    try:
        exported = PCB_ManufactureData().export_all(pcb_doc, out)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    serialized = {name: str(path) for name, path in exported.items()}
    if as_json:
        _emit_json(
            {
                "board_uuid": selected_meta.uuid,
                "board_name": selected_meta.name,
                "output_dir": str(Path(out).resolve()),
                "files": serialized,
            }
        )
        return

    console = _console()
    console.print(
        f"[green]Exported {len(serialized)} manufacturing files for board {selected_meta.name}[/green] -> {Path(out).resolve()}"
    )
    for key, path_str in sorted(serialized.items()):
        console.print(f"  - {key}: {path_str}")


def _build_fab_profile(fab_tier: str, thickness: float) -> FabCapabilityProfile:
    clean_tier = fab_tier.strip().lower()
    if clean_tier == "standard":
        return FabCapabilityProfile.standard(board_thickness_mm=thickness)
    if clean_tier == "precision":
        return FabCapabilityProfile.precision(board_thickness_mm=thickness)
    raise ValidationError(
        f"fab_tier must be 'standard' or 'precision', got {fab_tier!r}",
        details={"fab_tier": fab_tier},
    )


def _write_text_file(out: Path, content: str) -> str:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(content, encoding="utf-8")
    return str(out.resolve())


def _render_prototype_review_console(
    report: PrototypeReviewReport,
    *,
    board_label: str | None = None,
    md_written: str | None = None,
    json_written: str | None = None,
) -> None:
    console = _console()
    status = "[green]PASSED[/green]" if report.passed else "[red]FAILED[/red]"
    label = f" [{board_label}]" if board_label else ""
    s = report.summary
    console.print(
        f"Prototype Review{label} {status}: "
        f"tier={s.recommended_fab_tier.value} | "
        f"{len(report.gerber_layers)} Gerber(s), {len(report.drill_layers)} drill file(s), "
        f"{s.bom_rows} BOM row(s), {s.cpl_rows} CPL row(s) | "
        f"{s.error_count} error(s), {s.warning_count} warning(s), {s.info_count} info"
    )
    for iss in report.issues:
        file_tag = f" ({iss.file})" if iss.file else ""
        console.print(f"  [{iss.severity}] {iss.code}{file_tag}: {iss.message}")
    if md_written:
        console.print(f"  Markdown report: {md_written}")
    if json_written:
        console.print(f"  JSON report:     {json_written}")


@app.command("verify-mfg")
def cmd_verify_mfg(
    target: Path = typer.Argument(
        ...,
        help="Manufacturing output directory OR project archive (.epro, .epro2, .eprj2, .eprj3).",
    ),
    board: str | None = typer.Option(
        None,
        "--board",
        "-b",
        help="Board UUID or name when target is a project archive (defaults to single board).",
    ),
    min_aperture: float = typer.Option(
        0.08,
        "--min-aperture",
        help="Minimum allowed Gerber aperture size in mm (DFM004).",
    ),
    min_drill: float | None = typer.Option(
        None,
        "--min-drill",
        help="Minimum allowed Excellon drill diameter in mm (default: 0.15, or fab-tier limit with --deep).",
    ),
    deep: bool = typer.Option(
        False,
        "--deep",
        help="Enable production-grade deep Gerber/Excellon & complex board DFM review.",
    ),
    fab_tier: str = typer.Option(
        "standard",
        "--fab-tier",
        help="Fabrication capability profile for --deep ('standard' or 'precision').",
    ),
    thickness: float = typer.Option(
        1.6,
        "--thickness",
        help="Board thickness in mm used for drill aspect-ratio checks in --deep mode.",
    ),
    solder_mask_expansion: float = typer.Option(
        0.0,
        "--solder-mask-expansion",
        help="Solder mask expansion per side in mm when exporting from a project archive.",
    ),
    report_md: Path | None = typer.Option(
        None,
        "--report-md",
        help="Optional Markdown report path (requires --deep).",
    ),
    report_json: Path | None = typer.Option(
        None,
        "--report-json",
        help="Optional JSON report path (requires --deep).",
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
        help="Allow overwriting existing --report-md or --report-json output files.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Output DFM verification report as JSON.",
    ),
) -> None:
    """Verify PCB manufacturing outputs (Gerber RS-274X, Excellon, BOM, CPL) against DFM rules."""
    if not target.exists():
        _console(stderr=True).print(f"[red]Error: Target path does not exist: {target}[/red]")
        raise typer.Exit(code=1)

    if not deep and (report_md is not None or report_json is not None):
        _console(stderr=True).print(
            "[red]Error: --report-md and --report-json require --deep.[/red]"
        )
        raise typer.Exit(code=1)

    try:
        expansion = require_non_negative(solder_mask_expansion, "solder_mask_expansion")
        if deep:
            if report_md is not None:
                _prepare_json_output_path(report_md, overwrite=overwrite)
            if report_json is not None:
                _prepare_json_output_path(report_json, overwrite=overwrite)
            profile = _build_fab_profile(fab_tier, thickness)
            deep_rules = DeepDfmRules(
                min_aperture_mm=min_aperture,
                min_drill_mm=min_drill,
            )
            reviewer = PCB_DfmReviewer(profile=profile, rules=deep_rules)
        else:
            rules = DfmRules(
                min_aperture_mm=min_aperture,
                min_drill_mm=0.15 if min_drill is None else min_drill,
            )
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc

    is_project = target.is_file() or (
        target.is_dir()
        and (target.suffix.lower() == ".eprj3" or (target / "project.json").is_file())
    )

    selected_board_name: str | None = None
    try:
        if deep:
            if is_project:
                project, project_info, lib_reg, _, pcb_docs = _load_project_bundle(target)
                selected_meta, pcb_doc = _select_board(project, project_info, pcb_docs, board)
                selected_board_name = selected_meta.name
                deep_report = reviewer.review_prototype(
                    pcb_doc,
                    lib_registry=lib_reg,
                    solder_mask_expansion_mm=expansion,
                )
                deep_report = deep_report.model_copy(update={"target": str(target.resolve())})
            else:
                deep_report = reviewer.review_manufacturing_dir(target)

            md_written: str | None = None
            json_written: str | None = None
            if report_md is not None:
                md_written = _write_text_file(
                    report_md, format_prototype_review_markdown(deep_report)
                )
            if report_json is not None:
                json_written = _write_json_file(
                    report_json, deep_report.model_dump(mode="json")
                )

            if as_json:
                _emit_json(deep_report.model_dump(mode="json"))
            else:
                _render_prototype_review_console(
                    deep_report,
                    board_label=selected_board_name,
                    md_written=md_written,
                    json_written=json_written,
                )
            if not deep_report.passed:
                raise typer.Exit(code=1)
            return

        if is_project:
            project, project_info, _, _, pcb_docs = _load_project_bundle(target)
            selected_meta, pcb_doc = _select_board(project, project_info, pcb_docs, board)
            selected_board_name = selected_meta.name
            with tempfile.TemporaryDirectory(prefix="jlceda_verify_mfg_") as tmp_dir:
                PCB_ManufactureData().export_all(
                    pcb_doc, tmp_dir, solder_mask_expansion_mm=expansion
                )
                report: DfmVerifyReport = verify_manufacturing_dir(tmp_dir, rules=rules)
            report = report.model_copy(update={"target": str(target.resolve())})
        else:
            report = verify_manufacturing_dir(target, rules=rules)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        _emit_json(report.model_dump(mode="json"))
    else:
        console = _console()
        status = "[green]PASSED[/green]" if report.passed else "[red]FAILED[/red]"
        label = f" [{selected_board_name}]" if selected_board_name else ""
        error_count = sum(1 for iss in report.issues if iss.severity == "ERROR")
        warn_count = sum(1 for iss in report.issues if iss.severity == "WARNING")
        console.print(
            f"DFM Verification{label} {status}: "
            f"{len(report.gerber_files)} Gerber(s), {len(report.drill_files)} drill file(s), "
            f"{report.bom_rows} BOM row(s), {report.cpl_rows} CPL row(s) | "
            f"{error_count} error(s), {warn_count} warning(s)"
        )
        for iss in report.issues:
            file_tag = f" ({iss.file})" if iss.file else ""
            console.print(f"  [{iss.severity}] {iss.code}{file_tag}: {iss.message}")

    if not report.passed:
        raise typer.Exit(code=1)


@app.command("review-mfg")
def cmd_review_mfg(
    target: Path = typer.Argument(
        ...,
        help="Manufacturing output directory OR project archive (.epro, .epro2, .eprj2, .eprj3).",
    ),
    board: str | None = typer.Option(
        None,
        "--board",
        "-b",
        help="Board UUID or name when target is a project archive (defaults to single board).",
    ),
    fab_tier: str = typer.Option(
        "standard",
        "--fab-tier",
        help="Fabrication capability profile ('standard' or 'precision').",
    ),
    thickness: float = typer.Option(
        1.6,
        "--thickness",
        help="Board thickness in mm used for drill aspect-ratio checks.",
    ),
    solder_mask_expansion: float = typer.Option(
        0.0,
        "--solder-mask-expansion",
        help="Solder mask expansion per side in mm when exporting from a project archive.",
    ),
    min_trace_width: float | None = typer.Option(
        None,
        "--min-trace-width",
        help="Override minimum copper trace width in mm.",
    ),
    min_trace_space: float | None = typer.Option(
        None,
        "--min-trace-space",
        help="Override minimum copper-to-copper spacing in mm.",
    ),
    min_drill: float | None = typer.Option(
        None,
        "--min-drill",
        help="Override minimum Excellon drill diameter in mm.",
    ),
    min_annular_ring: float | None = typer.Option(
        None,
        "--min-annular-ring",
        help="Override minimum plated drill annular ring in mm.",
    ),
    min_mask_bridge: float | None = typer.Option(
        None,
        "--min-mask-bridge",
        help="Override minimum solder mask dam/bridge width in mm.",
    ),
    report_md: Path | None = typer.Option(
        None,
        "--report-md",
        help="Optional Markdown prototype review report path.",
    ),
    report_json: Path | None = typer.Option(
        None,
        "--report-json",
        help="Optional JSON prototype review report path.",
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
        help="Allow overwriting existing --report-md or --report-json output files.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Output prototype review report as JSON.",
    ),
) -> None:
    """Run production-grade prototype manufacturing review (deep Gerber/Excellon + complex board DFM)."""
    if not target.exists():
        _console(stderr=True).print(f"[red]Error: Target path does not exist: {target}[/red]")
        raise typer.Exit(code=1)

    try:
        expansion = require_non_negative(solder_mask_expansion, "solder_mask_expansion")
        if report_md is not None:
            _prepare_json_output_path(report_md, overwrite=overwrite)
        if report_json is not None:
            _prepare_json_output_path(report_json, overwrite=overwrite)
        profile = _build_fab_profile(fab_tier, thickness)
        rules = DeepDfmRules(
            min_trace_width_mm=min_trace_width,
            min_trace_space_mm=min_trace_space,
            min_drill_mm=min_drill,
            min_annular_ring_mm=min_annular_ring,
            min_solder_mask_bridge_mm=min_mask_bridge,
        )
        reviewer = PCB_DfmReviewer(profile=profile, rules=rules)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc

    is_project = target.is_file() or (
        target.is_dir()
        and (target.suffix.lower() == ".eprj3" or (target / "project.json").is_file())
    )

    selected_board_name: str | None = None
    try:
        if is_project:
            project, project_info, lib_reg, _, pcb_docs = _load_project_bundle(target)
            selected_meta, pcb_doc = _select_board(project, project_info, pcb_docs, board)
            selected_board_name = selected_meta.name
            report = reviewer.review_prototype(
                pcb_doc,
                lib_registry=lib_reg,
                solder_mask_expansion_mm=expansion,
            )
            report = report.model_copy(update={"target": str(target.resolve())})
        else:
            report = reviewer.review_manufacturing_dir(target)

        md_written: str | None = None
        json_written: str | None = None
        if report_md is not None:
            md_written = _write_text_file(
                report_md, format_prototype_review_markdown(report)
            )
        if report_json is not None:
            json_written = _write_json_file(
                report_json, report.model_dump(mode="json")
            )
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        _emit_json(report.model_dump(mode="json"))
    else:
        _render_prototype_review_console(
            report,
            board_label=selected_board_name,
            md_written=md_written,
            json_written=json_written,
        )

    if not report.passed:
        raise typer.Exit(code=1)


@app.command("autoroute")
def cmd_autoroute(
    epro_path: Path = typer.Argument(..., help="Path to source project archive."),
    out: Path = typer.Option(
        ...,
        "--out",
        "-o",
        help="Destination project archive path (.epro or .epro2) containing the routed board.",
    ),
    board: str | None = typer.Option(
        None,
        "--board",
        "-b",
        help="Board UUID or name (defaults to the single board if exactly one exists).",
    ),
    auto_place: bool = typer.Option(
        False,
        "--auto-place",
        help="Run deterministic force-directed component placement before routing.",
    ),
    grid: float = typer.Option(
        0.25,
        "--grid",
        help="Routing grid pitch in mm.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output autoroute report as JSON."),
) -> None:
    """Optionally auto-place and multi-layer A* auto-route a PCB board, saving to a project archive."""
    project, project_info, _, _, pcb_docs = _load_project_bundle(epro_path)
    selected_meta, pcb_doc = _select_board(project, project_info, pcb_docs, board)

    place_report: AutoPlaceReport | None = None
    try:
        if auto_place:
            place_report = auto_place_components(pcb_doc)
        route_cfg = AutoRouteConfig(grid_mm=grid)
        route_report = auto_route_board(pcb_doc, config=route_cfg)
        project.update_board_data(selected_meta.uuid, pcb_doc.to_dict())
        saved_path = project.save_project(out, overwrite=True)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    payload = {
        "board_uuid": selected_meta.uuid,
        "board_name": selected_meta.name,
        "output_path": str(saved_path),
        "auto_place": place_report.model_dump(mode="json") if place_report is not None else None,
        "autoroute": route_report.model_dump(mode="json"),
    }
    if as_json:
        _emit_json(payload)
        return

    console = _console()
    if place_report is not None:
        console.print(
            f"[cyan]Auto-placed {selected_meta.name}[/cyan]: moved={place_report.components_moved}, "
            f"HPWL {place_report.hpwl_before_mm:.2f} -> {place_report.hpwl_after_mm:.2f} mm, "
            f"overlaps={place_report.overlapping_pairs}"
        )
    console.print(
        f"[green]Autorouted {selected_meta.name}[/green] -> {saved_path}: "
        f"{route_report.nets_routed}/{route_report.nets_attempted} nets routed, "
        f"{route_report.tracks_created} tracks, {route_report.vias_created} vias, "
        f"remaining_airwires={route_report.remaining_airwires}, "
        f"total_length={route_report.total_length_mm:.2f} mm"
    )
    if route_report.failed_nets:
        console.print(f"  [yellow]Failed nets:[/yellow] {', '.join(route_report.failed_nets)}")


@app.command("panelize")
def cmd_panelize(
    epro_path: Path = typer.Argument(..., help="Path to source project archive."),
    out: Path = typer.Option(
        ...,
        "--out",
        "-o",
        help="Destination project archive path (.epro or .epro2) containing the panelized board.",
    ),
    board: str | None = typer.Option(
        None,
        "--board",
        "-b",
        help="Board UUID or name (defaults to the single board if exactly one exists).",
    ),
    rows: int = typer.Option(2, "--rows", help="Number of board rows in the panel."),
    cols: int = typer.Option(2, "--cols", help="Number of board columns in the panel."),
    mode: str = typer.Option(
        "vcut",
        "--mode",
        "-m",
        help="Separation mode: 'vcut' or 'mousebites'.",
    ),
    rail: float = typer.Option(
        5.0,
        "--rail",
        help="Top and bottom breakaway rail width in mm (0 to disable rails).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output panelization report as JSON."),
) -> None:
    """Tile a PCB board into a production panel (V-Cut or Mousebites) and save to a project archive."""
    clean_mode = mode.strip().lower()
    if clean_mode not in (PanelSeparationMode.VCUT.value, PanelSeparationMode.MOUSEBITES.value):
        _console(stderr=True).print(
            f"[red]Error: --mode must be 'vcut' or 'mousebites', got {mode!r}[/red]"
        )
        raise typer.Exit(code=1)

    project, project_info, _, _, pcb_docs = _load_project_bundle(epro_path)
    selected_meta, pcb_doc = _select_board(project, project_info, pcb_docs, board)

    try:
        cfg = PanelConfig(
            rows=rows,
            cols=cols,
            separation_mode=PanelSeparationMode(clean_mode),
            rail_width_mm=rail,
        )
        panel_doc, report = panelize_board(pcb_doc, config=cfg)
        project.update_board_data(selected_meta.uuid, panel_doc.to_dict())
        saved_path = project.save_project(out, overwrite=True)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    payload = {
        "board_uuid": selected_meta.uuid,
        "board_name": selected_meta.name,
        "panel_board_name": panel_doc.name,
        "output_path": str(saved_path),
        "report": report.model_dump(mode="json"),
    }
    if as_json:
        _emit_json(payload)
        return

    console = _console()
    console.print(
        f"[green]Panelized {selected_meta.name}[/green] ({report.rows}x{report.cols} "
        f"{report.separation_mode.value}, {report.panel_width_mm:.2f}x{report.panel_height_mm:.2f} mm) "
        f"-> {saved_path}"
    )
    console.print(
        f"  Boards: {report.board_count} | V-Cut lines: {report.vcut_lines} | "
        f"Mousebite holes: {report.mousebite_holes} | Tooling holes: {report.tooling_holes} | "
        f"Fiducials: {report.fiducials}"
    )


@app.command("export-step")
def cmd_export_step(
    epro_path: Path = typer.Argument(..., help="Path to source project archive."),
    out: Path = typer.Option(
        ...,
        "--out",
        "-o",
        help="Destination STEP AP214 file path (e.g. board.step).",
    ),
    board: str | None = typer.Option(
        None,
        "--board",
        "-b",
        help="Board UUID or name (defaults to the single board if exactly one exists).",
    ),
    thickness: float = typer.Option(
        1.6,
        "--thickness",
        help="PCB substrate thickness in mm.",
    ),
    detail: str = typer.Option(
        "standard",
        "--detail",
        help="STEP geometry detail level: 'standard' or 'detailed'.",
    ),
    include_holes: bool = typer.Option(
        True,
        "--include-holes/--no-include-holes",
        help="Cut cutouts and drill holes into substrate when --detail=detailed.",
    ),
    include_colors: bool = typer.Option(
        True,
        "--include-colors/--no-include-colors",
        help="Emit AP214 surface colors when --detail=detailed.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output STEP export report as JSON."),
) -> None:
    """Export a PCB board and placed components to ISO-10303-21 STEP AP214 3D geometry."""
    clean_detail = detail.strip().lower()
    if clean_detail not in ("standard", "detailed"):
        _console(stderr=True).print(
            f"[red]Error: --detail must be 'standard' or 'detailed', got {detail!r}[/red]"
        )
        raise typer.Exit(code=1)

    project, project_info, _, _, pcb_docs = _load_project_bundle(epro_path)
    selected_meta, pcb_doc = _select_board(project, project_info, pcb_docs, board)

    try:
        opts = StepExportOptions(
            board_thickness_mm=thickness,
            output_path=out,
            detail_level=clean_detail,  # type: ignore[arg-type]
            include_holes=include_holes,
            include_colors=include_colors,
        )
        _, report = export_board_step(pcb_doc, options=opts)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    payload = report.model_dump(mode="json")
    payload["board_uuid"] = selected_meta.uuid
    if as_json:
        _emit_json(payload)
        return

    console = _console()
    console.print(
        f"[green]Exported STEP AP214 ({report.detail_level}) for {report.board_name}[/green] "
        f"({report.solid_count} solids, {report.component_count} components, "
        f"{report.entity_count} entities, thickness={report.board_thickness_mm:.2f} mm) "
        f"-> {report.output_path}"
    )


@app.command("view")
def cmd_view(
    epro_path: Path = typer.Argument(
        ...,
        help="Path to source project archive (.epro, .epro2, .eprj2, .eprj3).",
    ),
    out: Path = typer.Option(
        ...,
        "--out",
        "-o",
        help="Destination HTML5 viewer file path (.html or .htm).",
    ),
    board: str | None = typer.Option(
        None,
        "--board",
        "-b",
        help="Board UUID or name (defaults to single board).",
    ),
    title: str | None = typer.Option(
        None,
        "--title",
        help="Optional custom viewer title.",
    ),
    drc: bool = typer.Option(
        True,
        "--drc/--no-drc",
        help="Include DRC violation overlay.",
    ),
    dfm: bool = typer.Option(
        True,
        "--dfm/--no-dfm",
        help="Include deep prototype DFM issue overlay.",
    ),
    fab_tier: str = typer.Option(
        "standard",
        "--fab-tier",
        help="Fabrication capability tier ('standard' or 'precision').",
    ),
    thickness: float = typer.Option(
        1.6,
        "--thickness",
        help="Board thickness in mm for DFM checks.",
    ),
    clipped_pours: bool = typer.Option(
        True,
        "--clipped-pours/--no-clipped-pours",
        help="Render boolean-clipped copper pours and thermal spokes.",
    ),
    islands: bool = typer.Option(
        True,
        "--islands/--no-islands",
        help="Include removed dead-copper islands overlay.",
    ),
    ratsnest: bool = typer.Option(
        True,
        "--ratsnest/--no-ratsnest",
        help="Include unrouted MST airwires overlay.",
    ),
    solder_mask_expansion: float = typer.Option(
        0.0,
        "--solder-mask-expansion",
        help="Solder mask expansion per side in mm.",
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite/--no-overwrite",
        help="Allow overwriting an existing --out HTML file.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Output viewer export summary as JSON.",
    ),
) -> None:
    """Export a PCB board to a self-contained interactive offline HTML5 2D viewer."""
    project: DMT_Project | None = None
    try:
        if out.suffix.lower() not in (".html", ".htm"):
            raise ValidationError(
                f"Output path must have a .html or .htm suffix, got {out.suffix!r}",
                details={"output_path": str(out)},
            )
        if out.is_dir():
            raise ValidationError(
                f"Output path must be a file path, not a directory: {out}",
                details={"output_path": str(out)},
            )
        clean_tier = fab_tier.strip().lower()
        if clean_tier not in ("standard", "precision"):
            raise ValidationError(
                f"fab_tier must be 'standard' or 'precision', got {fab_tier!r}",
                details={"fab_tier": fab_tier},
            )
        clean_thickness = require_positive(thickness, "thickness")
        clean_expansion = require_non_negative(
            solder_mask_expansion, "solder_mask_expansion"
        )
        _prepare_json_output_path(out, overwrite=overwrite)
        opts = BoardViewerOptions(
            title=title,
            output_path=out,
            include_clipped_pours=clipped_pours,
            include_removed_islands=islands,
            include_drc=drc,
            include_dfm=dfm,
            fab_tier=clean_tier,  # type: ignore[arg-type]
            board_thickness_mm=clean_thickness,
            solder_mask_expansion_mm=clean_expansion,
            include_ratsnest=ratsnest,
            overwrite=overwrite,
        )

        project, project_info, lib_reg, _, pcb_docs = _load_project_bundle(epro_path)
        selected_meta, pcb_doc = _select_board(project, project_info, pcb_docs, board)
        _, summary = export_board_viewer(pcb_doc, options=opts, lib_registry=lib_reg)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    finally:
        if project is not None and project.is_open():
            project.close_project()

    payload = summary.model_dump(mode="json")
    payload["board_uuid"] = selected_meta.uuid
    if as_json:
        _emit_json(payload)
        return

    console = _console()
    console.print(
        f"[green]Exported HTML5 viewer for {summary.board_name}[/green] "
        f"({summary.copper_layers}L, {summary.component_count} components, "
        f"{summary.pad_count} pads, {summary.track_count} tracks, "
        f"{summary.via_count} vias, {summary.pour_count} pours) -> {summary.output_path}"
    )
    console.print(
        f"  Clipped faces: {summary.clipped_face_count} | "
        f"Removed islands: {summary.removed_island_count} | "
        f"Thermal spokes: {summary.thermal_spoke_count} | "
        f"Ratsnest: {summary.ratsnest_count} | "
        f"DRC: {summary.drc_errors}E/{summary.drc_warnings}W | "
        f"DFM: {summary.dfm_errors}E/{summary.dfm_warnings}W | "
        f"Size: {summary.html_bytes} bytes"
    )


@app.command("view-sch")
def cmd_view_sch(
    epro_path: Path = typer.Argument(
        ...,
        help="Path to source project archive (.epro, .epro2, .eprj2, .eprj3).",
    ),
    out: Path = typer.Option(
        ...,
        "--out",
        "-o",
        help="Destination HTML5 viewer file path (.html or .htm).",
    ),
    title: str | None = typer.Option(
        None,
        "--title",
        help="Optional custom viewer title.",
    ),
    page: str | None = typer.Option(
        None,
        "--page",
        "-p",
        help="Schematic page UUID or name to show first (defaults to the first page).",
    ),
    erc: bool = typer.Option(
        True,
        "--erc/--no-erc",
        help="Include the ERC violation overlay and issue list.",
    ),
    net_labels: bool = typer.Option(
        True,
        "--net-labels/--no-net-labels",
        help="Show net labels, power and ground flags initially.",
    ),
    pin_numbers: bool = typer.Option(
        True,
        "--pin-numbers/--no-pin-numbers",
        help="Show pin numbers initially.",
    ),
    grid: bool = typer.Option(
        True,
        "--grid/--no-grid",
        help="Show the 2.54 mm (100 mil) schematic grid initially.",
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite/--no-overwrite",
        help="Allow overwriting an existing --out HTML file.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Output viewer export summary as JSON.",
    ),
) -> None:
    """Export all schematic pages to a self-contained interactive offline HTML5 2D viewer."""
    project: DMT_Project | None = None
    try:
        if out.suffix.lower() not in (".html", ".htm"):
            raise ValidationError(
                f"Output path must have a .html or .htm suffix, got {out.suffix!r}",
                details={"output_path": str(out)},
            )
        if out.is_dir():
            raise ValidationError(
                f"Output path must be a file path, not a directory: {out}",
                details={"output_path": str(out)},
            )
        _prepare_json_output_path(out, overwrite=overwrite)
        opts = SchematicViewerOptions(
            title=title,
            include_erc=erc,
            include_net_labels=net_labels,
            include_pin_numbers=pin_numbers,
            include_grid=grid,
            page_uuid=page,
        )
        project, project_info, lib_reg, sch_docs, _ = _load_project_bundle(epro_path)
        _, summary = export_schematic_viewer(
            sch_docs,
            out,
            lib_registry=lib_reg,
            project_name=project_info.name,
            options=opts,
        )
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    finally:
        if project is not None and project.is_open():
            project.close_project()

    payload = summary.model_dump(mode="json")
    if as_json:
        _emit_json(payload)
        return

    console = _console()
    console.print(
        f"[green]Exported HTML5 schematic viewer for {summary.project_name}[/green] "
        f"({summary.page_count} pages, {summary.component_count} components, "
        f"{summary.pin_count} pins, {summary.wire_count} wires, "
        f"{summary.net_count} nets) -> {summary.output_path}"
    )
    erc_text = (
        "off"
        if summary.erc_passed is None
        else f"{'PASS' if summary.erc_passed else 'FAIL'} {summary.erc_errors}E/{summary.erc_warnings}W"
    )
    console.print(
        f"  Buses: {summary.bus_count} | Net flags: {summary.net_flag_count} | "
        f"Junctions: {summary.junction_count} | No-connects: {summary.no_connect_count} | "
        f"ERC: {erc_text} | Size: {summary.html_bytes} bytes"
    )


def _prepare_json_output_path(out: Path, *, overwrite: bool) -> Path:
    if out.is_symlink() or (out.exists() and not overwrite):
        raise ConflictError(
            f"Output file already exists: {out}. Pass --overwrite to replace.",
            details={"output_path": str(out)},
        )
    return out


def _write_json_file(out: Path, payload: Any) -> str:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(out.resolve())


@app.command("quote-bom")
def cmd_quote_bom(
    epro_path: Path = typer.Argument(..., help="Path to source project archive."),
    qty: int = typer.Option(
        10,
        "--qty",
        "-q",
        help="Number of assembled boards to quote.",
    ),
    out: Path | None = typer.Option(
        None,
        "--out",
        "-o",
        help="Optional output path for quoted BOM CSV.",
    ),
    online: bool = typer.Option(
        True,
        "--online/--offline",
        help="Fetch live USD pricing and stock from LCSC online (use --offline for bundled catalog only).",
    ),
    strict_online: bool = typer.Option(
        False,
        "--strict-online",
        help="Fail instead of falling back to the offline catalog when online pricing cannot be reached.",
    ),
    timeout: float = typer.Option(
        10.0,
        "--timeout",
        help="HTTP timeout in seconds for online LCSC requests.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output BOM quote report as JSON."),
) -> None:
    """Quote project BOM cost and stock availability using live LCSC online pricing with offline fallback."""
    project, project_info, lib_registry, sch_docs, pcb_docs = _load_project_bundle(epro_path)

    try:
        bom_rows = extract_project_bom_rows(sch_docs, pcb_docs, lib_registry)
        client = LcscPricingClient(
            online=online,
            fallback_to_offline=not strict_online,
            timeout=timeout,
        )
        report = client.quote_bom(bom_rows, boards_qty=qty)
        saved_csv: str | None = None
        if out is not None:
            client.export_quote_csv(report, output_path=out)
            saved_csv = str(Path(out).resolve())
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    finally:
        if project.is_open():
            project.close_project()

    payload = report.model_dump(mode="json")
    payload["project_name"] = project_info.name
    if saved_csv is not None:
        payload["output_path"] = saved_csv

    if as_json:
        _emit_json(payload)
        return

    console = _console()
    mode_tag = "online" if report.online_enabled else "offline"
    if report.fallback_used:
        mode_tag = "online (with offline fallback)"
    console.print(
        f"[bold]BOM Quote [{project_info.name}][/bold] ({report.boards_qty} boards, {mode_tag}): "
        f"Total=${report.total_cost_usd:.4f} USD | Unit=${report.unit_board_cost_usd:.4f}/board | "
        f"Priced={report.priced_lines} | Unpriced={report.unpriced_lines}"
    )
    table = Table(title="LCSC BOM Pricing")
    table.add_column("Designators", style="cyan")
    table.add_column("LCSC Part")
    table.add_column("MPN")
    table.add_column("Total Qty", justify="right")
    table.add_column("Unit USD", justify="right")
    table.add_column("Line USD", justify="right")
    table.add_column("Status")
    for line in report.lines:
        table.add_row(
            line.designators,
            line.lcsc_part or "-",
            line.mpn,
            str(line.total_qty),
            f"{line.unit_price_usd:.4f}" if line.unit_price_usd is not None else "-",
            f"{line.line_total_usd:.4f}" if line.line_total_usd is not None else "-",
            line.status,
        )
    console.print(table)
    for warn in report.warnings:
        console.print(f"  [yellow]Warning:[/yellow] {warn}")
    for warn in report.stock_warnings:
        console.print(f"  [yellow]Stock:[/yellow] {warn}")
    if saved_csv is not None:
        console.print(f"Saved quote CSV -> {saved_csv}")


@app.command("search-lcsc")
def cmd_search_lcsc(
    query: str = typer.Argument(..., help="Search keyword or part number for LCSC / EasyEDA Pro catalog."),
    page: int = typer.Option(1, "--page", help="1-indexed search result page."),
    limit: int = typer.Option(20, "--limit", help="Maximum results per page (1..100)."),
    timeout: float = typer.Option(10.0, "--timeout", help="HTTP timeout in seconds."),
    as_json: bool = typer.Option(False, "--json", help="Output search hits as JSON."),
) -> None:
    """Search the online LCSC / EasyEDA Pro component catalog."""
    try:
        client = LcscOnlineClient(timeout=timeout)
        hits = client.search(query, page=page, limit=limit)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        _emit_json(
            {
                "query": query,
                "page": page,
                "limit": limit,
                "count": len(hits),
                "results": [hit.model_dump(mode="json") for hit in hits],
            }
        )
        return

    console = _console()
    table = Table(title=f"LCSC Online Search ({len(hits)} hits for {query!r})")
    table.add_column("LCSC Part", style="cyan", no_wrap=True)
    table.add_column("MPN")
    table.add_column("Package")
    table.add_column("Manufacturer")
    table.add_column("Stock", justify="right")
    table.add_column("Class")
    for hit in hits:
        table.add_row(
            hit.lcsc_part,
            hit.mpn or "-",
            hit.package or "-",
            hit.manufacturer or "-",
            str(hit.stock),
            hit.jlcpcb_part_class or "-",
        )
    console.print(table)


@app.command("fetch-part")
def cmd_fetch_part(
    lcsc_part: str = typer.Argument(..., help="LCSC part code (e.g. C25804, C6186)."),
    pricing: bool = typer.Option(
        True,
        "--pricing/--no-pricing",
        help="Include live USD pricing and stock lookup.",
    ),
    out: Path | None = typer.Option(
        None,
        "--out",
        "-o",
        help="Optional output JSON file path for exported library and component metadata.",
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
        help="Allow overwriting an existing --out file.",
    ),
    timeout: float = typer.Option(10.0, "--timeout", help="HTTP timeout in seconds."),
    as_json: bool = typer.Option(False, "--json", help="Output fetched component bundle as JSON."),
) -> None:
    """Fetch an online LCSC component (symbol, footprint, device, and optional pricing)."""
    try:
        if out is not None:
            _prepare_json_output_path(out, overwrite=overwrite)
        client = LcscOnlineClient(timeout=timeout)
        bundle = client.fetch_component(lcsc_part, include_pricing=pricing)
        saved_out: str | None = None
        if out is not None:
            reg = LIB_LibrariesList(include_standard_parts=False)
            reg.import_lcsc_bundle(bundle, overwrite=True)
            export_payload = {
                "lcsc_part": bundle.lcsc_part,
                "title": bundle.title,
                "mpn": bundle.mpn,
                "manufacturer": bundle.manufacturer,
                "description": bundle.description,
                "package": bundle.package,
                "classification": bundle.classification.value,
                "jlcpcb_part_class": bundle.jlcpcb_part_class,
                "datasheet_url": bundle.datasheet_url,
                "product_url": bundle.product_url,
                "uuid_3d": bundle.uuid_3d,
                "quote": bundle.quote.model_dump(mode="json") if bundle.quote is not None else None,
                "warnings": list(bundle.warnings),
                "source": bundle.source,
                "library": reg.export_library(),
            }
            saved_out = _write_json_file(out, export_payload)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    payload = {
        "lcsc_part": bundle.lcsc_part,
        "title": bundle.title,
        "mpn": bundle.mpn,
        "manufacturer": bundle.manufacturer,
        "description": bundle.description,
        "package": bundle.package,
        "classification": bundle.classification.value,
        "jlcpcb_part_class": bundle.jlcpcb_part_class,
        "datasheet_url": bundle.datasheet_url,
        "product_url": bundle.product_url,
        "uuid_3d": bundle.uuid_3d,
        "device_name": bundle.device.name,
        "symbol_name": bundle.symbol.name,
        "footprint_name": bundle.footprint.name if bundle.footprint is not None else None,
        "is_virtual": bundle.device.is_virtual,
        "pin_count": len(bundle.symbol.pins),
        "pad_count": len(bundle.footprint.pads) if bundle.footprint is not None else 0,
        "pin_map": dict(bundle.device.pin_map),
        "quote": bundle.quote.model_dump(mode="json") if bundle.quote is not None else None,
        "warnings": list(bundle.warnings),
        "source": bundle.source,
        "output_path": saved_out,
    }
    if as_json:
        _emit_json(payload)
        return

    console = _console()
    console.print(
        f"[bold]{bundle.lcsc_part}[/bold] ({bundle.mpn or bundle.title}) | "
        f"Mfg: {bundle.manufacturer or '-'} | Pkg: {bundle.package or '-'} | "
        f"Class: {bundle.classification.value}"
    )
    console.print(
        f"  Device: {bundle.device.name} | Symbol: {bundle.symbol.name} ({len(bundle.symbol.pins)} pins) | "
        f"Footprint: {bundle.footprint.name if bundle.footprint else 'None'} "
        f"({len(bundle.footprint.pads) if bundle.footprint else 0} pads)"
    )
    if bundle.quote is not None:
        first_price = (
            f"${bundle.quote.price_tiers[0].unit_price_usd:.4f} (qty>={bundle.quote.price_tiers[0].min_qty})"
            if bundle.quote.price_tiers
            else "N/A"
        )
        console.print(
            f"  Stock: {bundle.quote.stock} | MOQ: {bundle.quote.moq} | Price: {first_price}"
        )
    for warn in bundle.warnings:
        console.print(f"  [yellow]Warning:[/yellow] {warn}")
    if saved_out is not None:
        console.print(f"Saved component JSON -> {saved_out}")


@app.command("fetch-footprint")
def cmd_fetch_footprint(
    lcsc_part: str = typer.Argument(..., help="LCSC part code (e.g. C25804, C7950)."),
    out: Path | None = typer.Option(
        None,
        "--out",
        "-o",
        help="Optional output JSON file path for LIB_Footprint.",
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
        help="Allow overwriting an existing --out file.",
    ),
    timeout: float = typer.Option(10.0, "--timeout", help="HTTP timeout in seconds."),
    as_json: bool = typer.Option(False, "--json", help="Output fetched footprint as JSON."),
) -> None:
    """Fetch only the PCB footprint for an online LCSC part code."""
    try:
        if out is not None:
            _prepare_json_output_path(out, overwrite=overwrite)
        client = LcscOnlineClient(timeout=timeout)
        footprint = client.fetch_footprint(lcsc_part)
        saved_out: str | None = None
        if out is not None:
            saved_out = _write_json_file(out, footprint.model_dump(mode="json"))
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    payload = footprint.model_dump(mode="json")
    if saved_out is not None:
        payload["output_path"] = saved_out

    if as_json:
        _emit_json(payload)
        return

    console = _console()
    console.print(
        f"[bold]{footprint.name}[/bold] ({footprint.uuid}) | "
        f"Pads: {len(footprint.pads)} | Silkscreen: {len(footprint.silkscreen)} | "
        f"3D Model: {footprint.step_model or '-'}"
    )
    if footprint.courtyard is not None:
        console.print(
            f"  Courtyard: x=[{footprint.courtyard.min_x}, {footprint.courtyard.max_x}], "
            f"y=[{footprint.courtyard.min_y}, {footprint.courtyard.max_y}] mm"
        )
    if saved_out is not None:
        console.print(f"Saved footprint JSON -> {saved_out}")


@app.command("import-part")
def cmd_import_part(
    lcsc_part: str = typer.Argument(..., help="LCSC part code (e.g. C6186, C25804)."),
    project_path: Path = typer.Argument(
        ...,
        help="Source project archive (.epro, .epro2, .eprj2) or .eprj3 directory.",
    ),
    out: Path | None = typer.Option(
        None,
        "--out",
        "-o",
        help="Destination project archive (.epro or .epro2). Omit for in-place update (requires --overwrite).",
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
        help="Allow overwriting an existing output file, in-place project update, or existing part in library.",
    ),
    pricing: bool = typer.Option(
        True,
        "--pricing/--no-pricing",
        help="Include live USD pricing lookup.",
    ),
    timeout: float = typer.Option(10.0, "--timeout", help="HTTP timeout in seconds."),
    as_json: bool = typer.Option(False, "--json", help="Output import result as JSON."),
) -> None:
    """Fetch an online LCSC part and import it into a project archive's library."""
    project, project_info, lib_reg, _, _ = _load_project_bundle(project_path)
    try:
        source_format = detect_archive_format(project_path)
        dest = out if out is not None else project_path
        if out is None:
            if source_format in (ArchiveFormat.NATIVE_EPRJ2, ArchiveFormat.NATIVE_EPRJ3) or (
                project_path.suffix.lower() in (".eprj2", ".eprj3")
            ):
                raise ValidationError(
                    "Cannot write in-place to read-only .eprj2/.eprj3 project; specify --out <.epro|.epro2>.",
                    details={"project_path": str(project_path), "format": source_format.value},
                )
            if not overwrite:
                raise ConflictError(
                    f"In-place project update requires --overwrite: {project_path}",
                    details={"project_path": str(project_path)},
                )
        else:
            if dest.is_symlink() or (dest.exists() and not overwrite):
                raise ConflictError(
                    f"Output file already exists: {dest}. Pass --overwrite to replace.",
                    details={"output_path": str(dest)},
                )

        dest_suffix = dest.suffix.lower()
        if dest_suffix not in (".epro", ".epro2"):
            raise ValidationError(
                f"Destination project path must end with .epro or .epro2, got {dest.suffix!r}",
                details={"output_path": str(dest)},
            )

        client = LcscOnlineClient(timeout=timeout)
        bundle = client.fetch_component(lcsc_part, include_pricing=pricing)
        device = lib_reg.import_lcsc_bundle(bundle, overwrite=overwrite)
        project_info.libraries = lib_reg.export_library()

        if dest_suffix == ".epro2":
            rep = write_native_project(
                project_info,
                dest,
                target_format=ArchiveFormat.NATIVE_EPRO2,
                overwrite=True,
            )
            saved_path = Path(rep.output_path)
            saved_format = rep.target_format.value
        elif source_format == ArchiveFormat.NATIVE_EPRO_V2:
            rep = write_native_project(
                project_info,
                dest,
                target_format=ArchiveFormat.NATIVE_EPRO_V2,
                overwrite=True,
            )
            saved_path = Path(rep.output_path)
            saved_format = rep.target_format.value
        else:
            saved_path = project.save_project(dest, overwrite=True)
            saved_format = ArchiveFormat.JLCEDA_EPRO.value
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    finally:
        if project.is_open():
            project.close_project()

    payload = {
        "ok": True,
        "lcsc_part": bundle.lcsc_part,
        "device_name": device.name,
        "device_uuid": device.uuid,
        "symbol_name": bundle.symbol.name,
        "footprint_name": bundle.footprint.name if bundle.footprint is not None else None,
        "source_format": source_format.value,
        "format": saved_format,
        "output_path": str(saved_path),
        "warnings": list(bundle.warnings),
    }
    if as_json:
        _emit_json(payload)
        return

    console = _console()
    console.print(
        f"[green]Imported {bundle.lcsc_part}[/green] as {device.name} -> {saved_path} ({saved_format})"
    )
    for warn in bundle.warnings:
        console.print(f"  [yellow]Warning:[/yellow] {warn}")


@live_app.command("ping")
def cmd_live_ping(
    url: str = typer.Option(
        "http://127.0.0.1:8765",
        "--url",
        help="Base URL of the EasyEDA Pro RPC bridge server.",
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        help="Optional Bearer token for bridge authentication.",
    ),
    timeout: float = typer.Option(
        5.0,
        "--timeout",
        help="Bridge request timeout in seconds.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output ping and health result as JSON."),
) -> None:
    """Ping a live EasyEDA Pro desktop extension via the RPC bridge."""
    try:
        with LiveEdaClient(base_url=url, token=token, timeout=timeout) as client:
            health_status = client.health()
            ping_res = client.ping()
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc

    payload = {
        "ping": ping_res.model_dump(mode="json"),
        "health": health_status.model_dump(mode="json"),
    }
    if as_json:
        _emit_json(payload)
    else:
        console = _console()
        status = "[green]CONNECTED[/green]" if ping_res.ok else "[red]FAILED[/red]"
        console.print(
            f"Live EasyEDA Pro {status}: client={ping_res.client} "
            f"| has_eda={ping_res.has_eda} | canvas_connected={health_status.canvas_connected}"
        )
    if not ping_res.ok:
        raise typer.Exit(code=1)


@live_app.command("sync")
def cmd_live_sync(
    epro_path: Path = typer.Argument(..., help="Path to local .epro project archive."),
    url: str = typer.Option(
        "http://127.0.0.1:8765",
        "--url",
        help="Base URL of the EasyEDA Pro RPC bridge server.",
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        help="Optional Bearer token for bridge authentication.",
    ),
    timeout: float = typer.Option(
        30.0,
        "--timeout",
        help="Bridge command timeout in seconds.",
    ),
    mode: str = typer.Option(
        "replace",
        "--mode",
        "-m",
        help="Sync mode: 'replace' or 'upsert'.",
    ),
    schematic: bool = typer.Option(
        True,
        "--schematic/--no-schematic",
        help="Sync schematic pages.",
    ),
    pcb: bool = typer.Option(
        True,
        "--pcb/--no-pcb",
        help="Sync PCB boards.",
    ),
    create_missing: bool = typer.Option(
        False,
        "--create-missing",
        help="Create missing schematic/PCB documents in the live project.",
    ),
    save: bool = typer.Option(
        False,
        "--save",
        help="Save synced documents in the live EasyEDA Pro session.",
    ),
    resolve_library: bool = typer.Option(
        True,
        "--resolve-library/--no-resolve-library",
        help="Resolve components via live EasyEDA Pro library before fallback rendering.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output LiveSyncResult as JSON."),
) -> None:
    """Sync a local .epro project onto the currently open EasyEDA Pro desktop canvas."""
    clean_mode = mode.strip().lower()
    if clean_mode not in ("replace", "upsert"):
        _console(stderr=True).print(
            f"[red]Error: --mode must be 'replace' or 'upsert', got {mode!r}[/red]"
        )
        raise typer.Exit(code=1)

    try:
        with LiveEdaClient(base_url=url, token=token, timeout=timeout) as client:
            result = client.sync_project(
                epro_path,
                mode=clean_mode,  # type: ignore[arg-type]
                sync_schematic=schematic,
                sync_pcb=pcb,
                create_missing_documents=create_missing,
                save_after_sync=save,
                resolve_library=resolve_library,
            )
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        _emit_json(result.model_dump(mode="json"))
        return

    console = _console()
    console.print(
        f"[green]Synced project {result.project_name}[/green] (mode={result.mode}): "
        f"{result.schematic_pages_synced} schematic page(s), {result.boards_synced} board(s) "
        f"in {result.elapsed_ms:.1f} ms"
    )
    if result.fallback_components:
        console.print(f"  Fallback components: {', '.join(result.fallback_components)}")
    for warn in result.warnings:
        console.print(f"  [yellow]Warning:[/yellow] {warn}")


@live_app.command("drc")
def cmd_live_drc(
    domain: str = typer.Option(
        "pcb",
        "--domain",
        "-d",
        help="Rule check domain: 'pcb', 'sch', or 'all'.",
    ),
    url: str = typer.Option(
        "http://127.0.0.1:8765",
        "--url",
        help="Base URL of the EasyEDA Pro RPC bridge server.",
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        help="Optional Bearer token for bridge authentication.",
    ),
    timeout: float = typer.Option(
        30.0,
        "--timeout",
        help="Bridge command timeout in seconds.",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit non-zero if warnings are present in addition to errors.",
    ),
    show_ui: bool = typer.Option(
        False,
        "--show-ui",
        help="Display the DRC/ERC panel in the EasyEDA Pro UI.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output DRC/ERC report(s) as JSON."),
) -> None:
    """Run live ERC/DRC on the active EasyEDA Pro document(s)."""
    clean_domain = domain.strip().lower()
    if clean_domain not in ("pcb", "sch", "all"):
        _console(stderr=True).print(
            f"[red]Error: --domain must be 'pcb', 'sch', or 'all', got {domain!r}[/red]"
        )
        raise typer.Exit(code=1)

    reports: list[Any] = []
    try:
        with LiveEdaClient(base_url=url, token=token, timeout=timeout) as client:
            if clean_domain in ("sch", "all"):
                reports.append(client.sch.check_drc(strict=True, show_ui=show_ui))
            if clean_domain in ("pcb", "all"):
                reports.append(client.pcb.check_drc(strict=True, show_ui=show_ui))
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc

    all_ok = all(r.strict_passed if strict else r.passed for r in reports)
    if as_json:
        if len(reports) == 1:
            _emit_json(reports[0].model_dump(mode="json"))
        else:
            _emit_json({"passed": all_ok, "reports": [r.model_dump(mode="json") for r in reports]})
    else:
        console = _console()
        for rep in reports:
            ok = rep.strict_passed if strict else rep.passed
            status = "[green]PASSED[/green]" if ok else "[red]FAILED[/red]"
            console.print(
                f"Live {rep.domain.upper()} DRC {status}: "
                f"{rep.error_count} error(s), {rep.warning_count} warning(s)"
            )
            for v in rep.violations:
                console.print(f"  [{v.severity}] {v.rule}: {v.message}")

    if not all_ok:
        raise typer.Exit(code=1)


@live_app.command("export")
def cmd_live_export(
    kind: str = typer.Argument(
        ...,
        help=(
            "Artifact kind: gerber, bom, cpl, pdf, ipc, dxf, step, "
            "sch-bom, sch-netlist, sch-png, sch-svg, sch-pdf."
        ),
    ),
    out: Path = typer.Option(
        ...,
        "--out",
        "-o",
        help="Destination file path for the exported artifact.",
    ),
    url: str = typer.Option(
        "http://127.0.0.1:8765",
        "--url",
        help="Base URL of the EasyEDA Pro RPC bridge server.",
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        help="Optional Bearer token for bridge authentication.",
    ),
    timeout: float = typer.Option(
        60.0,
        "--timeout",
        help="Bridge export timeout in seconds.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output export metadata as JSON."),
) -> None:
    """Export fabrication, CAD, or documentation files from the live EasyEDA Pro canvas."""
    clean_kind = kind.strip().lower()
    try:
        with LiveEdaClient(base_url=url, token=token, timeout=timeout) as client:
            if clean_kind == "gerber":
                exported = client.pcb.export_gerber(out)
            elif clean_kind == "bom":
                exported = client.pcb.export_bom(out)
            elif clean_kind == "cpl":
                exported = client.pcb.export_pick_and_place(out)
            elif clean_kind == "pdf":
                exported = client.pcb.export_pdf(out)
            elif clean_kind == "ipc":
                exported = client.pcb.export_ipc_netlist(out)
            elif clean_kind == "dxf":
                exported = client.pcb.export_dxf(out)
            elif clean_kind == "step":
                exported = client.pcb.export_step(out)
            elif clean_kind == "sch-bom":
                exported = client.sch.export_bom(out)
            elif clean_kind == "sch-netlist":
                exported = client.sch.export_netlist(out)
            elif clean_kind == "sch-png":
                exported = client.sch.export_png(out)
            elif clean_kind == "sch-svg":
                exported = client.sch.export_svg(out)
            elif clean_kind == "sch-pdf":
                exported = client.sch.export_pdf(out)
            else:
                _console(stderr=True).print(
                    f"[red]Error: Unsupported export kind {kind!r}[/red]"
                )
                raise typer.Exit(code=1)
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        _emit_json(
            {
                "name": exported.name,
                "mime_type": exported.mime_type,
                "size": exported.size,
                "saved_path": exported.saved_path,
            }
        )
        return

    console = _console()
    console.print(
        f"[green]Exported {exported.name}[/green] ({exported.size} bytes, {exported.mime_type}) -> {exported.saved_path}"
    )


def run_serve_loop(
    server: Any,
    *,
    stop_event: threading.Event | None = None,
    poll_interval: float = 0.2,
) -> None:
    """Block until interrupted or `stop_event` is set, then stop `server` cleanly."""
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


@app.command("serve")
def cmd_serve(
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        "-H",
        help="Bind host address (loopback only unless --allow-remote is set).",
    ),
    port: int = typer.Option(
        8765,
        "--port",
        "-p",
        min=0,
        max=65535,
        help="TCP port to listen on (0..65535; 0 assigns an ephemeral port).",
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        "-t",
        envvar="JLCEDA_BRIDGE_TOKEN",
        help="Optional Bearer token for authenticating /rpc and /canvas/* requests.",
    ),
    allow_remote: bool = typer.Option(
        False,
        "--allow-remote",
        help="Allow binding to non-loopback host addresses.",
    ),
    workspace: Path | None = typer.Option(
        None,
        "--workspace",
        "-w",
        help="Optional workspace root directory for the dedicated EdaAPI session.",
    ),
    project: Path | None = typer.Option(
        None,
        "--project",
        "-P",
        help="Optional .epro project archive to preload on startup.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit newline-delimited JSON lifecycle events (listening / stopped).",
    ),
) -> None:
    """Start and host the local HTTP JSON-RPC 2.0 bridge server (`SYS_RpcServer`)."""
    effective_token: str | None = None
    if token is not None:
        stripped = token.strip()
        if not stripped:
            _console(stderr=True).print(
                "[red]Error: --token must not be empty or whitespace-only.[/red]"
            )
            raise typer.Exit(code=1)
        effective_token = stripped

    server: SYS_RpcServer | None = None
    try:
        api = EdaAPI(workspace_root=workspace)
        if project is not None:
            api.load_project(project)
        server = SYS_RpcServer(
            api.sys_Bridge,
            host=host,
            port=port,
            token=effective_token,
            allow_remote=allow_remote,
        )
        server.start()
        bound_port = server.port
        bound_url = server.url
        methods = api.sys_Bridge.list_methods()
    except JlcEdaError as exc:
        if server is not None:
            server.stop()
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except OSError as exc:
        if server is not None:
            server.stop()
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    _configure_utf8_streams()
    try:
        if as_json:
            print(
                json.dumps(
                    {
                        "event": "listening",
                        "url": bound_url,
                        "host": host,
                        "port": bound_port,
                        "auth_enabled": effective_token is not None,
                        "methods": methods,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
        else:
            auth_label = "enabled (Bearer)" if effective_token is not None else "disabled"
            console = _console()
            console.print(f"[green]jlceda RPC bridge listening[/green] at {bound_url}")
            console.print(f"  Health:  {bound_url}/health")
            console.print(f"  RPC:     {bound_url}/rpc")
            console.print(f"  Auth:    {auth_label}")
            console.print(f"  Methods: {len(methods)}")
            if project is not None:
                console.print(f"  Project: {project}")
            console.print("Press Ctrl+C to stop.")
            sys.stdout.flush()

        run_serve_loop(server)
    except BaseException:
        server.stop()
        raise

    if as_json:
        print(
            json.dumps(
                {
                    "event": "stopped",
                    "url": bound_url,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    else:
        _console().print(f"jlceda RPC bridge stopped ({bound_url}).")
        sys.stdout.flush()


def _parse_csv_env_list(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    items = [part.strip() for part in raw.split(",") if part.strip()]
    return items or None


@app.command("mcp")
def cmd_mcp(
    bridge_url: str = typer.Option(
        "http://127.0.0.1:8765",
        "--bridge-url",
        help="Default local EasyEDA Pro RPC bridge URL for jlceda_live_desktop.",
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        "-t",
        envvar="JLCEDA_BRIDGE_TOKEN",
        help="Optional Bearer token for the desktop RPC bridge.",
    ),
    http: bool = typer.Option(
        False,
        "--http",
        help="Launch Streamable HTTP MCP server instead of stdio.",
    ),
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        "-H",
        help="Bind host address for --http mode (loopback only unless --allow-remote is set).",
    ),
    port: int = typer.Option(
        8766,
        "--port",
        "-p",
        min=0,
        max=65535,
        help="TCP port for --http mode (0..65535; 0 assigns an ephemeral port).",
    ),
    path: str = typer.Option(
        "/mcp",
        "--path",
        help="HTTP endpoint path for --http mode.",
    ),
    auth_token: str | None = typer.Option(
        None,
        "--auth-token",
        envvar="JLCEDA_MCP_TOKEN",
        help="Bearer token for --http mode (auto-generated if omitted unless --no-auth or --auth-config).",
    ),
    auth_config: Path | None = typer.Option(
        None,
        "--auth-config",
        envvar="JLCEDA_MCP_USERS_FILE",
        help="Path to multi-user hashed API key JSON config for --http mode (RBAC + workspace sandboxing).",
    ),
    init_users: Path | None = typer.Option(
        None,
        "--init-users",
        help="Generate a bootstrap multi-user hashed API key JSON file (prints initial admin token once) and exit.",
    ),
    no_auth: bool = typer.Option(
        False,
        "--no-auth",
        help="Disable Bearer authentication on loopback --http (rejected with --allow-remote or --auth-config).",
    ),
    allow_remote: bool = typer.Option(
        False,
        "--allow-remote",
        help="Allow binding --http to non-loopback host addresses (requires authentication).",
    ),
    allowed_origin: list[str] | None = typer.Option(
        None,
        "--allowed-origin",
        help="Repeatable allowed HTTP(S) Origin for CORS/CSRF protection in --http mode (or JLCEDA_MCP_ALLOWED_ORIGINS CSV).",
    ),
    allowed_host: list[str] | None = typer.Option(
        None,
        "--allowed-host",
        help="Repeatable allowed HTTP Host header pattern for DNS-rebinding defense (or JLCEDA_MCP_ALLOWED_HOSTS CSV).",
    ),
    rate_limit_rpm: int | None = typer.Option(
        None,
        "--rate-limit-rpm",
        envvar="JLCEDA_MCP_RATE_LIMIT_RPM",
        min=1,
        help="Optional per-user (or per-IP) sliding-window request limit per minute for --http mode.",
    ),
    audit_log: Path | None = typer.Option(
        None,
        "--audit-log",
        envvar="JLCEDA_MCP_AUDIT_LOG",
        help="Optional JSONL audit log path for --http mode (never logs raw tokens or tool arguments).",
    ),
    tls_cert: Path | None = typer.Option(
        None,
        "--tls-cert",
        envvar="JLCEDA_MCP_TLS_CERT",
        help="Optional TLS certificate PEM file for native HTTPS in --http mode (requires --tls-key).",
    ),
    tls_key: Path | None = typer.Option(
        None,
        "--tls-key",
        envvar="JLCEDA_MCP_TLS_KEY",
        help="Optional TLS private key PEM file for native HTTPS in --http mode (requires --tls-cert).",
    ),
    trust_proxy_headers: bool = typer.Option(
        False,
        "--trust-proxy-headers",
        help="Trust first valid IP in X-Forwarded-For for audit/rate-limit behind a reverse proxy.",
    ),
    custom_parts_file: Path | None = typer.Option(
        None,
        "--custom-parts-file",
        envvar="JLCEDA_CUSTOM_PARTS_PATH",
        help="Optional JSON file path to persist custom parts defined via jlceda_define_part.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit newline-delimited JSON lifecycle events on --http startup and shutdown.",
    ),
    print_config: bool = typer.Option(
        False, "--print-config", help="Print mcpServers JSON for this interpreter and exit."
    ),
    list_tools: bool = typer.Option(
        False,
        "--list-tools",
        help="Print available MCP tool schemas as JSON and exit without starting the server.",
    ),
) -> None:
    """Start the pure-Python standard MCP JSON-RPC 2.0 server over stdio or Streamable HTTP."""
    from jlceda.mcp_auth import ApiKeyStore, init_users_config_file
    from jlceda.mcp_server import JlcEdaMcpServer

    if init_users is not None:
        try:
            dest_path, key_id, raw_admin_token = init_users_config_file(init_users)
        except JlcEdaError as exc:
            _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
            raise typer.Exit(code=1) from exc
        if as_json:
            _emit_json(
                {
                    "event": "users_initialized",
                    "path": str(dest_path.resolve()),
                    "user_id": "admin",
                    "key_id": key_id,
                    "generated_admin_token": raw_admin_token,
                }
            )
        else:
            _console().print(f"[green]Initialized auth config[/green] -> {dest_path.resolve()}")
            print(f"  User / Key ID: admin ({key_id})", flush=True)
            print(
                f"  Admin Token:   {raw_admin_token} "
                "(shown once; only SHA-256 hash is stored in the config file)",
                flush=True,
            )
        return

    if list_tools and print_config:
        raise typer.BadParameter("Choose either --list-tools or --print-config.")
    if no_auth and allow_remote:
        raise typer.BadParameter("Cannot combine --no-auth with --allow-remote.")
    if no_auth and auth_config is not None:
        raise typer.BadParameter("Cannot combine --no-auth with --auth-config.")

    try:
        server = JlcEdaMcpServer(
            bridge_url=bridge_url,
            token=token,
            custom_parts_path=custom_parts_file,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except JlcEdaError as exc:
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc

    if list_tools:
        _emit_json(server.list_tools())
        return

    if not http:
        if print_config:
            _emit_json(server.client_config())
            return
        server.run_stdio()
        return

    effective_auth_token: str | None = None
    if not no_auth and auth_token is not None:
        stripped_auth = auth_token.strip()
        if not stripped_auth:
            _console(stderr=True).print(
                "[red]Error: --auth-token must not be empty or whitespace-only.[/red]"
            )
            raise typer.Exit(code=1)
        effective_auth_token = stripped_auth

    if auth_config is not None and effective_auth_token is not None:
        raise typer.BadParameter(
            "Cannot combine --auth-config with --auth-token / JLCEDA_MCP_TOKEN."
        )

    effective_origins = (
        allowed_origin
        if allowed_origin is not None
        else _parse_csv_env_list(os.environ.get("JLCEDA_MCP_ALLOWED_ORIGINS"))
    )
    effective_hosts = (
        allowed_host
        if allowed_host is not None
        else _parse_csv_env_list(os.environ.get("JLCEDA_MCP_ALLOWED_HOSTS"))
    )

    from jlceda.mcp_http import JlcEdaHttpMcpServer

    http_server: JlcEdaHttpMcpServer | None = None
    auth_store: ApiKeyStore | None = None
    try:
        if auth_config is not None:
            auth_store = ApiKeyStore.from_json_file(auth_config)
        http_server = JlcEdaHttpMcpServer(
            server,
            host=host,
            port=port,
            path=path,
            auth_token=effective_auth_token,
            auth_store=auth_store,
            require_auth=not no_auth,
            allow_remote=allow_remote,
            allowed_origins=effective_origins,
            allowed_hosts=effective_hosts,
            rate_limit_rpm=rate_limit_rpm,
            audit_log_path=audit_log,
            tls_certfile=tls_cert,
            tls_keyfile=tls_key,
            trust_proxy_headers=trust_proxy_headers,
        )
        if print_config:
            _emit_json(
                server.http_client_config(
                    url=http_server.mcp_url,
                    require_auth=not no_auth,
                )
            )
            return
        bound_url = http_server.start()
        bound_port = http_server.port
        mcp_url = http_server.mcp_url
    except JlcEdaError as exc:
        if http_server is not None:
            http_server.stop()
        _console(stderr=True).print(f"[red]Error [{exc.code}]: {exc.message}[/red]")
        raise typer.Exit(code=1) from exc
    except ValueError as exc:
        if http_server is not None:
            http_server.stop()
        raise typer.BadParameter(str(exc)) from exc
    except OSError as exc:
        if http_server is not None:
            http_server.stop()
        _console(stderr=True).print(f"[red]I/O error: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    auto_generated = (
        http_server.auth_mode == "single_token" and effective_auth_token is None
    )
    _configure_utf8_streams()
    try:
        if as_json:
            payload: dict[str, Any] = {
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
                payload["users_count"] = len(auth_store.list_users())
            if rate_limit_rpm is not None:
                payload["rate_limit_rpm"] = rate_limit_rpm
            if auto_generated and http_server.auth_token:
                payload["generated_auth_token"] = http_server.auth_token
            print(json.dumps(payload, ensure_ascii=False), flush=True)
        else:
            if http_server.auth_mode == "multi_user" and auth_store is not None:
                auth_label = f"multi-user ({len(auth_store.list_users())} keys)"
            elif http_server.require_auth:
                auth_label = "enabled (Bearer)"
            else:
                auth_label = "disabled (--no-auth)"
            console = _console()
            console.print(f"[green]jlceda Streamable HTTP MCP listening[/green] at {bound_url}")
            print(f"  MCP Endpoint: {mcp_url}", flush=True)
            print(f"  Health:       {bound_url}/health", flush=True)
            print(f"  Auth:         {auth_label}", flush=True)
            print(f"  TLS:          {'enabled' if http_server.tls_enabled else 'disabled'}", flush=True)
            if rate_limit_rpm is not None:
                print(f"  Rate Limit:   {rate_limit_rpm} req/min", flush=True)
            if audit_log is not None:
                print(f"  Audit Log:    {audit_log}", flush=True)
            if auto_generated and http_server.auth_token:
                print(
                    f"  Bearer Token: {http_server.auth_token} "
                    "(one-time generated token; pass via Authorization: Bearer <token>)",
                    flush=True,
                )
            if custom_parts_file is not None:
                print(f"  Custom Parts: {custom_parts_file}", flush=True)
            print("Press Ctrl+C to stop.", flush=True)

        run_serve_loop(http_server)
    except BaseException:
        http_server.stop()
        raise

    if as_json:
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


if __name__ == "__main__":
    app()
