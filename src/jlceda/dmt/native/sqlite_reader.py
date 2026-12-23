"""Strict read-only SQLite reader for EasyEDA Pro offline .eprj2 project databases."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from jlceda.core.errors import NotFoundError, SecurityError, ValidationError

_SQLITE_MAGIC = b"SQLite format 3\x00"
_SYMBOL_DOC_TYPES = frozenset({2, 17, 18, 19, 20, 21, 22, 25, 31})
_FOOTPRINT_DOC_TYPE = 4
_SCH_DOC_TYPE = 1
_PCB_DOC_TYPE = 3
_PANEL_DOC_TYPE = 26


def _reject_json_constant(constant: str) -> Any:
    raise ValidationError(f"Non-finite JSON constant in .eprj2 metadata: {constant}")


def _build_readonly_sqlite_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro&immutable=1"


def _safe_parse_json(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except json.JSONDecodeError:
        return default


def _normalize_boards_field(raw_boards: Any) -> dict[str, dict[str, str]]:
    parsed = _safe_parse_json(raw_boards, {})
    normalized: dict[str, dict[str, str]] = {}
    if isinstance(parsed, dict):
        for name, item in parsed.items():
            if isinstance(item, dict):
                normalized[str(name)] = {
                    "schematic": str(item.get("schematic") or item.get("sch") or ""),
                    "pcb": str(item.get("pcb") or ""),
                }
    elif isinstance(parsed, list):
        for idx, item in enumerate(parsed, start=1):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("title") or f"Board{idx}")
            key = name
            suffix = 2
            while key in normalized:
                key = f"{name}_{suffix}"
                suffix += 1
            normalized[key] = {
                "schematic": str(item.get("schematic") or item.get("sch") or ""),
                "pcb": str(item.get("pcb") or ""),
            }
    return normalized


def read_eprj2_sqlite(path: Path) -> dict[str, Any]:
    """Read an EasyEDA Pro .eprj2 SQLite database strictly read-only into a V2-compatible bundle."""
    if not isinstance(path, (Path, str)):
        raise ValidationError(f"path must be Path or str, got {type(path).__name__}")
    if "\x00" in str(path):
        raise SecurityError("Null byte is not permitted in .eprj2 path")

    target = Path(path)
    if not target.exists() or not target.is_file():
        raise NotFoundError(
            f"EasyEDA Pro .eprj2 file not found: {target}",
            details={"path": str(target)},
        )

    with target.open("rb") as fh:
        magic = fh.read(16)
    if magic != _SQLITE_MAGIC:
        raise ValidationError(
            f"File is not a valid SQLite 3 .eprj2 archive: {target}",
            details={"path": str(target)},
        )

    uri = _build_readonly_sqlite_uri(target)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        tables = {
            row[0]
            for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not ({"projects", "project_structures"} & tables):
            raise ValidationError(
                f"SQLite database is not an EasyEDA Pro .eprj2 project (missing projects table): {target}",
                details={"path": str(target), "tables": sorted(tables)},
            )

        doc_count = (
            cur.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            if "documents" in tables
            else 0
        )
        history_count = (
            cur.execute("SELECT COUNT(*) FROM history_data").fetchone()[0]
            if "history_data" in tables
            else 0
        )

        # Read project header early for diagnostic context and bundle metadata.
        project_rows = (
            [dict(row) for row in cur.execute("SELECT * FROM projects")]
            if "projects" in tables
            else []
        )
        project_row = project_rows[0] if project_rows else {}
        project_name = str(project_row.get("name") or target.stem).strip() or target.stem

        if doc_count == 0 and history_count > 0:
            raise ValidationError(
                f"Project {project_name!r} ({target.name}) stores design documents only in "
                "EasyEDA Pro V3's opaque 'history_data' snapshot format (0 plaintext rows in "
                "'documents'). Export the project from EasyEDA Pro as .epro2, .epro (V2), or "
                ".eprj3 to inspect or convert it.",
                code="OPAQUE_V3_HISTORY_DATA",
                details={
                    "path": str(target),
                    "project_name": project_name,
                    "documents_count": 0,
                    "history_data_count": int(history_count),
                },
            )

        if "documents" not in tables:
            raise ValidationError(
                f"EasyEDA Pro .eprj2 database missing required 'documents' table: {target}",
                details={"path": str(target), "tables": sorted(tables)},
            )

        db_versions = (
            {str(row["key"]): row["value"] for row in cur.execute("SELECT key, value FROM db_versions")}
            if "db_versions" in tables
            else {}
        )

        config: dict[str, Any] = {
            "title": project_name,
            "cbbProject": bool(project_row.get("cbb_project", 0)),
            "projectUuid": str(project_row.get("uuid") or ""),
            "dbVersions": db_versions,
        }
        boards = _normalize_boards_field(project_row.get("boards"))

        # 1. Schematics table
        schematics: dict[str, dict[str, Any]] = {}
        schematic_sort_orders: dict[str, list[str]] = {}
        if "schematics" in tables:
            for row in cur.execute("SELECT * FROM schematics"):
                row_d = dict(row)
                sch_uuid = str(row_d.get("uuid") or "")
                if not sch_uuid:
                    continue
                sch_name = str(
                    row_d.get("display_name") or row_d.get("name") or f"Schematic_{sch_uuid[:8]}"
                )
                schematics[sch_uuid] = {
                    "name": sch_name,
                    "sheets": [],
                }
                raw_sort = str(row_d.get("sort") or "").strip()
                if raw_sort:
                    schematic_sort_orders[sch_uuid] = [
                        part.strip() for part in raw_sort.split(",") if part.strip()
                    ]

        # 2. Documents table (SCH sheets, PCBs, Panels)
        pcbs: dict[str, str] = {}
        sheet_texts: dict[str, str] = {}
        pcb_texts: dict[str, str] = {}
        panels: dict[str, str] = {}
        panel_texts: dict[str, str] = {}
        other_documents: list[dict[str, Any]] = []
        sheet_paths: dict[str, str] = {}

        for row in cur.execute("SELECT * FROM documents"):
            row_d = dict(row)
            doc_uuid = str(row_d.get("uuid") or "")
            if not doc_uuid:
                continue
            doc_type = row_d.get("docType")
            title = str(row_d.get("title") or "")
            display_title = str(row_d.get("display_title") or title or doc_uuid[:8])
            data_str = str(row_d.get("dataStr") or "")

            if doc_type == _SCH_DOC_TYPE:
                sch_uuid = str(row_d.get("schematic_uuid") or "") or "__default_schematic__"
                if sch_uuid not in schematics:
                    schematics[sch_uuid] = {"name": "Schematic1", "sheets": []}
                raw_sheet_id = row_d.get("sheet_id")
                sheet_id = int(raw_sheet_id) if isinstance(raw_sheet_id, int) and raw_sheet_id >= 1 else (
                    len(schematics[sch_uuid]["sheets"]) + 1
                )
                schematics[sch_uuid]["sheets"].append(
                    {
                        "uuid": doc_uuid,
                        "id": sheet_id,
                        "name": title or display_title,
                        "display_title": display_title,
                    }
                )
                sheet_texts[doc_uuid] = data_str
                sheet_paths[f"{sch_uuid}/{sheet_id}"] = doc_uuid
            elif doc_type == _PCB_DOC_TYPE:
                pcbs[doc_uuid] = display_title
                pcb_texts[doc_uuid] = data_str
            elif doc_type == _PANEL_DOC_TYPE:
                panels[doc_uuid] = display_title
                panel_texts[doc_uuid] = data_str
            else:
                other_documents.append(
                    {
                        "uuid": doc_uuid,
                        "title": title,
                        "display_title": display_title,
                        "docType": doc_type,
                        "dataStr": data_str,
                    }
                )

        # Sort sheets within each schematic according to schematic sort order then sheet_id.
        for sch_uuid, sch_info in schematics.items():
            sort_list = schematic_sort_orders.get(sch_uuid, [])
            order_index = {uid: idx for idx, uid in enumerate(sort_list)}
            sch_info["sheets"].sort(
                key=lambda s: (
                    order_index.get(s["uuid"], len(order_index)),
                    int(s.get("id", 0)),
                    str(s.get("uuid", "")),
                )
            )

        # 3. Attributes table grouped by device_uuid
        attrs_by_device: dict[str, dict[str, str]] = {}
        if "attributes" in tables:
            for row in cur.execute("SELECT key, value, device_uuid FROM attributes"):
                dev_uuid = str(row["device_uuid"] or "")
                key = str(row["key"] or "")
                if not dev_uuid or not key:
                    continue
                val = "" if row["value"] is None else str(row["value"])
                attrs_by_device.setdefault(dev_uuid, {})[key] = val

        # 4. Devices table
        devices: dict[str, dict[str, Any]] = {}
        if "devices" in tables:
            for row in cur.execute("SELECT * FROM devices"):
                row_d = dict(row)
                dev_uuid = str(row_d.get("uuid") or "")
                if not dev_uuid:
                    continue
                title = str(row_d.get("title") or "")
                display_title = str(row_d.get("display_title") or title or dev_uuid[:8])
                devices[dev_uuid] = {
                    "uuid": dev_uuid,
                    "title": title,
                    "display_title": display_title,
                    "description": str(row_d.get("description") or ""),
                    "source": str(row_d.get("source") or ""),
                    "footprint_type": row_d.get("footprint_type"),
                    "symbol_type": row_d.get("symbol_type"),
                    "attributes": dict(attrs_by_device.get(dev_uuid, {})),
                }

        # 5. Components table (symbols and footprints)
        symbols: dict[str, dict[str, Any]] = {}
        footprints: dict[str, dict[str, Any]] = {}
        symbol_texts: dict[str, str] = {}
        footprint_texts: dict[str, str] = {}
        other_components: dict[str, dict[str, Any]] = {}

        if "components" in tables:
            for row in cur.execute("SELECT * FROM components"):
                row_d = dict(row)
                comp_uuid = str(row_d.get("uuid") or "")
                if not comp_uuid:
                    continue
                doc_type = row_d.get("docType")
                title = str(row_d.get("title") or "")
                display_title = str(row_d.get("display_title") or title or comp_uuid[:8])
                desc = str(row_d.get("description") or "")
                data_str = str(row_d.get("dataStr") or "")
                meta = {
                    "uuid": comp_uuid,
                    "title": title,
                    "display_title": display_title,
                    "type": doc_type,
                    "desc": desc,
                    "source": str(row_d.get("source") or ""),
                }
                if doc_type == _FOOTPRINT_DOC_TYPE:
                    footprints[comp_uuid] = meta
                    footprint_texts[comp_uuid] = data_str
                elif doc_type in _SYMBOL_DOC_TYPES:
                    symbols[comp_uuid] = meta
                    symbol_texts[comp_uuid] = data_str
                else:
                    other_components[comp_uuid] = {**meta, "dataStr": data_str}

        # 6. Resources table (embedded blobs/images)
        resources: dict[str, dict[str, Any]] = {}
        if "resources" in tables:
            for row in cur.execute("SELECT hash, dataStr, filename FROM resources"):
                res_hash = str(row["hash"] or "")
                if not res_hash:
                    continue
                resources[res_hash] = {
                    "hash": res_hash,
                    "filename": str(row["filename"] or ""),
                    "dataStr": str(row["dataStr"] or ""),
                }

        # Optional extra tables preserved in raw_meta for diagnostics/roundtrip
        project_structures: list[dict[str, Any]] = []
        if "project_structures" in tables:
            for row in cur.execute("SELECT id, ticket, project_uuid, branch_uuid, structure FROM project_structures"):
                project_structures.append(
                    {
                        "id": row["id"],
                        "ticket": row["ticket"],
                        "project_uuid": row["project_uuid"],
                        "branch_uuid": row["branch_uuid"],
                        "structure": _safe_parse_json(row["structure"], {}),
                    }
                )

        coppers: dict[str, str] = {}
        if "coppers" in tables:
            for row in cur.execute("SELECT path, dataStr FROM coppers"):
                if row["path"]:
                    coppers[str(row["path"])] = str(row["dataStr"] or "")

        raw_meta: dict[str, Any] = {
            "source_path": str(target),
            "db_versions": db_versions,
            "project_row": {
                k: v for k, v in project_row.items() if k not in ("thumb",)
            },
            "panels": panels,
            "panel_texts": panel_texts,
            "resources": resources,
            "coppers": coppers,
            "sheet_paths": sheet_paths,
            "project_structures": project_structures,
            "other_documents": other_documents,
            "other_components": other_components,
            "history_data_count": int(history_count),
        }

        return {
            "project_name": project_name,
            "config": config,
            "schematics": schematics,
            "pcbs": pcbs,
            "boards": boards,
            "devices": devices,
            "symbols": symbols,
            "footprints": footprints,
            "sheet_texts": sheet_texts,
            "pcb_texts": pcb_texts,
            "symbol_texts": symbol_texts,
            "footprint_texts": footprint_texts,
            "raw_meta": raw_meta,
        }
    except sqlite3.Error as exc:
        raise ValidationError(
            f"SQLite error reading EasyEDA Pro .eprj2 file {target}: {exc}",
            details={"path": str(target)},
        ) from exc
    finally:
        if conn is not None:
            conn.close()
