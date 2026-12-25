"""V2 JSON-lines, V3 log-document stream, and archive format detection utilities."""

from __future__ import annotations

import json
import sqlite3
import stat
import zipfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from jlceda.core.errors import NotFoundError, SecurityError, ValidationError
from jlceda.dmt.native.models import ArchiveFormat

_SQLITE_MAGIC = b"SQLite format 3\x00"


def _reject_json_constant(constant: str) -> Any:
    raise ValidationError(f"Non-finite JSON constant in native stream: {constant}")


def validate_zip_entry(info: zipfile.ZipInfo) -> None:
    """Validate a ZIP entry against path traversal, absolute/drive paths, null bytes, and symlinks."""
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
            f"Symlink entry prohibited in archive: {info.filename!r}"
        )


def parse_v2_jsonl(text: str) -> list[list[Any]]:
    """Parse EasyEDA Pro V2 JSON-array-per-line document text (rejecting NaN/Inf)."""
    if not isinstance(text, str):
        raise ValidationError(f"V2 JSONL input must be str, got {type(text).__name__}")

    records: list[list[Any]] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.lstrip("\ufeff").strip() if line_no == 1 else raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            raise ValidationError(
                f"Malformed JSON on V2 JSONL line {line_no}: {exc}",
                details={"line": line_no},
            ) from exc
        if not isinstance(parsed, list):
            raise ValidationError(
                f"V2 JSONL line {line_no} must be a JSON array, got {type(parsed).__name__}",
                details={"line": line_no},
            )
        if not parsed:
            continue
        records.append(parsed)
    return records


def serialize_v2_jsonl(records: Sequence[Sequence[Any]]) -> str:
    """Serialize EasyEDA Pro V2 records to strict UTF-8 JSON-array lines."""
    if isinstance(records, (str, bytes)):
        raise ValidationError("records must be a sequence of JSON-array records, not str/bytes")

    lines: list[str] = []
    for idx, record in enumerate(records):
        if isinstance(record, (str, bytes)) or not isinstance(record, Sequence):
            raise ValidationError(
                f"Record at index {idx} must be a sequence, got {type(record).__name__}"
            )
        try:
            encoded = json.dumps(
                list(record),
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"Cannot serialize V2 JSONL record at index {idx}: {exc}",
                details={"index": idx},
            ) from exc
        lines.append(encoded)
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _is_newer_version(
    new_ticket: float,
    new_client: str,
    old_ticket: float,
    old_client: str,
) -> bool:
    if new_ticket != old_ticket:
        return new_ticket > old_ticket
    return new_client < old_client


def _numeric_ticket(value: Any, line_no: int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(
            f"V3 record ticket on line {line_no} must be numeric, got {value!r}",
            details={"line": line_no},
        )
    return float(value)


def parse_v3_stream(text: str) -> list[dict[str, Any]]:
    """Parse EasyEDA Pro V3 `outer_json || inner_json |` stream with eventual consistency."""
    if not isinstance(text, str):
        raise ValidationError(f"V3 stream input must be str, got {type(text).__name__}")

    docs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    doc_order: list[tuple[str, str]] = []
    current_doc_key: tuple[str, str] | None = None
    current_client: str = ""
    anon_counter = 0

    def _get_or_create_doc(doc_key: tuple[str, str], doc_head: dict[str, Any]) -> dict[str, Any]:
        if doc_key not in docs_by_key:
            docs_by_key[doc_key] = {
                "doc_head": dict(doc_head),
                "head_version": None,
                "deleted_version": None,
                "entries": {},  # (type, id) -> {"ticket": float, "client": str, "deleted": bool, "data": Any, "order": int}
                "next_order": 0,
            }
            doc_order.append(doc_key)
        return docs_by_key[doc_key]

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.lstrip("\ufeff").strip() if line_no == 1 else raw_line.strip()
        if not line:
            continue
        if line.endswith("|") and "||" in line[:-1]:
            line = line[:-1].rstrip()

        sep_idx = line.find("||")
        if sep_idx < 0:
            raise ValidationError(
                f"Missing '||' delimiter on V3 stream line {line_no}",
                details={"line": line_no},
            )
        outer_str = line[:sep_idx].strip()
        inner_str = line[sep_idx + 2 :].strip()

        try:
            outer = json.loads(outer_str, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            raise ValidationError(
                f"Malformed outer JSON on V3 stream line {line_no}: {exc}",
                details={"line": line_no},
            ) from exc
        if not isinstance(outer, dict):
            raise ValidationError(
                f"Outer V3 metadata on line {line_no} must be a JSON object",
                details={"line": line_no},
            )

        if inner_str == "":
            inner: Any = ""
        else:
            try:
                inner = json.loads(inner_str, parse_constant=_reject_json_constant)
            except json.JSONDecodeError as exc:
                raise ValidationError(
                    f"Malformed inner JSON on V3 stream line {line_no}: {exc}",
                    details={"line": line_no},
                ) from exc

        rec_type = outer.get("type")
        if not isinstance(rec_type, str) or not rec_type:
            raise ValidationError(
                f"Missing string 'type' in V3 outer metadata on line {line_no}",
                details={"line": line_no},
            )
        ticket = _numeric_ticket(outer.get("ticket", 0), line_no)

        if rec_type in ("DOCHEAD", "DOCTYPE"):
            if not isinstance(inner, dict):
                raise ValidationError(
                    f"{rec_type} inner payload on line {line_no} must be a JSON object",
                    details={"line": line_no},
                )
            doc_type = str(inner.get("docType", ""))
            doc_uuid = str(inner.get("uuid", ""))
            current_client = str(inner.get("client", ""))
            if doc_uuid:
                doc_key = (doc_type, doc_uuid)
            else:
                anon_counter += 1
                doc_key = (doc_type, f"__anon_{anon_counter}")
            state = _get_or_create_doc(doc_key, inner)
            prev_head_ver = state["head_version"]
            if prev_head_ver is None or _is_newer_version(
                ticket, current_client, prev_head_ver[0], prev_head_ver[1]
            ):
                state["doc_head"] = dict(inner)
                state["head_version"] = (ticket, current_client)
            current_doc_key = doc_key
            continue

        if current_doc_key is None:
            anon_counter += 1
            current_doc_key = ("", f"__implicit_{anon_counter}")
            _get_or_create_doc(current_doc_key, {})

        state = docs_by_key[current_doc_key]

        if rec_type == "DELETE_DOC":
            prev_del_ver = state["deleted_version"]
            if prev_del_ver is None or _is_newer_version(
                ticket, current_client, prev_del_ver[0], prev_del_ver[1]
            ):
                state["deleted_version"] = (ticket, current_client)
            continue

        rec_id = str(outer.get("id", ""))
        key = (rec_type, rec_id)
        is_deleted = inner == ""
        entries = state["entries"]
        existing = entries.get(key)
        if existing is None:
            entries[key] = {
                "ticket": ticket,
                "client": current_client,
                "deleted": is_deleted,
                "data": inner,
                "order": state["next_order"],
            }
            state["next_order"] += 1
        elif _is_newer_version(ticket, current_client, existing["ticket"], existing["client"]):
            existing["ticket"] = ticket
            existing["client"] = current_client
            existing["deleted"] = is_deleted
            existing["data"] = inner

    result: list[dict[str, Any]] = []
    for doc_key in doc_order:
        state = docs_by_key[doc_key]
        del_ver = state["deleted_version"]
        if del_ver is not None:
            head_ver = state["head_version"]
            # Deleted unless a strictly newer DOCHEAD revived the document.
            if head_ver is None or not _is_newer_version(
                head_ver[0], head_ver[1], del_ver[0], del_ver[1]
            ):
                continue

        surviving = [
            (key, entry)
            for key, entry in state["entries"].items()
            if not entry["deleted"]
        ]
        surviving.sort(key=lambda item: item[1]["order"])

        records_map: dict[tuple[str, str], dict[str, Any]] = {}
        ordered_records: list[dict[str, Any]] = []
        for (rec_type, rec_id), entry in surviving:
            payload = entry["data"] if isinstance(entry["data"], dict) else {"value": entry["data"]}
            records_map[(rec_type, rec_id)] = payload
            ticket_val = int(entry["ticket"]) if float(entry["ticket"]).is_integer() else entry["ticket"]
            ordered_records.append(
                {
                    "type": rec_type,
                    "id": rec_id,
                    "ticket": ticket_val,
                    "data": payload,
                }
            )

        result.append(
            {
                "doc_head": state["doc_head"],
                "records": records_map,
                "ordered_records": ordered_records,
            }
        )
    return result


def serialize_v3_stream(documents: Sequence[dict[str, Any]]) -> str:
    """Serialize a sequence of parsed/constructed V3 documents to `outer||inner|` lines."""
    if isinstance(documents, (str, bytes)):
        raise ValidationError("documents must be a sequence of document dicts")

    lines: list[str] = []
    for doc_idx, doc in enumerate(documents):
        if not isinstance(doc, dict):
            raise ValidationError(
                f"V3 document at index {doc_idx} must be a dict, got {type(doc).__name__}"
            )
        doc_head = doc.get("doc_head", {})
        if not isinstance(doc_head, dict):
            raise ValidationError(f"V3 document {doc_idx} doc_head must be a dict")

        ticket_counter = 1
        head_ticket = doc_head.get("ticket", ticket_counter)
        if isinstance(head_ticket, bool) or not isinstance(head_ticket, (int, float)):
            head_ticket = ticket_counter
        try:
            head_outer = json.dumps(
                {"type": "DOCHEAD", "ticket": head_ticket},
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            head_inner = json.dumps(
                doc_head,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"Cannot serialize DOCHEAD for V3 document {doc_idx}: {exc}"
            ) from exc
        lines.append(f"{head_outer}||{head_inner}|")

        ordered = doc.get("ordered_records")
        if ordered is not None:
            if not isinstance(ordered, Sequence) or isinstance(ordered, (str, bytes)):
                raise ValidationError(f"V3 document {doc_idx} ordered_records must be a sequence")
            for rec_idx, rec in enumerate(ordered):
                if not isinstance(rec, dict):
                    raise ValidationError(
                        f"V3 document {doc_idx} ordered_records[{rec_idx}] must be a dict"
                    )
                rec_type = rec.get("type")
                if not isinstance(rec_type, str) or not rec_type:
                    raise ValidationError(
                        f"V3 document {doc_idx} ordered_records[{rec_idx}] missing 'type'"
                    )
                rec_id = str(rec.get("id", ""))
                ticket_counter += 1
                rec_ticket = rec.get("ticket", ticket_counter)
                if isinstance(rec_ticket, bool) or not isinstance(rec_ticket, (int, float)):
                    rec_ticket = ticket_counter
                payload = rec["data"] if "data" in rec else rec.get("inner", {})
                outer_obj: dict[str, Any] = {"type": rec_type, "id": rec_id, "ticket": rec_ticket}
                try:
                    outer_json = json.dumps(
                        outer_obj,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                    inner_json = json.dumps(
                        payload,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                except (TypeError, ValueError) as exc:
                    raise ValidationError(
                        f"Cannot serialize V3 record ({rec_type}, {rec_id}): {exc}"
                    ) from exc
                lines.append(f"{outer_json}||{inner_json}|")
        else:
            records_map = doc.get("records", {})
            if not isinstance(records_map, dict):
                raise ValidationError(f"V3 document {doc_idx} records must be a dict")
            for (rec_type, rec_id), payload in records_map.items():
                ticket_counter += 1
                outer_obj = {"type": str(rec_type), "id": str(rec_id), "ticket": ticket_counter}
                try:
                    outer_json = json.dumps(
                        outer_obj,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                    inner_json = json.dumps(
                        payload,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                except (TypeError, ValueError) as exc:
                    raise ValidationError(
                        f"Cannot serialize V3 record ({rec_type}, {rec_id}): {exc}"
                    ) from exc
                lines.append(f"{outer_json}||{inner_json}|")

    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _read_zip_json_dict(zf: zipfile.ZipFile, entry_name: str) -> dict[str, Any]:
    try:
        raw_bytes = zf.read(entry_name)
    except KeyError as exc:
        raise ValidationError(f"Missing entry {entry_name!r} in ZIP archive") from exc
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"Entry {entry_name!r} is not valid UTF-8: {exc}") from exc
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"Malformed JSON in {entry_name!r}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValidationError(
            f"Entry {entry_name!r} must be a JSON object, got {type(parsed).__name__}"
        )
    return parsed


def _verify_eprj2_sqlite_tables(path: Path) -> None:
    uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        cur = conn.cursor()
        tables = {
            row[0]
            for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    except sqlite3.Error as exc:
        raise ValidationError(
            f"Unable to read SQLite archive {path}: {exc}",
            details={"path": str(path)},
        ) from exc
    finally:
        if conn is not None:
            conn.close()

    if not ({"projects", "project_structures"} & tables):
        raise ValidationError(
            f"SQLite file does not contain EasyEDA Pro .eprj2 tables ('projects'/'project_structures'): {path}",
            details={"path": str(path), "tables": sorted(tables)},
        )


def detect_archive_format(path: Path) -> ArchiveFormat:
    """Detect archive format across jlceda .epro and EasyEDA Pro V2/V3/V4 containers."""
    if not isinstance(path, (Path, str)):
        raise ValidationError(f"path must be Path or str, got {type(path).__name__}")
    raw_str = str(path)
    if "\x00" in raw_str:
        raise SecurityError("Null byte is not permitted in archive path")
    target = Path(path)
    if not target.exists():
        raise NotFoundError(
            f"Archive path not found: {target}",
            details={"path": str(target)},
        )

    # 1. Directory with *.eprj3 -> NATIVE_EPRJ3
    if target.is_dir():
        if any(entry.is_file() for entry in target.glob("*.eprj3")):
            return ArchiveFormat.NATIVE_EPRJ3
        raise ValidationError(
            f"Directory does not contain a .eprj3 project manifest: {target}",
            details={"path": str(target)},
        )

    if not target.is_file():
        raise ValidationError(f"Path is neither a regular file nor directory: {target}")

    # 2. SQLite 3 magic header -> NATIVE_EPRJ2
    with target.open("rb") as fh:
        magic = fh.read(16)
    if magic == _SQLITE_MAGIC:
        _verify_eprj2_sqlite_tables(target)
        return ArchiveFormat.NATIVE_EPRJ2

    # 3. ZIP archive -> validate all entries against Zip Slip / symlinks first
    try:
        with zipfile.ZipFile(target, "r") as zf:
            for info in zf.infolist():
                validate_zip_entry(info)
            names = set(zf.namelist())

            if "project2.json" in names:
                _read_zip_json_dict(zf, "project2.json")
                if not any(name.endswith(".epru") for name in names):
                    raise ValidationError(
                        f"Archive contains project2.json without any .epru payload: {target}",
                        details={"path": str(target)},
                    )
                return ArchiveFormat.NATIVE_EPRO2

            if "project.json" in names:
                meta = _read_zip_json_dict(zf, "project.json")
                has_native_dirs = any(
                    name.startswith(("SHEET/", "PCB/", "SYMBOL/", "FOOTPRINT/"))
                    for name in names
                )
                has_jlceda_lib = "libraries/library.json" in names
                if (
                    isinstance(meta.get("schematics"), dict)
                    or isinstance(meta.get("boards"), dict)
                    or has_native_dirs
                ) and not has_jlceda_lib:
                    return ArchiveFormat.NATIVE_EPRO_V2
                if (
                    isinstance(meta.get("schematics"), list)
                    and isinstance(meta.get("boards"), list)
                    and has_jlceda_lib
                ):
                    return ArchiveFormat.JLCEDA_EPRO
                raise ValidationError(
                    f"Ambiguous or unrecognized project.json schema in archive: {target}",
                    details={"path": str(target)},
                )

            raise ValidationError(
                f"ZIP archive missing project.json and project2.json manifests: {target}",
                details={"path": str(target)},
            )
    except zipfile.BadZipFile as exc:
        raise ValidationError(
            f"Unsupported or corrupt project archive {target}: {exc}",
            details={"path": str(target)},
        ) from exc
