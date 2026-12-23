"""Project loading and summaries shared by the CLI and the MCP tools."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

from jlceda.core.errors import NotFoundError, ValidationError
from jlceda.dmt.models import DMT_Board, DMT_ProjectInfo
from jlceda.dmt.native import ArchiveFormat
from jlceda.dmt.project import DMT_Project
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.sch.document import SCH_Document
from jlceda.sch.manufacture import SCH_ManufactureData


def load_project_bundle(
    project_path: Path,
) -> tuple[DMT_Project, DMT_ProjectInfo, LIB_LibrariesList, list[SCH_Document], list[PCB_Document]]:
    project = DMT_Project()
    try:
        info = project.open_project(project_path)
        lib_reg = LIB_LibrariesList(include_standard_parts=True)
        if info.libraries:
            lib_reg.import_library(info.libraries, overwrite=True)

        sch_docs: list[SCH_Document] = []
        for sch in info.schematics:
            for page in sch.pages:
                if page.document_data:
                    doc = SCH_Document.from_dict(page.document_data)
                else:
                    doc = SCH_Document(
                        doc_uuid=page.uuid,
                        name=page.name,
                        sheet_number=page.sheet_number,
                    )
                sch_docs.append(doc)

        pcb_docs: list[PCB_Document] = []
        for board_entry in info.boards:
            if board_entry.document_data:
                board = PCB_Document.from_dict(board_entry.document_data)
            else:
                board = PCB_Document(doc_uuid=board_entry.uuid, name=board_entry.name)
            pcb_docs.append(board)
        return project, info, lib_reg, sch_docs, pcb_docs
    except Exception:
        if project.is_open():
            project.close_project()
        raise


def select_board(
    info: DMT_ProjectInfo,
    pcb_docs: list[PCB_Document],
    board_selector: str | None,
) -> tuple[DMT_Board, PCB_Document]:
    if not info.boards:
        raise ValidationError("Project contains no PCB boards.")
    if board_selector is None:
        if len(info.boards) == 1:
            return info.boards[0], pcb_docs[0]
        names = [b.name for b in info.boards]
        raise ValidationError(
            f"Project contains {len(info.boards)} boards ({', '.join(names)}); specify 'board'.",
            details={"boards": names},
        )
    for key in ("uuid", "name"):
        for entry, doc in zip(info.boards, pcb_docs, strict=True):
            if getattr(entry, key) == board_selector:
                return entry, doc
    raise NotFoundError(
        f"Board not found: {board_selector!r}",
        details={"board": board_selector},
    )


def extract_project_bom_rows(
    sch_docs: list[SCH_Document],
    pcb_docs: list[PCB_Document],
    lib_registry: LIB_LibrariesList,
) -> list[dict[str, Any]]:
    if sch_docs:
        sch_rows = SCH_ManufactureData().extract_bom(sch_docs, lib_registry=lib_registry)
        if sch_rows:
            return sch_rows

    if pcb_docs:
        pcb_rows: list[dict[str, Any]] = []
        mfg = PCB_ManufactureData()
        for pcb_doc in pcb_docs:
            csv_text = mfg.export_bom_csv(pcb_doc)
            reader = csv.DictReader(io.StringIO(csv_text))
            for row in reader:
                pcb_rows.append(dict(row))
        return pcb_rows

    return []


def project_summary(
    detected_format: ArchiveFormat,
    project_info: DMT_ProjectInfo,
    lib_registry: LIB_LibrariesList,
    sch_docs: list[SCH_Document],
    pcb_docs: list[PCB_Document],
) -> dict[str, Any]:
    raw_warnings = project_info.native_metadata.get("warnings")
    native_warnings_count = len(raw_warnings) if isinstance(raw_warnings, list) else 0

    return {
        "uuid": project_info.uuid,
        "name": project_info.name,
        "description": project_info.description,
        "unit": project_info.unit.value,
        "version": project_info.version,
        "format": detected_format.value,
        "native_warnings_count": native_warnings_count,
        "folders": [{"uuid": f.uuid, "name": f.name} for f in project_info.folders],
        "schematics": [
            {
                "uuid": sch.uuid,
                "name": sch.name,
                "pages": [
                    {
                        "uuid": page.uuid,
                        "name": page.name,
                        "sheet_number": page.sheet_number,
                    }
                    for page in sch.pages
                ],
            }
            for sch in project_info.schematics
        ],
        "boards": [
            {
                "uuid": brd.uuid,
                "name": brd.name,
                "schematic_uuid": brd.schematic_uuid,
                "copper_layers": pcb_docs[idx].copper_layers,
                "primitives": len(pcb_docs[idx].list_primitives()),
                "nets": len(pcb_docs[idx].list_nets()),
            }
            for idx, brd in enumerate(project_info.boards)
        ],
        "schematic_page_count": len(sch_docs),
        "board_count": len(pcb_docs),
        "library_devices": len(lib_registry.search(limit=10000)),
    }
