"""Project lifecycle and .epro archive management."""

from __future__ import annotations

import copy
import json
import os
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import ValidationError as PydanticValidationError

from jlceda.core.errors import (
    ConflictError,
    ExportError,
    NotFoundError,
    SecurityError,
    StateError,
    ValidationError,
)
from jlceda.core.units import Unit
from jlceda.core.validation import require_non_empty_str, require_uuid, resolve_safe_path
from jlceda.dmt.models import (
    DMT_Board,
    DMT_Folder,
    DMT_ProjectInfo,
    DMT_Schematic,
    DMT_SchematicPage,
)
from jlceda.dmt.native.archive import read_native_project, write_native_project
from jlceda.dmt.native.jsonl import detect_archive_format
from jlceda.dmt.native.models import ArchiveFormat
from jlceda.sys.events import SYS_MessageBus
from jlceda.sys.file_manager import SYS_FileManager
from jlceda.sys.storage import _replace_with_retry


def _reject_json_constant(constant: str) -> Any:
    raise ValidationError(f"Non-finite JSON constant in project archive: {constant}")


def _validate_zip_entry(info: zipfile.ZipInfo) -> None:
    for name in (info.filename, getattr(info, "orig_filename", info.filename)):
        if "\x00" in name:
            raise SecurityError(f"Null byte in ZIP entry: {name!r}")
        if name.startswith("/") or "\\" in name or ":" in name:
            raise SecurityError(f"Unsafe path in ZIP entry: {name!r}")
        parts = PurePosixPath(name).parts
        if ".." in parts:
            raise SecurityError(f"Path traversal in ZIP entry: {name!r}")
    mode = (info.external_attr >> 16) & 0o170000
    if mode == stat.S_IFLNK:
        raise SecurityError(
            f"Symlink entry prohibited in .epro archive: {info.filename!r}"
        )


def _read_zip_json(archive: zipfile.ZipFile, entry_name: str) -> dict[str, Any]:
    try:
        raw_bytes = archive.read(entry_name)
    except KeyError as exc:
        raise ValidationError(
            f"Missing required entry in .epro archive: {entry_name}"
        ) from exc
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            f"Entry {entry_name} is not valid UTF-8: {exc}"
        ) from exc
    try:
        parsed = json.loads(raw_text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise ValidationError(
            f"Malformed JSON in {entry_name}: {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise ValidationError(
            f"Entry {entry_name} must contain a JSON object, got {type(parsed).__name__}"
        )
    return parsed


def _dump_json_bytes(payload: Any, label: str) -> bytes:
    try:
        text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Cannot serialize {label} to JSON: {exc}") from exc
    return text.encode("utf-8")


def write_jlceda_archive(
    project: DMT_ProjectInfo,
    target: Path,
    *,
    overwrite: bool = True,
) -> list[str]:
    """Atomically write a DMT_ProjectInfo in jlceda custom .epro ZIP format."""
    if target.exists() and not overwrite:
        raise ConflictError(
            f"Project archive already exists and overwrite=False: {target}",
            details={"path": str(target)},
        )

    project_meta: dict[str, Any] = {
        "uuid": project.uuid,
        "name": project.name,
        "description": project.description,
        "unit": project.unit.value,
        "version": project.version,
        "folders": [folder.model_dump(mode="json") for folder in project.folders],
        "schematics": [
            {
                "uuid": sch.uuid,
                "name": sch.name,
                "folder_uuid": sch.folder_uuid,
                "pages": [
                    {
                        "uuid": page.uuid,
                        "name": page.name,
                        "sheet_number": page.sheet_number,
                    }
                    for page in sch.pages
                ],
            }
            for sch in project.schematics
        ],
        "boards": [
            {
                "uuid": brd.uuid,
                "name": brd.name,
                "schematic_uuid": brd.schematic_uuid,
                "folder_uuid": brd.folder_uuid,
            }
            for brd in project.boards
        ],
    }
    if project.native_metadata:
        project_meta["native_metadata"] = project.native_metadata

    entries: list[tuple[str, bytes]] = [
        ("project.json", _dump_json_bytes(project_meta, "project.json")),
        (
            "libraries/library.json",
            _dump_json_bytes(project.libraries, "libraries/library.json"),
        ),
    ]
    for sch in project.schematics:
        for page in sch.pages:
            entry_path = f"schematics/{page.uuid}.json"
            entries.append(
                (entry_path, _dump_json_bytes(page.document_data, entry_path))
            )
    for brd in project.boards:
        entry_path = f"boards/{brd.uuid}.json"
        entries.append(
            (entry_path, _dump_json_bytes(brd.document_data, entry_path))
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            delete=False,
            suffix=".tmp",
        ) as tmp_file:
            tmp_name = tmp_file.name
        with zipfile.ZipFile(tmp_name, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for entry_name, payload in entries:
                zf.writestr(entry_name, payload)
        _replace_with_retry(tmp_name, target)
        tmp_name = None
    finally:
        if tmp_name is not None and os.path.exists(tmp_name):
            os.unlink(tmp_name)

    return [entry_name for entry_name, _ in entries]


class DMT_Project:
    """Manages EasyEDA Pro projects, hierarchy documents, and .epro ZIP roundtrips."""

    def __init__(
        self,
        file_manager: SYS_FileManager | None = None,
        bus: SYS_MessageBus | None = None,
    ) -> None:
        self._file_manager = file_manager
        self._bus = bus
        self._project: DMT_ProjectInfo | None = None
        self._project_path: Path | None = None

    def _emit(self, topic: str, payload: dict[str, Any]) -> None:
        if self._bus is not None:
            self._bus.publish(topic, payload, source="dmt")

    def _require_open(self) -> DMT_ProjectInfo:
        if self._project is None:
            raise StateError("No project is currently open")
        return self._project

    def _resolve_epro_path(self, epro_path: str | Path) -> Path:
        if not isinstance(epro_path, (str, Path)):
            raise ValidationError(
                f"epro_path must be str or Path, got {type(epro_path).__name__}"
            )
        raw = str(epro_path)
        if not raw.strip():
            raise ValidationError("epro_path must not be empty")
        if "\x00" in raw:
            raise SecurityError("Null byte is not permitted in epro_path")
        path_obj = Path(epro_path)
        if not path_obj.is_absolute() and self._file_manager is not None:
            root = self._file_manager._env.get_workspace_root()
            return resolve_safe_path(root, path_obj)
        return path_obj.resolve()

    def create_project(
        self,
        name: str,
        description: str = "",
        unit: Unit = Unit.MM,
    ) -> DMT_ProjectInfo:
        """Create and activate a new in-memory EasyEDA Pro project."""
        require_non_empty_str(name, "name")
        try:
            project = DMT_ProjectInfo(
                uuid=require_uuid(),
                name=name,
                description=description,
                unit=unit,
            )
        except PydanticValidationError as exc:
            raise ValidationError(f"Invalid project parameters: {exc}") from exc
        self._project = project
        self._project_path = None
        self._emit(
            "dmt.project.created",
            {"project_uuid": project.uuid, "name": project.name},
        )
        return project

    def open_project(self, epro_path: str | Path) -> DMT_ProjectInfo:
        """Open and validate a jlceda .epro or native EasyEDA Pro (.epro/.epro2/.eprj2/.eprj3) project."""
        resolved = self._resolve_epro_path(epro_path)
        if not resolved.exists():
            raise NotFoundError(
                f"Project archive not found: {epro_path}",
                details={"path": str(resolved)},
            )

        archive_format = detect_archive_format(resolved)
        if archive_format != ArchiveFormat.JLCEDA_EPRO:
            project, _report = read_native_project(resolved)
            self._project = project
            self._project_path = resolved
            self._emit(
                "dmt.project.opened",
                {
                    "project_uuid": project.uuid,
                    "path": str(resolved),
                    "format": archive_format.value,
                },
            )
            return project

        try:
            with zipfile.ZipFile(resolved, "r") as archive:
                for info in archive.infolist():
                    _validate_zip_entry(info)

                project_meta = _read_zip_json(archive, "project.json")
                libraries_data = _read_zip_json(archive, "libraries/library.json")

                raw_schematics = project_meta.get("schematics", [])
                raw_boards = project_meta.get("boards", [])
                if not isinstance(raw_schematics, list) or not isinstance(raw_boards, list):
                    raise ValidationError(
                        "project.json 'schematics' and 'boards' must be arrays"
                    )

                hydrated_schematics: list[dict[str, Any]] = []
                for sch_item in raw_schematics:
                    if not isinstance(sch_item, dict):
                        raise ValidationError("Schematic entry in project.json must be an object")
                    raw_pages = sch_item.get("pages", [])
                    if not isinstance(raw_pages, list):
                        raise ValidationError("Schematic 'pages' must be an array")
                    hydrated_pages: list[dict[str, Any]] = []
                    for pg_item in raw_pages:
                        if not isinstance(pg_item, dict):
                            raise ValidationError("Page entry in project.json must be an object")
                        pg_uuid = require_uuid(pg_item.get("uuid"))
                        page_data = _read_zip_json(archive, f"schematics/{pg_uuid}.json")
                        hydrated_pages.append({**pg_item, "document_data": page_data})
                    hydrated_schematics.append({**sch_item, "pages": hydrated_pages})

                hydrated_boards: list[dict[str, Any]] = []
                for brd_item in raw_boards:
                    if not isinstance(brd_item, dict):
                        raise ValidationError("Board entry in project.json must be an object")
                    brd_uuid = require_uuid(brd_item.get("uuid"))
                    board_data = _read_zip_json(archive, f"boards/{brd_uuid}.json")
                    hydrated_boards.append({**brd_item, "document_data": board_data})

                assembled = {
                    **project_meta,
                    "schematics": hydrated_schematics,
                    "boards": hydrated_boards,
                    "libraries": libraries_data,
                }
                project = DMT_ProjectInfo.model_validate(assembled)
        except zipfile.BadZipFile as exc:
            raise ValidationError(f"Invalid .epro ZIP archive: {exc}") from exc
        except PydanticValidationError as exc:
            raise ValidationError(f"Invalid .epro project schema: {exc}") from exc

        self._project = project
        self._project_path = resolved
        self._emit(
            "dmt.project.opened",
            {
                "project_uuid": project.uuid,
                "path": str(resolved),
                "format": archive_format.value,
            },
        )
        return project

    def save_project(
        self,
        epro_path: str | Path | None = None,
        overwrite: bool = True,
    ) -> Path:
        """Persist the open project atomically to a jlceda .epro or native V3 .epro2 archive."""
        project = self._require_open()
        if epro_path is not None:
            target = self._resolve_epro_path(epro_path)
        elif self._project_path is not None:
            target = self._project_path
        else:
            raise ValidationError("No output path provided for save_project")

        if target.suffix.lower() == ".eprj2":
            raise ExportError(
                "Direct SQLite .eprj2 export is prohibited by official EasyEDA Pro format "
                "specifications; save to .epro or .epro2 instead.",
                code="UNSUPPORTED_EXPORT_FORMAT",
                details={"path": str(target)},
            )
        if target.exists() and target.is_dir():
            raise ExportError(
                f"Cannot save archive over directory {target}; specify a .epro or .epro2 file path.",
                code="UNSUPPORTED_EXPORT_FORMAT",
                details={"path": str(target)},
            )

        if target.exists() and not overwrite:
            raise ConflictError(
                f"Project archive already exists and overwrite=False: {target}",
                details={"path": str(target)},
            )

        if target.suffix.lower() == ".epro2":
            write_native_project(
                project,
                target,
                target_format=ArchiveFormat.NATIVE_EPRO2,
                overwrite=overwrite,
            )
            saved_format = ArchiveFormat.NATIVE_EPRO2.value
        else:
            write_jlceda_archive(project, target, overwrite=overwrite)
            saved_format = ArchiveFormat.JLCEDA_EPRO.value

        self._project_path = target
        self._emit(
            "dmt.project.saved",
            {"project_uuid": project.uuid, "path": str(target), "format": saved_format},
        )
        return target

    def close_project(self) -> None:
        """Close the currently active project."""
        project = self._project
        self._project = None
        self._project_path = None
        if project is not None:
            self._emit("dmt.project.closed", {"project_uuid": project.uuid})

    def is_open(self) -> bool:
        """Return True if a project is currently open."""
        return self._project is not None

    def get_project_info(self) -> DMT_ProjectInfo:
        """Return active DMT_ProjectInfo or raise StateError if closed."""
        return self._require_open()

    def create_folder(self, name: str, parent_uuid: str | None = None) -> DMT_Folder:
        """Create a folder under optional parent_uuid."""
        project = self._require_open()
        require_non_empty_str(name, "name")
        if parent_uuid is not None:
            if not any(f.uuid == parent_uuid for f in project.folders):
                raise NotFoundError(f"Parent folder not found: {parent_uuid}")
        if any(
            f.name == name and f.parent_uuid == parent_uuid for f in project.folders
        ):
            raise ConflictError(
                f"Folder {name!r} already exists under parent {parent_uuid!r}"
            )
        folder = DMT_Folder(uuid=require_uuid(), name=name, parent_uuid=parent_uuid)
        project.folders.append(folder)
        self._emit(
            "dmt.folder.created",
            {"folder_uuid": folder.uuid, "name": folder.name},
        )
        return folder

    def create_schematic(
        self,
        name: str,
        folder_uuid: str | None = None,
    ) -> DMT_Schematic:
        """Create a schematic with an initial Page1 sheet."""
        project = self._require_open()
        require_non_empty_str(name, "name")
        if folder_uuid is not None:
            if not any(f.uuid == folder_uuid for f in project.folders):
                raise NotFoundError(f"Folder not found: {folder_uuid}")
        if any(s.name == name for s in project.schematics):
            raise ConflictError(f"Schematic {name!r} already exists")
        page1 = DMT_SchematicPage(
            uuid=require_uuid(),
            name="Page1",
            sheet_number=1,
            document_data={},
        )
        schematic = DMT_Schematic(
            uuid=require_uuid(),
            name=name,
            folder_uuid=folder_uuid,
            pages=[page1],
        )
        project.schematics.append(schematic)
        self._emit(
            "dmt.schematic.created",
            {"schematic_uuid": schematic.uuid, "name": schematic.name},
        )
        return schematic

    def create_schematic_page(
        self,
        schematic_uuid: str,
        page_name: str,
    ) -> DMT_SchematicPage:
        """Append a new numbered sheet page to an existing schematic."""
        project = self._require_open()
        require_non_empty_str(schematic_uuid, "schematic_uuid")
        require_non_empty_str(page_name, "page_name")
        schematic = next(
            (s for s in project.schematics if s.uuid == schematic_uuid), None
        )
        if schematic is None:
            raise NotFoundError(f"Schematic not found: {schematic_uuid}")
        if any(p.name == page_name for p in schematic.pages):
            raise ConflictError(
                f"Page {page_name!r} already exists in schematic {schematic.name!r}"
            )
        next_sheet = max((p.sheet_number for p in schematic.pages), default=0) + 1
        page = DMT_SchematicPage(
            uuid=require_uuid(),
            name=page_name,
            sheet_number=next_sheet,
            document_data={},
        )
        schematic.pages.append(page)
        self._emit(
            "dmt.schematic_page.created",
            {
                "schematic_uuid": schematic.uuid,
                "page_uuid": page.uuid,
                "name": page.name,
            },
        )
        return page

    def create_board(
        self,
        name: str,
        schematic_uuid: str | None = None,
        folder_uuid: str | None = None,
    ) -> DMT_Board:
        """Create a PCB board document optionally linked to a schematic and folder."""
        project = self._require_open()
        require_non_empty_str(name, "name")
        if schematic_uuid is not None:
            if not any(s.uuid == schematic_uuid for s in project.schematics):
                raise NotFoundError(f"Schematic not found: {schematic_uuid}")
        if folder_uuid is not None:
            if not any(f.uuid == folder_uuid for f in project.folders):
                raise NotFoundError(f"Folder not found: {folder_uuid}")
        if any(b.name == name for b in project.boards):
            raise ConflictError(f"Board {name!r} already exists")
        board = DMT_Board(
            uuid=require_uuid(),
            name=name,
            schematic_uuid=schematic_uuid,
            folder_uuid=folder_uuid,
            document_data={},
        )
        project.boards.append(board)
        self._emit("dmt.board.created", {"board_uuid": board.uuid, "name": board.name})
        return board

    def get_schematic(self, uuid_or_name: str) -> DMT_Schematic:
        """Look up a schematic by UUID or name."""
        project = self._require_open()
        require_non_empty_str(uuid_or_name, "uuid_or_name")
        for sch in project.schematics:
            if sch.uuid == uuid_or_name:
                return sch
        for sch in project.schematics:
            if sch.name == uuid_or_name:
                return sch
        raise NotFoundError(f"Schematic not found: {uuid_or_name}")

    def get_board(self, uuid_or_name: str) -> DMT_Board:
        """Look up a board by UUID or name."""
        project = self._require_open()
        require_non_empty_str(uuid_or_name, "uuid_or_name")
        for brd in project.boards:
            if brd.uuid == uuid_or_name:
                return brd
        for brd in project.boards:
            if brd.name == uuid_or_name:
                return brd
        raise NotFoundError(f"Board not found: {uuid_or_name}")

    def get_schematic_page(self, page_uuid: str) -> DMT_SchematicPage:
        """Look up a schematic page by its UUID."""
        project = self._require_open()
        require_non_empty_str(page_uuid, "page_uuid")
        for sch in project.schematics:
            for page in sch.pages:
                if page.uuid == page_uuid:
                    return page
        raise NotFoundError(f"Schematic page not found: {page_uuid}")

    def update_page_data(self, page_uuid: str, document_data: dict[str, Any]) -> None:
        """Replace serialized document_data on a schematic page."""
        if not isinstance(document_data, dict):
            raise ValidationError("document_data must be a dict")
        page = self.get_schematic_page(page_uuid)
        page.document_data = copy.deepcopy(document_data)
        self._emit("dmt.schematic_page.updated", {"page_uuid": page.uuid})

    def update_board_data(self, board_uuid: str, document_data: dict[str, Any]) -> None:
        """Replace serialized document_data on a board."""
        project = self._require_open()
        require_non_empty_str(board_uuid, "board_uuid")
        if not isinstance(document_data, dict):
            raise ValidationError("document_data must be a dict")
        board = next((b for b in project.boards if b.uuid == board_uuid), None)
        if board is None:
            raise NotFoundError(f"Board not found: {board_uuid}")
        board.document_data = copy.deepcopy(document_data)
        self._emit("dmt.board.updated", {"board_uuid": board.uuid})

    def delete_document(self, doc_uuid: str) -> bool:
        """Delete a schematic (and child pages), schematic page, board, or folder by UUID."""
        project = self._require_open()
        require_non_empty_str(doc_uuid, "doc_uuid")

        for idx, sch in enumerate(project.schematics):
            if sch.uuid == doc_uuid:
                project.schematics.pop(idx)
                for brd in project.boards:
                    if brd.schematic_uuid == doc_uuid:
                        brd.schematic_uuid = None
                self._emit("dmt.document.deleted", {"doc_uuid": doc_uuid, "type": "schematic"})
                return True
            for pidx, page in enumerate(sch.pages):
                if page.uuid == doc_uuid:
                    sch.pages.pop(pidx)
                    self._emit(
                        "dmt.document.deleted",
                        {"doc_uuid": doc_uuid, "type": "schematic_page"},
                    )
                    return True

        for idx, brd in enumerate(project.boards):
            if brd.uuid == doc_uuid:
                project.boards.pop(idx)
                self._emit("dmt.document.deleted", {"doc_uuid": doc_uuid, "type": "board"})
                return True

        for idx, folder in enumerate(project.folders):
            if folder.uuid == doc_uuid:
                project.folders.pop(idx)
                for child_folder in project.folders:
                    if child_folder.parent_uuid == doc_uuid:
                        child_folder.parent_uuid = None
                for sch in project.schematics:
                    if sch.folder_uuid == doc_uuid:
                        sch.folder_uuid = None
                for brd in project.boards:
                    if brd.folder_uuid == doc_uuid:
                        brd.folder_uuid = None
                self._emit("dmt.document.deleted", {"doc_uuid": doc_uuid, "type": "folder"})
                return True

        return False

    def list_documents(self) -> list[dict[str, Any]]:
        """List all folders, schematics, schematic pages, and boards in the project."""
        project = self._require_open()
        items: list[dict[str, Any]] = []
        for folder in project.folders:
            items.append(
                {
                    "type": "folder",
                    "uuid": folder.uuid,
                    "name": folder.name,
                    "parent_uuid": folder.parent_uuid,
                }
            )
        for sch in project.schematics:
            items.append(
                {
                    "type": "schematic",
                    "uuid": sch.uuid,
                    "name": sch.name,
                    "folder_uuid": sch.folder_uuid,
                }
            )
            for page in sch.pages:
                items.append(
                    {
                        "type": "schematic_page",
                        "uuid": page.uuid,
                        "name": page.name,
                        "schematic_uuid": sch.uuid,
                        "sheet_number": page.sheet_number,
                    }
                )
        for brd in project.boards:
            items.append(
                {
                    "type": "board",
                    "uuid": brd.uuid,
                    "name": brd.name,
                    "schematic_uuid": brd.schematic_uuid,
                    "folder_uuid": brd.folder_uuid,
                }
            )
        return items
