"""Native EasyEDA Pro archive orchestrator (.epro V2, .epro2 V3, .eprj2 SQLite, .eprj3 folder)."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import re
import tempfile
import zipfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from jlceda.core.errors import (
    ConflictError,
    ExportError,
    SecurityError,
    ValidationError,
)
from jlceda.core.units import Unit
from jlceda.core.validation import require_uuid
from jlceda.dmt.models import (
    DMT_Board,
    DMT_ProjectInfo,
    DMT_Schematic,
    DMT_SchematicPage,
)
from jlceda.dmt.native.jsonl import (
    detect_archive_format,
    parse_v2_jsonl,
    parse_v3_stream,
    serialize_v2_jsonl,
    serialize_v3_stream,
    validate_zip_entry,
)
from jlceda.dmt.native.lib_mapper import (
    export_v2_library,
    export_v3_footprint_doc,
    export_v3_symbol_doc,
    import_native_library,
    import_v3_footprint_doc,
    import_v3_symbol_doc,
)
from jlceda.dmt.native.models import (
    ArchiveFormat,
    NativeConversionWarning,
    NativeExportReport,
    NativeImportReport,
    sanitize_uuid,
)
from jlceda.dmt.native.pcb_mapper import (
    export_v2_pcb,
    export_v3_pcb,
    import_v2_pcb,
    import_v3_pcb,
)
from jlceda.dmt.native.sch_mapper import (
    export_v2_schematic_sheet,
    export_v3_schematic_sheet,
    import_v2_schematic_sheet,
    import_v3_schematic_sheet,
)
from jlceda.dmt.native.sqlite_reader import read_eprj2_sqlite
from jlceda.lib.models import (
    LIB_Classification,
    LIB_Device,
    LIB_Footprint,
    LIB_Symbol,
)
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb.document import PCB_Document
from jlceda.sch.document import SCH_Document
from jlceda.sys.storage import _replace_with_retry

_DEFAULT_V3_CLIENT = "jlceda0000000001"
_VIRTUAL_SYMBOL_TYPES = frozenset({18, 19, 20, 21, 22, 25, 31})
_EPRJ3_STREAM_SUFFIXES = frozenset(
    {
        ".esch2",
        ".epcb2",
        ".esym2",
        ".efoo2",
        ".edev2",
        ".epru",
        ".epan2",
        ".ecfg",
        ".evar",
        ".ebrd",
        ".eboard",
    }
)
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_UNSAFE_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00]+')

_FORMAT_ALIASES: dict[str, ArchiveFormat] = {
    "jlceda": ArchiveFormat.JLCEDA_EPRO,
    "jlceda_epro": ArchiveFormat.JLCEDA_EPRO,
    "epro": ArchiveFormat.NATIVE_EPRO_V2,
    "v2": ArchiveFormat.NATIVE_EPRO_V2,
    "native_epro": ArchiveFormat.NATIVE_EPRO_V2,
    "native_epro_v2": ArchiveFormat.NATIVE_EPRO_V2,
    "epro2": ArchiveFormat.NATIVE_EPRO2,
    "v3": ArchiveFormat.NATIVE_EPRO2,
    "native_epro2": ArchiveFormat.NATIVE_EPRO2,
    "eprj2": ArchiveFormat.NATIVE_EPRJ2,
    "native_eprj2": ArchiveFormat.NATIVE_EPRJ2,
    "eprj3": ArchiveFormat.NATIVE_EPRJ3,
    "native_eprj3": ArchiveFormat.NATIVE_EPRJ3,
}


def _reject_json_constant(constant: str) -> Any:
    raise ValidationError(f"Non-finite JSON constant in native archive: {constant}")


def _validate_path_arg(raw_path: str | Path, label: str = "path") -> Path:
    if not isinstance(raw_path, (str, Path)):
        raise ValidationError(f"{label} must be str or Path, got {type(raw_path).__name__}")
    raw_str = str(raw_path)
    if not raw_str.strip():
        raise ValidationError(f"{label} must not be empty")
    if "\x00" in raw_str:
        raise SecurityError(f"Null byte is not permitted in {label}")
    return Path(raw_path).resolve()


def _validate_safe_entry_name(entry_name: str) -> str:
    if not isinstance(entry_name, str) or not entry_name:
        raise SecurityError(f"Invalid empty ZIP entry name: {entry_name!r}")
    if "\x00" in entry_name:
        raise SecurityError(f"Null byte in ZIP entry name: {entry_name!r}")
    if entry_name.startswith("/") or "\\" in entry_name or ":" in entry_name:
        raise SecurityError(f"Unsafe path in ZIP entry name: {entry_name!r}")
    parts = PurePosixPath(entry_name).parts
    if not parts or ".." in parts:
        raise SecurityError(f"Path traversal in ZIP entry name: {entry_name!r}")
    return entry_name


def _read_zip_text(zf: zipfile.ZipFile, entry_name: str) -> str:
    try:
        raw_bytes = zf.read(entry_name)
    except KeyError as exc:
        raise ValidationError(f"Missing required entry in archive: {entry_name}") from exc
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"Archive entry {entry_name!r} is not valid UTF-8: {exc}") from exc


def _read_zip_json_dict(zf: zipfile.ZipFile, entry_name: str) -> dict[str, Any]:
    raw_text = _read_zip_text(zf, entry_name)
    try:
        parsed = json.loads(raw_text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"Malformed JSON in {entry_name!r}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValidationError(
            f"Archive entry {entry_name!r} must be a JSON object, got {type(parsed).__name__}"
        )
    return parsed


def _dump_json_bytes(payload: Any, label: str) -> bytes:
    try:
        text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Cannot serialize {label} to JSON: {exc}") from exc
    return text.encode("utf-8")


def _atomic_write_zip(
    target: Path,
    entries: Sequence[tuple[str, bytes]],
    *,
    overwrite: bool,
) -> None:
    if target.exists() and not overwrite:
        raise ConflictError(
            f"Archive already exists and overwrite=False: {target}",
            details={"path": str(target)},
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
                safe_name = _validate_safe_entry_name(entry_name)
                zf.writestr(safe_name, payload)
        _replace_with_retry(tmp_name, target)
        tmp_name = None
    finally:
        if tmp_name is not None and os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if (value == value and abs(value) != float("inf")) else 0.0
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = "|".join(str(p) for p in k) if isinstance(k, tuple) else str(k)
            out[key_str] = _json_safe(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


def _strip_v3_doc_for_json(v3_doc: dict[str, Any]) -> dict[str, Any]:
    ordered = v3_doc.get("ordered_records")
    if not isinstance(ordered, list):
        ordered = []
        records_map = v3_doc.get("records", {})
        if isinstance(records_map, dict):
            ticket = 1
            for key, payload in records_map.items():
                ticket += 1
                if isinstance(key, tuple) and len(key) >= 2:
                    ordered.append(
                        {
                            "type": str(key[0]),
                            "id": str(key[1]),
                            "ticket": ticket,
                            "data": _json_safe(payload),
                        }
                    )
    return {
        "doc_head": _json_safe(v3_doc.get("doc_head", {})),
        "ordered_records": _json_safe(ordered),
    }


def _alloc_unique_uuid(raw_id: str, prefix: str, used: set[str]) -> str:
    base = sanitize_uuid(raw_id, prefix=prefix) if raw_id else require_uuid()
    candidate = base
    suffix = 2
    while candidate in used:
        trim = max(1, 128 - len(str(suffix)) - 1)
        candidate = f"{base[:trim]}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _alloc_unique_name(raw_name: str, fallback: str, used: set[str]) -> str:
    base = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else fallback
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _normalize_boards_map(raw_boards: Any) -> dict[str, dict[str, str]]:
    normalized: dict[str, dict[str, str]] = {}
    if isinstance(raw_boards, dict):
        for name, item in raw_boards.items():
            if isinstance(item, dict):
                normalized[str(name)] = {
                    "schematic": str(item.get("schematic") or item.get("sch") or ""),
                    "pcb": str(item.get("pcb") or ""),
                }
    elif isinstance(raw_boards, list):
        for idx, item in enumerate(raw_boards, start=1):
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


def _hydrate_library_registry(libraries_data: dict[str, Any]) -> LIB_LibrariesList:
    registry = LIB_LibrariesList(include_standard_parts=False)
    if not isinstance(libraries_data, dict) or not libraries_data:
        return registry
    section_keys = ("symbols", "footprints", "simulation_models", "devices")
    if any(isinstance(libraries_data.get(k), list) for k in section_keys):
        filtered = {
            k: libraries_data.get(k, [])
            for k in section_keys
            if isinstance(libraries_data.get(k), list)
        }
        registry.import_library(filtered, overwrite=True)
    return registry


def _count_library_items(libraries_data: dict[str, Any]) -> tuple[int, int, int]:
    if not isinstance(libraries_data, dict):
        return (0, 0, 0)
    devs = len(libraries_data["devices"]) if isinstance(libraries_data.get("devices"), list) else 0
    syms = len(libraries_data["symbols"]) if isinstance(libraries_data.get("symbols"), list) else 0
    fps = len(libraries_data["footprints"]) if isinstance(libraries_data.get("footprints"), list) else 0
    return (devs, syms, fps)


def _safe_filename_stem(raw_name: str, fallback: str = "project") -> str:
    cleaned = _UNSAFE_FILENAME_CHARS_RE.sub("_", raw_name).strip(" .")
    if not cleaned:
        cleaned = fallback
    return cleaned[:64]


def _get_v3_meta(v3_doc: dict[str, Any]) -> dict[str, Any]:
    records_map = v3_doc.get("records")
    if isinstance(records_map, dict):
        direct = records_map.get(("META", "META"))
        if isinstance(direct, dict):
            return copy.deepcopy(direct)
    for rec in v3_doc.get("ordered_records", []):
        if isinstance(rec, dict) and str(rec.get("type", "")) == "META":
            data = rec.get("data")
            if isinstance(data, dict):
                return copy.deepcopy(data)
    return {}


def _detect_v3_doc_y_down(v3_doc: dict[str, Any], *, default_y_down: bool) -> bool:
    doc_head = v3_doc.get("doc_head")
    if isinstance(doc_head, dict):
        axis = doc_head.get("yAxisDirection")
        if axis == "up":
            return False
        if axis == "down":
            return True

    for rec in v3_doc.get("ordered_records", []):
        if not isinstance(rec, dict):
            continue
        data = rec.get("data")
        if not isinstance(data, dict):
            continue
        axis = data.get("yAxisDirection")
        if axis == "up":
            return False
        if axis == "down":
            return True

    return default_y_down


def _clean_designator_prefix(raw_designator: str | None, symbol_type: int) -> str:
    if raw_designator:
        cleaned = raw_designator.strip().rstrip("?").strip()
        if cleaned:
            return cleaned
    if symbol_type == 18:
        return "PWR"
    if symbol_type == 19:
        return "NET"
    return "U"


def _infer_classification(
    prefix: str,
    name: str,
    description: str,
    symbol_type: int,
) -> LIB_Classification:
    if symbol_type == 18:
        return LIB_Classification.POWER
    upper = prefix.upper()
    if upper.startswith(("R", "RP", "RV", "RT", "RN")):
        return LIB_Classification.RESISTOR
    if upper.startswith(("C", "CP", "EC")):
        return LIB_Classification.CAPACITOR
    if upper.startswith(("L", "FB", "T")):
        return LIB_Classification.INDUCTOR
    if upper.startswith(("D", "LED", "TVS", "ESD", "ZD")):
        return LIB_Classification.DIODE
    if upper.startswith(("Q", "M", "MOS", "VT")):
        return LIB_Classification.TRANSISTOR
    if upper.startswith(("U", "IC")):
        return LIB_Classification.IC
    if upper.startswith(("J", "P", "CN", "CON", "H", "USB", "DC", "BT", "X")):
        return LIB_Classification.CONNECTOR
    if upper.startswith(("PWR", "VCC", "GND")):
        return LIB_Classification.POWER
    if upper.startswith(("SW", "K", "S", "MH", "FID", "HOLE", "MK")):
        return LIB_Classification.MECHANICAL
    haystack = f"{name} {description}".lower()
    if any(tok in haystack for tok in ("resistor", "电阻")):
        return LIB_Classification.RESISTOR
    if any(tok in haystack for tok in ("capacitor", "电容")):
        return LIB_Classification.CAPACITOR
    if any(tok in haystack for tok in ("inductor", "电感")):
        return LIB_Classification.INDUCTOR
    if any(tok in haystack for tok in ("diode", "led", "二极管")):
        return LIB_Classification.DIODE
    if any(tok in haystack for tok in ("mosfet", "transistor", "三极管")):
        return LIB_Classification.TRANSISTOR
    if any(tok in haystack for tok in ("connector", "header", "socket", "usb", "接插件")):
        return LIB_Classification.CONNECTOR
    return LIB_Classification.OTHER


def _build_device_pin_map(
    sym_obj: LIB_Symbol,
    fp_obj: LIB_Footprint,
    sym_extra: dict[str, Any],
    fp_extra: dict[str, Any],
) -> tuple[dict[str, str], bool]:
    if not sym_obj.pins:
        return ({}, True)
    pad_nums = [pad.pad_number for pad in fp_obj.pads]
    pad_set = set(pad_nums)
    fp_orig_to_pad: dict[str, list[str]] = {}
    raw_pad_map = fp_extra.get("pad_number_map")
    if isinstance(raw_pad_map, dict):
        for clean_num, orig_num in raw_pad_map.items():
            if orig_num:
                fp_orig_to_pad.setdefault(str(orig_num), []).append(str(clean_num))
    sym_pin_orig = sym_extra.get("pin_number_map")
    sym_pin_orig_map = sym_pin_orig if isinstance(sym_pin_orig, dict) else {}

    pin_map: dict[str, str] = {}
    used_pads: set[str] = set()
    complete = True
    for pin in sym_obj.pins:
        pnum = pin.pin_number
        if pnum in pad_set:
            pin_map[pnum] = pnum
            used_pads.add(pnum)
            continue
        orig_pnum = str(sym_pin_orig_map.get(pnum, pnum))
        if orig_pnum in pad_set:
            pin_map[pnum] = orig_pnum
            used_pads.add(orig_pnum)
            continue
        candidates = fp_orig_to_pad.get(orig_pnum, [])
        chosen = next((c for c in candidates if c not in used_pads), candidates[0] if candidates else None)
        if chosen is not None and chosen in pad_set:
            pin_map[pnum] = chosen
            used_pads.add(chosen)
            continue
        complete = False
    return (pin_map, complete)


# ---------------------------------------------------------------------------
# V2 bundle import (shared by NATIVE_EPRO_V2 and NATIVE_EPRJ2)
# ---------------------------------------------------------------------------


def _import_v2_bundle(
    *,
    source_path: Path,
    source_format: ArchiveFormat,
    project_name: str,
    config: dict[str, Any],
    schematics_map: dict[str, Any],
    pcbs_map: dict[str, str],
    boards_map: dict[str, dict[str, str]],
    devices_meta: dict[str, Any],
    symbols_meta: dict[str, Any],
    footprints_meta: dict[str, Any],
    sheet_texts: dict[str, str],
    pcb_texts: dict[str, str],
    symbol_texts: dict[str, str],
    footprint_texts: dict[str, str],
    raw_zip_entries: dict[str, str],
    extra_project_json: dict[str, Any],
    eprj2_meta: dict[str, Any] | None = None,
) -> tuple[DMT_ProjectInfo, NativeImportReport]:
    warnings: list[NativeConversionWarning] = []

    symbol_records: dict[str, list[list[Any]]] = {
        sym_uuid: parse_v2_jsonl(text) if text.strip() else []
        for sym_uuid, text in symbol_texts.items()
    }
    footprint_records: dict[str, list[list[Any]]] = {
        fp_uuid: parse_v2_jsonl(text) if text.strip() else []
        for fp_uuid, text in footprint_texts.items()
    }

    lib_registry, lib_native_meta = import_native_library(
        devices_meta=devices_meta,
        symbols_meta=symbols_meta,
        footprints_meta=footprints_meta,
        symbol_records=symbol_records,
        footprint_records=footprint_records,
        warnings=warnings,
    )
    symbol_types = lib_native_meta.get("symbol_types", {})

    # Schematics & sheets
    used_sch_uuids: set[str] = set()
    used_sch_names: set[str] = set()
    used_page_uuids: set[str] = set()
    sch_uuid_map: dict[str, str] = {}
    sheet_uuid_map: dict[str, str] = {}
    sheets_native_meta: dict[str, dict[str, Any]] = {}
    dmt_schematics: list[DMT_Schematic] = []

    for raw_sch_uuid, raw_sch_info in schematics_map.items():
        sch_info = raw_sch_info if isinstance(raw_sch_info, dict) else {}
        san_sch_uuid = _alloc_unique_uuid(str(raw_sch_uuid), "sch", used_sch_uuids)
        sch_uuid_map[str(raw_sch_uuid)] = san_sch_uuid
        sch_name = _alloc_unique_name(
            str(sch_info.get("name") or ""),
            f"Schematic_{san_sch_uuid[:8]}",
            used_sch_names,
        )

        raw_sheets = sch_info.get("sheets")
        if not isinstance(raw_sheets, list):
            raw_sheets = []

        pages: list[DMT_SchematicPage] = []
        used_page_names: set[str] = set()
        used_sheet_nums: set[int] = set()

        for idx, raw_sheet_meta in enumerate(raw_sheets, start=1):
            sheet_meta = raw_sheet_meta if isinstance(raw_sheet_meta, dict) else {}
            raw_sheet_uuid = str(sheet_meta.get("uuid") or f"{raw_sch_uuid}_{idx}")
            san_page_uuid = _alloc_unique_uuid(raw_sheet_uuid, "pg", used_page_uuids)
            sheet_uuid_map[raw_sheet_uuid] = san_page_uuid

            raw_sheet_id = sheet_meta.get("id")
            if isinstance(raw_sheet_id, int) and not isinstance(raw_sheet_id, bool) and raw_sheet_id >= 1:
                sheet_num = raw_sheet_id
            else:
                sheet_num = idx
            while sheet_num in used_sheet_nums:
                sheet_num += 1
            used_sheet_nums.add(sheet_num)

            raw_display_title = str(sheet_meta.get("display_title") or sheet_meta.get("name") or "")
            page_name = _alloc_unique_name(raw_display_title, f"Page{sheet_num}", used_page_names)

            sheet_text = sheet_texts.get(raw_sheet_uuid, "")
            records = parse_v2_jsonl(sheet_text) if sheet_text.strip() else []
            sch_doc, sheet_meta_out = import_v2_schematic_sheet(
                records,
                doc_uuid=san_page_uuid,
                name=page_name,
                sheet_number=sheet_num,
                lib_registry=lib_registry,
                symbol_types=symbol_types,
                warnings=warnings,
            )
            sheet_meta_out["_native_sheet_uuid"] = raw_sheet_uuid
            sheet_meta_out["_native_sheet_id"] = sheet_num
            sheet_meta_out["_native_sheet_name"] = str(sheet_meta.get("name") or page_name)
            sheet_meta_out["_native_display_title"] = raw_display_title or page_name
            sheets_native_meta[san_page_uuid] = sheet_meta_out

            pages.append(
                DMT_SchematicPage(
                    uuid=san_page_uuid,
                    name=page_name,
                    sheet_number=sheet_num,
                    document_data=sch_doc.to_dict(),
                )
            )

        dmt_schematics.append(
            DMT_Schematic(
                uuid=san_sch_uuid,
                name=sch_name,
                pages=pages,
            )
        )

    # Boards & PCBs
    pcb_to_sch_san: dict[str, str] = {}
    pcb_to_board_name: dict[str, str] = {}
    for board_name, link in boards_map.items():
        raw_pcb = str(link.get("pcb") or "")
        raw_sch = str(link.get("schematic") or "")
        if raw_pcb:
            pcb_to_board_name[raw_pcb] = str(board_name)
            if raw_sch and raw_sch in sch_uuid_map:
                pcb_to_sch_san[raw_pcb] = sch_uuid_map[raw_sch]

    ordered_pcb_uuids = list(
        dict.fromkeys(
            [
                *pcbs_map.keys(),
                *pcb_texts.keys(),
            ]
        )
    )
    used_board_uuids: set[str] = set()
    used_board_names: set[str] = set()
    pcb_uuid_map: dict[str, str] = {}
    boards_native_meta: dict[str, dict[str, Any]] = {}
    dmt_boards: list[DMT_Board] = []

    for raw_pcb_uuid in ordered_pcb_uuids:
        san_brd_uuid = _alloc_unique_uuid(str(raw_pcb_uuid), "pcb", used_board_uuids)
        pcb_uuid_map[str(raw_pcb_uuid)] = san_brd_uuid
        raw_pcb_title = str(pcbs_map.get(raw_pcb_uuid) or pcb_to_board_name.get(raw_pcb_uuid) or "")
        board_name = _alloc_unique_name(raw_pcb_title, f"PCB_{san_brd_uuid[:8]}", used_board_names)

        pcb_text = pcb_texts.get(raw_pcb_uuid, "")
        records = parse_v2_jsonl(pcb_text) if pcb_text.strip() else []
        pcb_doc, pcb_meta_out = import_v2_pcb(
            records,
            doc_uuid=san_brd_uuid,
            name=board_name,
            lib_registry=lib_registry,
            warnings=warnings,
        )
        pcb_meta_out["_native_pcb_uuid"] = str(raw_pcb_uuid)
        pcb_meta_out["_native_pcb_title"] = raw_pcb_title or board_name
        pcb_meta_out["_native_board_name"] = pcb_to_board_name.get(raw_pcb_uuid, board_name)
        boards_native_meta[san_brd_uuid] = pcb_meta_out

        dmt_boards.append(
            DMT_Board(
                uuid=san_brd_uuid,
                name=board_name,
                schematic_uuid=pcb_to_sch_san.get(raw_pcb_uuid),
                document_data=pcb_doc.to_dict(),
            )
        )

    raw_proj_uuid = str(config.get("projectUuid") or extra_project_json.get("uuid") or "")
    proj_uuid = sanitize_uuid(raw_proj_uuid, prefix="proj") if raw_proj_uuid else require_uuid()
    clean_name = str(project_name or source_path.stem).strip() or "Untitled"
    description = str(config.get("description") or extra_project_json.get("description") or "")

    exported_lib = lib_registry.export_library()
    dev_count, sym_count, fp_count = _count_library_items(exported_lib)

    native_metadata: dict[str, Any] = {
        "source_format": source_format.value,
        "config": _json_safe(config),
        "project_json_extra": _json_safe(extra_project_json),
        "boards_map": _json_safe(boards_map),
        "sch_uuid_map": sch_uuid_map,
        "sheet_uuid_map": sheet_uuid_map,
        "pcb_uuid_map": pcb_uuid_map,
        "lib_native_meta": _json_safe(lib_native_meta),
        "sheets_native_meta": _json_safe(sheets_native_meta),
        "boards_native_meta": _json_safe(boards_native_meta),
        "raw_zip_entries": dict(raw_zip_entries),
        "warnings": [w.model_dump(mode="json") for w in warnings],
    }
    if eprj2_meta is not None:
        native_metadata["eprj2_meta"] = _json_safe(eprj2_meta)

    project_info = DMT_ProjectInfo(
        uuid=proj_uuid,
        name=clean_name,
        description=description,
        unit=Unit.MM,
        version="1.0",
        folders=[],
        schematics=dmt_schematics,
        boards=dmt_boards,
        libraries=exported_lib,
        native_metadata=native_metadata,
    )
    report = NativeImportReport(
        source_path=str(source_path),
        source_format=source_format,
        project_name=project_info.name,
        schematic_count=len(project_info.schematics),
        sheet_count=sum(len(s.pages) for s in project_info.schematics),
        board_count=len(project_info.boards),
        device_count=dev_count,
        symbol_count=sym_count,
        footprint_count=fp_count,
        warnings=warnings,
    )
    return (project_info, report)


# ---------------------------------------------------------------------------
# V3 stream import (shared by NATIVE_EPRO2 and NATIVE_EPRJ3)
# ---------------------------------------------------------------------------


def _import_v3_docs(
    *,
    source_path: Path,
    source_format: ArchiveFormat,
    v3_docs: Sequence[dict[str, Any]],
    project2_meta: dict[str, Any],
    default_sch_y_down: bool,
    raw_zip_entries: dict[str, str],
) -> tuple[DMT_ProjectInfo, NativeImportReport]:
    warnings: list[NativeConversionWarning] = []

    config_docs: list[dict[str, Any]] = []
    board_docs: list[dict[str, Any]] = []
    sch_docs: list[dict[str, Any]] = []
    sch_page_docs: list[dict[str, Any]] = []
    pcb_docs: list[dict[str, Any]] = []
    symbol_docs: list[dict[str, Any]] = []
    footprint_docs: list[dict[str, Any]] = []
    device_docs: list[dict[str, Any]] = []
    unmapped_v3_docs: list[dict[str, Any]] = []

    for doc in v3_docs:
        doc_head = doc.get("doc_head") if isinstance(doc.get("doc_head"), dict) else {}
        doc_type = str(doc_head.get("docType") or "").upper()
        if doc_type == "CONFIG":
            config_docs.append(doc)
        elif doc_type == "BOARD":
            board_docs.append(doc)
        elif doc_type == "SCH":
            sch_docs.append(doc)
        elif doc_type == "SCH_PAGE":
            sch_page_docs.append(doc)
        elif doc_type == "PCB":
            pcb_docs.append(doc)
        elif doc_type == "SYMBOL":
            symbol_docs.append(doc)
        elif doc_type == "FOOTPRINT":
            footprint_docs.append(doc)
        elif doc_type == "DEVICE":
            device_docs.append(doc)
        else:
            unmapped_v3_docs.append(_strip_v3_doc_for_json(doc))

    # 1. Library: SYMBOL, FOOTPRINT, DEVICE
    lib_registry = LIB_LibrariesList(include_standard_parts=False)
    sym_uuid_map: dict[str, str] = {}
    fp_uuid_map: dict[str, str] = {}
    dev_uuid_map: dict[str, str] = {}
    symbol_types: dict[str, int] = {}
    symbols_extra: dict[str, dict[str, Any]] = {}
    footprints_extra: dict[str, dict[str, Any]] = {}
    devices_extra: dict[str, dict[str, Any]] = {}

    used_sym_names: set[str] = set()
    used_sym_uuids: set[str] = set()
    for sym_doc in symbol_docs:
        y_down = _detect_v3_doc_y_down(sym_doc, default_y_down=default_sch_y_down)
        sym, sym_extra = import_v3_symbol_doc(sym_doc, y_down=y_down, warnings=warnings)
        raw_sym_uuid = str(sym_extra.get("original_uuid") or sym.uuid)
        if sym.uuid in used_sym_uuids:
            sym = sym.model_copy(update={"uuid": _alloc_unique_uuid(raw_sym_uuid, "sym", used_sym_uuids)})
        else:
            used_sym_uuids.add(sym.uuid)
        if sym.name in used_sym_names:
            orig_name = sym.name
            sym.properties.setdefault("_original_name", orig_name)
            sym_extra["original_name"] = orig_name
            sym.name = _alloc_unique_name(f"{orig_name}__{sym.uuid[:8]}", f"SYM_{sym.uuid[:8]}", used_sym_names)
            warnings.append(
                NativeConversionWarning(
                    code="SYMBOL_NAME_DISAMBIGUATED",
                    message=f"Duplicate V3 symbol name {orig_name!r} disambiguated to {sym.name!r}",
                    source=f"v3_symbol:{raw_sym_uuid}",
                )
            )
        else:
            used_sym_names.add(sym.name)
        lib_registry.register_symbol(sym, overwrite=False)
        sym_uuid_map[raw_sym_uuid] = sym.uuid
        sym_type = int(sym_extra.get("symbol_type") or 2)
        symbol_types[raw_sym_uuid] = sym_type
        symbol_types[sym.uuid] = sym_type
        symbols_extra[sym.uuid] = sym_extra

    used_fp_names: set[str] = set()
    used_fp_uuids: set[str] = set()
    for fp_doc in footprint_docs:
        fp, fp_extra = import_v3_footprint_doc(fp_doc, warnings=warnings)
        raw_fp_uuid = str(fp_extra.get("original_uuid") or fp.uuid)
        if fp.uuid in used_fp_uuids:
            fp = fp.model_copy(update={"uuid": _alloc_unique_uuid(raw_fp_uuid, "fp", used_fp_uuids)})
        else:
            used_fp_uuids.add(fp.uuid)
        if fp.name in used_fp_names:
            orig_name = fp.name
            fp_extra["original_name"] = orig_name
            fp.name = _alloc_unique_name(f"{orig_name}__{fp.uuid[:8]}", f"FP_{fp.uuid[:8]}", used_fp_names)
            warnings.append(
                NativeConversionWarning(
                    code="FOOTPRINT_NAME_DISAMBIGUATED",
                    message=f"Duplicate V3 footprint name {orig_name!r} disambiguated to {fp.name!r}",
                    source=f"v3_footprint:{raw_fp_uuid}",
                )
            )
        else:
            used_fp_names.add(fp.name)
        lib_registry.register_footprint(fp, overwrite=False)
        fp_uuid_map[raw_fp_uuid] = fp.uuid
        footprints_extra[fp.uuid] = fp_extra

    used_dev_names: set[str] = set()
    used_dev_uuids: set[str] = set()
    for idx, dev_doc in enumerate(device_docs, start=1):
        doc_head = dev_doc.get("doc_head") if isinstance(dev_doc.get("doc_head"), dict) else {}
        raw_dev_uuid = str(doc_head.get("uuid") or f"v3_dev_{idx}")
        dev_uuid = _alloc_unique_uuid(raw_dev_uuid, "dev", used_dev_uuids)
        meta_data = _get_v3_meta(dev_doc)
        attrs: dict[str, Any] = {}
        raw_attrs = meta_data.get("attributes")
        if isinstance(raw_attrs, dict):
            attrs.update({str(k): str(v) for k, v in raw_attrs.items() if v is not None})
        for rec in dev_doc.get("ordered_records", []):
            if isinstance(rec, dict) and str(rec.get("type", "")) == "ATTR":
                data = rec.get("data")
                if isinstance(data, dict) and data.get("key") is not None:
                    attrs.setdefault(str(data["key"]), str(data.get("value") or ""))

        raw_dev_name = str(meta_data.get("title") or attrs.get("Name") or f"DEV_{dev_uuid[:8]}").strip()
        dev_name = raw_dev_name or f"DEV_{dev_uuid[:8]}"
        if dev_name in used_dev_names:
            orig_name = dev_name
            attrs.setdefault("original_name", orig_name)
            dev_name = _alloc_unique_name(f"{orig_name}__{dev_uuid[:8]}", f"DEV_{dev_uuid[:8]}", used_dev_names)
            warnings.append(
                NativeConversionWarning(
                    code="DEVICE_NAME_DISAMBIGUATED",
                    message=f"Duplicate V3 device name {orig_name!r} disambiguated to {dev_name!r}",
                    source=f"v3_device:{raw_dev_uuid}",
                )
            )
        else:
            used_dev_names.add(dev_name)

        raw_sym_ref = str(attrs.get("Symbol") or "").strip()
        sym_uuid = sym_uuid_map.get(raw_sym_ref) if raw_sym_ref else None
        if sym_uuid is None:
            placeholder_uuid = _alloc_unique_uuid(raw_sym_ref or f"placeholder_{dev_uuid}", "sym", used_sym_uuids)
            placeholder_name = _alloc_unique_name(
                f"PLACEHOLDER_SYM_{placeholder_uuid[:8]}",
                f"PLACEHOLDER_SYM_{placeholder_uuid[:8]}",
                used_sym_names,
            )
            placeholder_sym = LIB_Symbol(
                uuid=placeholder_uuid,
                name=placeholder_name,
                designator_prefix=_clean_designator_prefix(attrs.get("Designator"), 2),
            )
            lib_registry.register_symbol(placeholder_sym, overwrite=False)
            symbols_extra[placeholder_uuid] = {
                "original_uuid": raw_sym_ref or placeholder_uuid,
                "original_name": placeholder_name,
                "symbol_type": 2,
                "synthetic": True,
            }
            symbol_types[placeholder_uuid] = 2
            sym_uuid = placeholder_uuid
            if raw_sym_ref:
                sym_uuid_map[raw_sym_ref] = sym_uuid
            warnings.append(
                NativeConversionWarning(
                    code="MISSING_DEVICE_SYMBOL",
                    message=f"V3 device {dev_name!r} references missing symbol {raw_sym_ref!r}; synthesized placeholder",
                    source=f"v3_device:{raw_dev_uuid}",
                )
            )

        raw_fp_ref = str(attrs.get("Footprint") or "").strip()
        fp_uuid = fp_uuid_map.get(raw_fp_ref) if raw_fp_ref else None
        if raw_fp_ref and fp_uuid is None:
            warnings.append(
                NativeConversionWarning(
                    code="MISSING_DEVICE_FOOTPRINT",
                    message=f"V3 device {dev_name!r} references missing footprint {raw_fp_ref!r}; marked virtual",
                    source=f"v3_device:{raw_dev_uuid}",
                )
            )

        sym_obj = lib_registry.get_symbol(sym_uuid)
        sym_type = symbol_types.get(sym_uuid, 2)
        convert_to_pcb = str(attrs.get("Convert to PCB", "yes")).strip().lower()
        is_virtual = (
            sym_type in _VIRTUAL_SYMBOL_TYPES
            or convert_to_pcb in ("no", "false", "0")
            or fp_uuid is None
        )
        pin_map: dict[str, str] = {}
        if not is_virtual and fp_uuid is not None:
            fp_obj = lib_registry.get_footprint(fp_uuid)
            built_map, complete = _build_device_pin_map(
                sym_obj,
                fp_obj,
                symbols_extra.get(sym_uuid, {}),
                footprints_extra.get(fp_uuid, {}),
            )
            if complete:
                pin_map = built_map
            else:
                is_virtual = True
                if built_map:
                    attrs["_native_pin_map"] = built_map
                warnings.append(
                    NativeConversionWarning(
                        code="DEVICE_PIN_MAP_INCOMPLETE",
                        message=(
                            f"V3 device {dev_name!r} symbol pins ({len(sym_obj.pins)}) could not fully map "
                            f"to footprint pads ({len(fp_obj.pads)}); imported as virtual"
                        ),
                        source=f"v3_device:{raw_dev_uuid}",
                    )
                )

        designator_prefix = _clean_designator_prefix(attrs.get("Designator"), sym_type)
        classification = _infer_classification(
            designator_prefix,
            dev_name,
            str(meta_data.get("description") or ""),
            sym_type,
        )
        device = LIB_Device(
            uuid=dev_uuid,
            name=dev_name,
            lcsc_part=str(attrs.get("Supplier Part") or "").strip() or None,
            mpn=str(attrs.get("Manufacturer Part") or "").strip() or None,
            manufacturer=str(attrs.get("Manufacturer") or "").strip() or None,
            classification=classification,
            symbol_uuid=sym_uuid,
            footprint_uuid=fp_uuid,
            is_virtual=is_virtual,
            pin_map=pin_map,
            attributes=attrs,
        )
        lib_registry.register_device(device, overwrite=False)
        dev_uuid_map[raw_dev_uuid] = dev_uuid
        devices_extra[dev_uuid] = {
            "original_uuid": raw_dev_uuid,
            "doc_head": copy.deepcopy(doc_head),
            "meta": copy.deepcopy(meta_data),
            "original_meta": {
                "uuid": raw_dev_uuid,
                "title": raw_dev_name or dev_name,
                "display_title": raw_dev_name or dev_name,
                "description": str(meta_data.get("description") or ""),
                "attributes": dict(attrs),
            },
        }

    lib_native_meta: dict[str, Any] = {
        "symbol_uuid_map": sym_uuid_map,
        "footprint_uuid_map": fp_uuid_map,
        "device_uuid_map": dev_uuid_map,
        "symbol_types": symbol_types,
        "symbols_extra": symbols_extra,
        "footprints_extra": footprints_extra,
        "devices_extra": devices_extra,
    }

    # 2. BOARD containers
    board_titles: dict[str, str] = {}
    for idx, bdoc in enumerate(board_docs, start=1):
        bhead = bdoc.get("doc_head") if isinstance(bdoc.get("doc_head"), dict) else {}
        buuid = str(bhead.get("uuid") or f"board_{idx}")
        bmeta = _get_v3_meta(bdoc)
        board_titles[buuid] = str(bmeta.get("title") or f"Board{idx}")

    # 3. SCH containers and SCH_PAGE sheets
    sch_containers: dict[str, dict[str, Any]] = {}
    sch_order: list[str] = []
    board_to_raw_sch: dict[str, str] = {}

    for idx, sdoc in enumerate(sch_docs, start=1):
        shead = sdoc.get("doc_head") if isinstance(sdoc.get("doc_head"), dict) else {}
        raw_sch_uuid = str(shead.get("uuid") or f"sch_{idx}")
        smeta = _get_v3_meta(sdoc)
        board_ref = str(smeta.get("board") or "")
        if board_ref and board_ref not in board_to_raw_sch:
            board_to_raw_sch[board_ref] = raw_sch_uuid
        sch_containers[raw_sch_uuid] = {
            "title": str(smeta.get("title") or f"Schematic{idx}"),
            "board": board_ref,
            "zIndex": smeta.get("zIndex"),
            "order": idx,
            "pages": [],
        }
        sch_order.append(raw_sch_uuid)

    for idx, pdoc in enumerate(sch_page_docs, start=1):
        pmeta = _get_v3_meta(pdoc)
        parent_sch = str(pmeta.get("schematic") or "") or "__default_sch__"
        if parent_sch not in sch_containers:
            sch_containers[parent_sch] = {
                "title": "Schematic1",
                "board": "",
                "zIndex": None,
                "order": len(sch_order) + 1,
                "pages": [],
            }
            sch_order.append(parent_sch)
        sch_containers[parent_sch]["pages"].append((idx, pmeta, pdoc))

    used_sch_uuids: set[str] = set()
    used_sch_names: set[str] = set()
    used_page_uuids: set[str] = set()
    sch_uuid_map: dict[str, str] = {}
    sheet_uuid_map: dict[str, str] = {}
    sheets_native_meta: dict[str, dict[str, Any]] = {}
    dmt_schematics: list[DMT_Schematic] = []

    for raw_sch_uuid in sch_order:
        sc = sch_containers[raw_sch_uuid]
        san_sch_uuid = _alloc_unique_uuid(raw_sch_uuid, "sch", used_sch_uuids)
        sch_uuid_map[raw_sch_uuid] = san_sch_uuid
        sch_name = _alloc_unique_name(sc["title"], f"Schematic_{san_sch_uuid[:8]}", used_sch_names)

        # Sort pages by zIndex (if numeric) then appearance order
        def _page_sort_key(item: tuple[int, dict[str, Any], dict[str, Any]]) -> tuple[int, float, int]:
            order_idx, pmeta, _ = item
            z = pmeta.get("zIndex")
            if isinstance(z, (int, float)) and not isinstance(z, bool):
                return (0, float(z), order_idx)
            return (1, 0.0, order_idx)

        sorted_pages = sorted(sc["pages"], key=_page_sort_key)
        pages: list[DMT_SchematicPage] = []
        used_page_names: set[str] = set()

        for sheet_num, (_, pmeta, pdoc) in enumerate(sorted_pages, start=1):
            phead = pdoc.get("doc_head") if isinstance(pdoc.get("doc_head"), dict) else {}
            raw_sheet_uuid = str(phead.get("uuid") or f"{raw_sch_uuid}_p{sheet_num}")
            san_page_uuid = _alloc_unique_uuid(raw_sheet_uuid, "pg", used_page_uuids)
            sheet_uuid_map[raw_sheet_uuid] = san_page_uuid

            raw_title = str(pmeta.get("title") or "")
            page_name = _alloc_unique_name(raw_title, f"Page{sheet_num}", used_page_names)
            y_down = _detect_v3_doc_y_down(pdoc, default_y_down=default_sch_y_down)

            sch_doc, sheet_meta_out = import_v3_schematic_sheet(
                pdoc,
                doc_uuid=san_page_uuid,
                name=page_name,
                sheet_number=sheet_num,
                lib_registry=lib_registry,
                y_down=y_down,
                warnings=warnings,
            )
            sheet_meta_out["_native_sheet_uuid"] = raw_sheet_uuid
            sheet_meta_out["_native_sheet_id"] = sheet_num
            sheet_meta_out["_native_sheet_name"] = raw_title or page_name
            sheet_meta_out["_native_display_title"] = raw_title or page_name
            sheets_native_meta[san_page_uuid] = sheet_meta_out

            pages.append(
                DMT_SchematicPage(
                    uuid=san_page_uuid,
                    name=page_name,
                    sheet_number=sheet_num,
                    document_data=sch_doc.to_dict(),
                )
            )

        dmt_schematics.append(
            DMT_Schematic(
                uuid=san_sch_uuid,
                name=sch_name,
                pages=pages,
            )
        )

    # 4. PCB boards
    used_board_uuids: set[str] = set()
    used_board_names: set[str] = set()
    pcb_uuid_map: dict[str, str] = {}
    boards_native_meta: dict[str, dict[str, Any]] = {}
    dmt_boards: list[DMT_Board] = []

    for idx, pdoc in enumerate(pcb_docs, start=1):
        phead = pdoc.get("doc_head") if isinstance(pdoc.get("doc_head"), dict) else {}
        pmeta = _get_v3_meta(pdoc)
        raw_pcb_uuid = str(phead.get("uuid") or f"v3_pcb_{idx}")
        raw_board_uuid = str(pmeta.get("board") or "")
        san_brd_uuid = _alloc_unique_uuid(raw_pcb_uuid, "pcb", used_board_uuids)
        pcb_uuid_map[raw_pcb_uuid] = san_brd_uuid

        raw_title = str(pmeta.get("title") or board_titles.get(raw_board_uuid) or "")
        board_name = _alloc_unique_name(raw_title, f"PCB_{san_brd_uuid[:8]}", used_board_names)

        pcb_doc, pcb_meta_out = import_v3_pcb(
            pdoc,
            doc_uuid=san_brd_uuid,
            name=board_name,
            lib_registry=lib_registry,
            warnings=warnings,
        )
        linked_raw_sch = board_to_raw_sch.get(raw_board_uuid, "")
        linked_sch_uuid = sch_uuid_map.get(linked_raw_sch) if linked_raw_sch else None

        pcb_meta_out["_native_pcb_uuid"] = raw_pcb_uuid
        pcb_meta_out["_native_board_uuid"] = raw_board_uuid
        pcb_meta_out["_native_pcb_title"] = raw_title or board_name
        pcb_meta_out["_native_board_name"] = board_titles.get(raw_board_uuid, board_name)
        boards_native_meta[san_brd_uuid] = pcb_meta_out

        dmt_boards.append(
            DMT_Board(
                uuid=san_brd_uuid,
                name=board_name,
                schematic_uuid=linked_sch_uuid,
                document_data=pcb_doc.to_dict(),
            )
        )

    clean_name = str(project2_meta.get("title") or project2_meta.get("name") or source_path.stem).strip() or "Untitled"
    description = str(project2_meta.get("description") or project2_meta.get("introduction") or "")
    raw_proj_uuid = str(project2_meta.get("uuid") or "")
    if raw_proj_uuid:
        proj_uuid = sanitize_uuid(raw_proj_uuid, prefix="proj")
    else:
        proj_seed = (
            f"v3:{clean_name}:{','.join(s.uuid for s in dmt_schematics)}:"
            f"{','.join(b.uuid for b in dmt_boards)}:{len(v3_docs)}"
        )
        proj_uuid = sanitize_uuid(proj_seed, prefix="proj")

    exported_lib = lib_registry.export_library()
    dev_count, sym_count, fp_count = _count_library_items(exported_lib)

    native_metadata: dict[str, Any] = {
        "source_format": source_format.value,
        "project2_meta": _json_safe(project2_meta),
        "v3_config_docs": [_strip_v3_doc_for_json(d) for d in config_docs],
        "v3_board_docs": [_strip_v3_doc_for_json(d) for d in board_docs],
        "v3_sch_docs": [_strip_v3_doc_for_json(d) for d in sch_docs],
        "unmapped_v3_docs": unmapped_v3_docs,
        "sch_uuid_map": sch_uuid_map,
        "sheet_uuid_map": sheet_uuid_map,
        "pcb_uuid_map": pcb_uuid_map,
        "lib_native_meta": _json_safe(lib_native_meta),
        "sheets_native_meta": _json_safe(sheets_native_meta),
        "boards_native_meta": _json_safe(boards_native_meta),
        "raw_zip_entries": dict(raw_zip_entries),
        "warnings": [w.model_dump(mode="json") for w in warnings],
    }

    project_info = DMT_ProjectInfo(
        uuid=proj_uuid,
        name=clean_name,
        description=description,
        unit=Unit.MM,
        version="1.0",
        folders=[],
        schematics=dmt_schematics,
        boards=dmt_boards,
        libraries=exported_lib,
        native_metadata=native_metadata,
    )
    report = NativeImportReport(
        source_path=str(source_path),
        source_format=source_format,
        project_name=project_info.name,
        schematic_count=len(project_info.schematics),
        sheet_count=sum(len(s.pages) for s in project_info.schematics),
        board_count=len(project_info.boards),
        device_count=dev_count,
        symbol_count=sym_count,
        footprint_count=fp_count,
        warnings=warnings,
    )
    return (project_info, report)


# ---------------------------------------------------------------------------
# Format-specific readers
# ---------------------------------------------------------------------------


def _read_native_epro_v2(target: Path) -> tuple[DMT_ProjectInfo, NativeImportReport]:
    try:
        with zipfile.ZipFile(target, "r") as zf:
            for info in zf.infolist():
                validate_zip_entry(info)

            project_json = _read_zip_json_dict(zf, "project.json")
            consumed: set[str] = {"project.json"}
            all_files = [info.filename for info in zf.infolist() if not info.is_dir()]
            file_set = set(all_files)

            config = project_json.get("config") if isinstance(project_json.get("config"), dict) else {}
            project_name = str(config.get("title") or project_json.get("name") or target.stem).strip() or target.stem
            boards_map = _normalize_boards_map(project_json.get("boards"))
            schematics_map: dict[str, Any] = (
                copy.deepcopy(project_json["schematics"])
                if isinstance(project_json.get("schematics"), dict)
                else {}
            )
            pcbs_map: dict[str, str] = (
                {str(k): str(v) for k, v in project_json["pcbs"].items()}
                if isinstance(project_json.get("pcbs"), dict)
                else {}
            )
            devices_meta = (
                copy.deepcopy(project_json["devices"])
                if isinstance(project_json.get("devices"), dict)
                else {}
            )
            symbols_meta = (
                copy.deepcopy(project_json["symbols"])
                if isinstance(project_json.get("symbols"), dict)
                else {}
            )
            footprints_meta = (
                copy.deepcopy(project_json["footprints"])
                if isinstance(project_json.get("footprints"), dict)
                else {}
            )

            symbol_texts: dict[str, str] = {}
            footprint_texts: dict[str, str] = {}
            sheet_texts: dict[str, str] = {}
            pcb_texts: dict[str, str] = {}

            for fname in all_files:
                if fname.startswith("SYMBOL/") and fname.endswith(".esym"):
                    sym_uuid = PurePosixPath(fname).stem
                    symbol_texts[sym_uuid] = _read_zip_text(zf, fname)
                    consumed.add(fname)
                elif fname.startswith("FOOTPRINT/") and fname.endswith(".efoo"):
                    fp_uuid = PurePosixPath(fname).stem
                    footprint_texts[fp_uuid] = _read_zip_text(zf, fname)
                    consumed.add(fname)
                elif fname.startswith("PCB/") and fname.endswith(".epcb"):
                    pcb_uuid = PurePosixPath(fname).stem
                    pcb_texts[pcb_uuid] = _read_zip_text(zf, fname)
                    consumed.add(fname)
                    if pcb_uuid not in pcbs_map:
                        pcbs_map[pcb_uuid] = f"PCB_{pcb_uuid[:8]}"

            # Map declared sheets to SHEET/<sch_uuid>/<sheet_id>.esch (or <sheet_uuid>.esch)
            for raw_sch_uuid, raw_sch_info in schematics_map.items():
                if not isinstance(raw_sch_info, dict):
                    continue
                sheets = raw_sch_info.get("sheets")
                if not isinstance(sheets, list):
                    continue
                for idx, sheet_meta in enumerate(sheets, start=1):
                    if not isinstance(sheet_meta, dict):
                        continue
                    raw_sheet_uuid = str(sheet_meta.get("uuid") or f"{raw_sch_uuid}_{idx}")
                    raw_sheet_id = sheet_meta.get("id")
                    candidates: list[str] = []
                    if raw_sheet_id is not None:
                        candidates.append(f"SHEET/{raw_sch_uuid}/{raw_sheet_id}.esch")
                    candidates.append(f"SHEET/{raw_sch_uuid}/{raw_sheet_uuid}.esch")
                    for cand in candidates:
                        if cand in file_set:
                            sheet_texts[raw_sheet_uuid] = _read_zip_text(zf, cand)
                            consumed.add(cand)
                            break

            # Discover any unreferenced SHEET/<sch_uuid>/<stem>.esch files
            for fname in all_files:
                if fname in consumed:
                    continue
                if fname.startswith("SHEET/") and fname.endswith(".esch"):
                    parts = PurePosixPath(fname).parts
                    if len(parts) >= 3:
                        raw_sch_uuid = parts[1]
                        stem = PurePosixPath(fname).stem
                        sch_entry = schematics_map.setdefault(
                            raw_sch_uuid,
                            {"name": f"Schematic_{raw_sch_uuid[:8]}", "sheets": []},
                        )
                        sheet_list = sch_entry.setdefault("sheets", [])
                        sheet_id = int(stem) if stem.isdigit() and int(stem) >= 1 else len(sheet_list) + 1
                        sheet_uuid = f"{raw_sch_uuid}_{stem}"
                        sheet_list.append(
                            {
                                "uuid": sheet_uuid,
                                "id": sheet_id,
                                "name": f"P{sheet_id}",
                                "display_title": f"P{sheet_id}",
                            }
                        )
                        sheet_texts[sheet_uuid] = _read_zip_text(zf, fname)
                        consumed.add(fname)

            # Preserve all unconsumed ZIP entries (BLOB/, FONT/, POUR/, PANEL/, INSTANCE/, IMAGE/, etc.)
            raw_zip_entries: dict[str, str] = {}
            for fname in all_files:
                if fname in consumed:
                    continue
                raw_zip_entries[fname] = base64.b64encode(zf.read(fname)).decode("ascii")

            known_top_keys = {
                "config",
                "boards",
                "schematics",
                "pcbs",
                "devices",
                "symbols",
                "footprints",
            }
            extra_project_json = {
                k: copy.deepcopy(v) for k, v in project_json.items() if k not in known_top_keys
            }
    except zipfile.BadZipFile as exc:
        raise ValidationError(f"Invalid native V2 .epro ZIP archive: {exc}") from exc

    return _import_v2_bundle(
        source_path=target,
        source_format=ArchiveFormat.NATIVE_EPRO_V2,
        project_name=project_name,
        config=config,
        schematics_map=schematics_map,
        pcbs_map=pcbs_map,
        boards_map=boards_map,
        devices_meta=devices_meta,
        symbols_meta=symbols_meta,
        footprints_meta=footprints_meta,
        sheet_texts=sheet_texts,
        pcb_texts=pcb_texts,
        symbol_texts=symbol_texts,
        footprint_texts=footprint_texts,
        raw_zip_entries=raw_zip_entries,
        extra_project_json=extra_project_json,
    )


def _read_native_eprj2(target: Path) -> tuple[DMT_ProjectInfo, NativeImportReport]:
    bundle = read_eprj2_sqlite(target)
    raw_meta = bundle.get("raw_meta") if isinstance(bundle.get("raw_meta"), dict) else {}

    # Convert .eprj2 auxiliary tables (panels, coppers, resources) into V2 raw_zip_entries
    # without duplicating large blobs inside eprj2_meta.
    raw_zip_entries: dict[str, str] = {}
    panel_texts = raw_meta.get("panel_texts") if isinstance(raw_meta.get("panel_texts"), dict) else {}
    for pid, ptext in panel_texts.items():
        pid_str = str(pid)
        if _SAFE_SEGMENT_RE.fullmatch(pid_str):
            raw_zip_entries[f"PANEL/{pid_str}.epan"] = base64.b64encode(
                str(ptext).encode("utf-8")
            ).decode("ascii")

    coppers = raw_meta.get("coppers") if isinstance(raw_meta.get("coppers"), dict) else {}
    for cpath, ctext in coppers.items():
        cpath_str = str(cpath)
        if _SAFE_SEGMENT_RE.fullmatch(cpath_str):
            suffix = "" if cpath_str.endswith(".ecop") else ".ecop"
            raw_zip_entries[f"POUR/{cpath_str}{suffix}"] = base64.b64encode(
                str(ctext).encode("utf-8")
            ).decode("ascii")

    resources = raw_meta.get("resources") if isinstance(raw_meta.get("resources"), dict) else {}
    for rhash, rinfo in resources.items():
        rhash_str = str(rhash)
        if isinstance(rinfo, dict) and _SAFE_SEGMENT_RE.fullmatch(rhash_str):
            data_str = str(rinfo.get("dataStr") or "")
            raw_zip_entries[f"BLOB/{rhash_str}.eblob"] = base64.b64encode(
                data_str.encode("utf-8")
            ).decode("ascii")

    extra_project_json: dict[str, Any] = {}
    panels = raw_meta.get("panels")
    if isinstance(panels, dict) and panels:
        extra_project_json["panels"] = copy.deepcopy(panels)

    lightweight_eprj2_meta = {
        k: v
        for k, v in raw_meta.items()
        if k not in ("panel_texts", "coppers", "resources")
    }

    return _import_v2_bundle(
        source_path=target,
        source_format=ArchiveFormat.NATIVE_EPRJ2,
        project_name=str(bundle.get("project_name") or target.stem),
        config=bundle.get("config") if isinstance(bundle.get("config"), dict) else {},
        schematics_map=bundle.get("schematics") if isinstance(bundle.get("schematics"), dict) else {},
        pcbs_map=bundle.get("pcbs") if isinstance(bundle.get("pcbs"), dict) else {},
        boards_map=bundle.get("boards") if isinstance(bundle.get("boards"), dict) else {},
        devices_meta=bundle.get("devices") if isinstance(bundle.get("devices"), dict) else {},
        symbols_meta=bundle.get("symbols") if isinstance(bundle.get("symbols"), dict) else {},
        footprints_meta=bundle.get("footprints") if isinstance(bundle.get("footprints"), dict) else {},
        sheet_texts=bundle.get("sheet_texts") if isinstance(bundle.get("sheet_texts"), dict) else {},
        pcb_texts=bundle.get("pcb_texts") if isinstance(bundle.get("pcb_texts"), dict) else {},
        symbol_texts=bundle.get("symbol_texts") if isinstance(bundle.get("symbol_texts"), dict) else {},
        footprint_texts=bundle.get("footprint_texts") if isinstance(bundle.get("footprint_texts"), dict) else {},
        raw_zip_entries=raw_zip_entries,
        extra_project_json=extra_project_json,
        eprj2_meta=lightweight_eprj2_meta,
    )


def _read_native_epro2(target: Path) -> tuple[DMT_ProjectInfo, NativeImportReport]:
    try:
        with zipfile.ZipFile(target, "r") as zf:
            for info in zf.infolist():
                validate_zip_entry(info)

            project2_meta = _read_zip_json_dict(zf, "project2.json")
            consumed: set[str] = {"project2.json"}
            all_files = [info.filename for info in zf.infolist() if not info.is_dir()]
            epru_files = sorted(name for name in all_files if name.endswith(".epru"))
            if not epru_files:
                raise ValidationError(
                    f"Native V3 .epro2 archive missing .epru stream payload: {target}",
                    details={"path": str(target)},
                )

            v3_docs: list[dict[str, Any]] = []
            for epru_name in epru_files:
                stream_text = _read_zip_text(zf, epru_name)
                v3_docs.extend(parse_v3_stream(stream_text))
                consumed.add(epru_name)

            raw_zip_entries: dict[str, str] = {}
            for fname in all_files:
                if fname in consumed:
                    continue
                raw_zip_entries[fname] = base64.b64encode(zf.read(fname)).decode("ascii")
    except zipfile.BadZipFile as exc:
        raise ValidationError(f"Invalid native V3 .epro2 ZIP archive: {exc}") from exc

    return _import_v3_docs(
        source_path=target,
        source_format=ArchiveFormat.NATIVE_EPRO2,
        v3_docs=v3_docs,
        project2_meta=project2_meta,
        default_sch_y_down=True,
        raw_zip_entries=raw_zip_entries,
    )


def _read_native_eprj3(target: Path) -> tuple[DMT_ProjectInfo, NativeImportReport]:
    resolved_root = target.resolve()
    manifest_files = sorted(p for p in resolved_root.glob("*.eprj3") if p.is_file())
    if not manifest_files:
        raise ValidationError(
            f"Directory does not contain a .eprj3 manifest file: {resolved_root}",
            details={"path": str(resolved_root)},
        )

    project2_meta: dict[str, Any] = {}
    v3_docs: list[dict[str, Any]] = []
    raw_zip_entries: dict[str, str] = {}

    def _check_safe_member(member: Path) -> None:
        if member.is_symlink():
            raise SecurityError(f"Symlink prohibited inside .eprj3 project directory: {member}")
        try:
            member.resolve().relative_to(resolved_root)
        except ValueError as exc:
            raise SecurityError(f"Path escapes .eprj3 project root: {member}") from exc

    # Parse primary manifest(s)
    manifest_paths = set(manifest_files)
    for mpath in manifest_files:
        _check_safe_member(mpath)
        text = mpath.read_text(encoding="utf-8")
        first_non_empty = next((ln.lstrip("\ufeff").strip() for ln in text.splitlines() if ln.strip()), "")
        if "||" in first_non_empty:
            v3_docs.extend(parse_v3_stream(text))
        elif first_non_empty:
            try:
                parsed = json.loads(text.lstrip("\ufeff"), parse_constant=_reject_json_constant)
            except json.JSONDecodeError as exc:
                raise ValidationError(f"Malformed .eprj3 manifest {mpath.name}: {exc}") from exc
            if isinstance(parsed, dict):
                project2_meta.update(parsed)
        project2_meta.setdefault("title", mpath.stem)

    # Walk unpacked directory deterministically
    for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        dir_obj = Path(dirpath)
        # Skip VCS hidden directories (e.g. .git), check remaining directories for symlinks
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname.startswith("."):
                continue
            dpath = dir_obj / dname
            if dpath.is_symlink():
                raise SecurityError(f"Symlink directory prohibited inside .eprj3 project: {dpath}")
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = dir_obj / fname
            if fpath in manifest_paths:
                continue
            _check_safe_member(fpath)
            rel_posix = fpath.relative_to(resolved_root).as_posix()
            suffix = fpath.suffix.lower()

            if suffix in _EPRJ3_STREAM_SUFFIXES:
                text = fpath.read_text(encoding="utf-8")
                if text.strip():
                    v3_docs.extend(parse_v3_stream(text))
            elif fname.lower() in ("project2.json", "project.json"):
                text = fpath.read_text(encoding="utf-8")
                if text.strip():
                    try:
                        parsed = json.loads(text.lstrip("\ufeff"), parse_constant=_reject_json_constant)
                    except json.JSONDecodeError as exc:
                        raise ValidationError(f"Malformed JSON in {rel_posix}: {exc}") from exc
                    if isinstance(parsed, dict):
                        for k, v in parsed.items():
                            project2_meta.setdefault(k, v)
            else:
                raw_zip_entries[rel_posix] = base64.b64encode(fpath.read_bytes()).decode("ascii")

    project2_meta.setdefault("title", resolved_root.name)

    return _import_v3_docs(
        source_path=resolved_root,
        source_format=ArchiveFormat.NATIVE_EPRJ3,
        v3_docs=v3_docs,
        project2_meta=project2_meta,
        default_sch_y_down=False,
        raw_zip_entries=raw_zip_entries,
    )


# ---------------------------------------------------------------------------
# Public API: read_native_project, write_native_project, convert_project, inspect_archive
# ---------------------------------------------------------------------------


def read_native_project(path: str | Path) -> tuple[DMT_ProjectInfo, NativeImportReport]:
    """Auto-detect and read a native EasyEDA Pro project (.epro V2, .epro2, .eprj2, .eprj3)."""
    target = _validate_path_arg(path, "path")
    fmt = detect_archive_format(target)
    if fmt == ArchiveFormat.JLCEDA_EPRO:
        raise ValidationError(
            f"Archive {target} is a jlceda .epro project, not a native EasyEDA Pro format. "
            "Use DMT_Project.open_project() to open both jlceda and native archives.",
            code="NOT_NATIVE_ARCHIVE",
            details={"path": str(target), "format": fmt.value},
        )
    if fmt == ArchiveFormat.NATIVE_EPRO_V2:
        return _read_native_epro_v2(target)
    if fmt == ArchiveFormat.NATIVE_EPRJ2:
        return _read_native_eprj2(target)
    if fmt == ArchiveFormat.NATIVE_EPRO2:
        return _read_native_epro2(target)
    if fmt == ArchiveFormat.NATIVE_EPRJ3:
        return _read_native_eprj3(target)
    raise ValidationError(f"Unsupported archive format: {fmt!r}")


def _write_native_epro_v2(
    project_info: DMT_ProjectInfo,
    target: Path,
    *,
    overwrite: bool,
) -> NativeExportReport:
    warnings: list[NativeConversionWarning] = []
    lib_registry = _hydrate_library_registry(project_info.libraries)

    native_meta = project_info.native_metadata if isinstance(project_info.native_metadata, dict) else {}
    lib_native_meta = (
        native_meta.get("lib_native_meta") if isinstance(native_meta.get("lib_native_meta"), dict) else None
    )
    sheets_native_meta = (
        native_meta.get("sheets_native_meta") if isinstance(native_meta.get("sheets_native_meta"), dict) else {}
    )
    boards_native_meta = (
        native_meta.get("boards_native_meta") if isinstance(native_meta.get("boards_native_meta"), dict) else {}
    )
    raw_zip_entries = (
        native_meta.get("raw_zip_entries") if isinstance(native_meta.get("raw_zip_entries"), dict) else {}
    )

    sch_rev_map = {
        str(v): str(k)
        for k, v in (native_meta.get("sch_uuid_map") or {}).items()
        if isinstance(native_meta.get("sch_uuid_map"), dict)
    }
    sheet_rev_map = {
        str(v): str(k)
        for k, v in (native_meta.get("sheet_uuid_map") or {}).items()
        if isinstance(native_meta.get("sheet_uuid_map"), dict)
    }
    pcb_rev_map = {
        str(v): str(k)
        for k, v in (native_meta.get("pcb_uuid_map") or {}).items()
        if isinstance(native_meta.get("pcb_uuid_map"), dict)
    }

    entries: list[tuple[str, bytes]] = []
    written_names: set[str] = set()

    def _add_entry(name: str, payload: bytes) -> None:
        safe = _validate_safe_entry_name(name)
        entries.append((safe, payload))
        written_names.add(safe)

    # 1. Library (.esym / .efoo + project.json sections)
    lib_out = export_v2_library(lib_registry, lib_native_meta=lib_native_meta)
    for sym_uuid, recs in lib_out["symbol_records"].items():
        _add_entry(f"SYMBOL/{sym_uuid}.esym", serialize_v2_jsonl(recs).encode("utf-8"))
    for fp_uuid, recs in lib_out["footprint_records"].items():
        _add_entry(f"FOOTPRINT/{fp_uuid}.efoo", serialize_v2_jsonl(recs).encode("utf-8"))

    # 2. Schematics & sheets
    schematics_json: dict[str, dict[str, Any]] = {}
    sch_san_to_out: dict[str, str] = {}
    for sch in project_info.schematics:
        out_sch_uuid = sch_rev_map.get(sch.uuid, sch.uuid)
        sch_san_to_out[sch.uuid] = out_sch_uuid
        sheets_list: list[dict[str, Any]] = []
        used_sheet_ids: set[int] = set()
        for page in sch.pages:
            smeta = (
                sheets_native_meta.get(page.uuid)
                if isinstance(sheets_native_meta.get(page.uuid), dict)
                else None
            )
            out_sheet_uuid = str(
                (smeta or {}).get("_native_sheet_uuid")
                or sheet_rev_map.get(page.uuid)
                or page.uuid
            )
            raw_sid = (smeta or {}).get("_native_sheet_id")
            sheet_id = (
                raw_sid
                if isinstance(raw_sid, int) and not isinstance(raw_sid, bool) and raw_sid >= 1
                else page.sheet_number
            )
            while sheet_id in used_sheet_ids:
                sheet_id += 1
            used_sheet_ids.add(sheet_id)

            if page.document_data:
                sch_doc = SCH_Document.from_dict(page.document_data)
            else:
                sch_doc = SCH_Document(
                    doc_uuid=page.uuid,
                    name=page.name,
                    sheet_number=page.sheet_number,
                )
            recs = export_v2_schematic_sheet(
                sch_doc,
                lib_registry=lib_registry,
                sheet_native_meta=smeta,
                warnings=warnings,
            )
            _add_entry(
                f"SHEET/{out_sch_uuid}/{sheet_id}.esch",
                serialize_v2_jsonl(recs).encode("utf-8"),
            )
            sheets_list.append(
                {
                    "uuid": out_sheet_uuid,
                    "id": sheet_id,
                    "name": str((smeta or {}).get("_native_sheet_name") or page.name),
                    "display_title": page.name,
                }
            )
        schematics_json[out_sch_uuid] = {
            "name": sch.name,
            "sheets": sheets_list,
        }

    # 3. Boards & PCBs
    pcbs_json: dict[str, str] = {}
    boards_json: dict[str, dict[str, str]] = {}
    used_board_keys: set[str] = set()
    for brd in project_info.boards:
        bmeta = (
            boards_native_meta.get(brd.uuid)
            if isinstance(boards_native_meta.get(brd.uuid), dict)
            else None
        )
        out_pcb_uuid = str(
            (bmeta or {}).get("_native_pcb_uuid")
            or pcb_rev_map.get(brd.uuid)
            or brd.uuid
        )
        if brd.document_data:
            pcb_doc = PCB_Document.from_dict(brd.document_data)
        else:
            pcb_doc = PCB_Document(doc_uuid=brd.uuid, name=brd.name)
        recs = export_v2_pcb(
            pcb_doc,
            lib_registry=lib_registry,
            pcb_native_meta=bmeta,
            warnings=warnings,
        )
        _add_entry(f"PCB/{out_pcb_uuid}.epcb", serialize_v2_jsonl(recs).encode("utf-8"))
        pcbs_json[out_pcb_uuid] = brd.name

        board_key = _alloc_unique_name(
            str((bmeta or {}).get("_native_board_name") or brd.name),
            brd.name,
            used_board_keys,
        )
        linked_sch = (
            sch_san_to_out.get(brd.schematic_uuid, brd.schematic_uuid)
            if brd.schematic_uuid
            else ""
        )
        boards_json[board_key] = {
            "schematic": linked_sch,
            "pcb": out_pcb_uuid,
        }

    # 4. project.json
    saved_cfg = copy.deepcopy(native_meta.get("config")) if isinstance(native_meta.get("config"), dict) else {}
    config_out: dict[str, Any] = {
        **saved_cfg,
        "title": project_info.name,
        "cbbProject": bool(saved_cfg.get("cbbProject", False)),
        "editorVersion": str(saved_cfg.get("editorVersion") or "2.2.0"),
    }
    if project_info.description:
        config_out["description"] = project_info.description

    extra_pj = (
        copy.deepcopy(native_meta.get("project_json_extra"))
        if isinstance(native_meta.get("project_json_extra"), dict)
        else {}
    )
    if not config_out.get("projectUuid") and not extra_pj.get("uuid"):
        config_out["projectUuid"] = project_info.uuid
    project_json: dict[str, Any] = {
        **extra_pj,
        "config": config_out,
        "boards": boards_json,
        "schematics": schematics_json,
        "pcbs": pcbs_json,
        "devices": lib_out["devices"],
        "symbols": lib_out["symbols"],
        "footprints": lib_out["footprints"],
    }
    project_json.setdefault("panels", {})
    project_json.setdefault("pcbData", {})

    # Prepend project.json as first ZIP entry
    final_entries: list[tuple[str, bytes]] = [
        ("project.json", _dump_json_bytes(project_json, "project.json")),
        *entries,
    ]
    written_names.add("project.json")

    # 5. Restore preserved raw_zip_entries (BLOB/, FONT/, POUR/, PANEL/, INSTANCE/, IMAGE/, etc.)
    for entry_name, b64_data in raw_zip_entries.items():
        if not isinstance(entry_name, str) or entry_name in written_names:
            continue
        if not isinstance(b64_data, str):
            continue
        safe_name = _validate_safe_entry_name(entry_name)
        try:
            raw_bytes = base64.b64decode(b64_data.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError) as exc:
            warnings.append(
                NativeConversionWarning(
                    code="INVALID_RAW_ZIP_ENTRY",
                    message=f"Skipped corrupt base64 raw_zip_entry {entry_name!r}: {exc}",
                    source=entry_name,
                )
            )
            continue
        final_entries.append((safe_name, raw_bytes))
        written_names.add(safe_name)

    _atomic_write_zip(target, final_entries, overwrite=overwrite)
    return NativeExportReport(
        output_path=str(target),
        target_format=ArchiveFormat.NATIVE_EPRO_V2,
        project_name=project_info.name,
        entries_written=[name for name, _ in final_entries],
        warnings=warnings,
    )


_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_V3_DEFAULT_EDITOR_VERSION = "4.1.128"


def _normalize_v3_hex32(raw_id: str) -> str:
    """Return a 32-char lowercase hex UUID deterministically for V3 DOCHEADs."""
    text = str(raw_id or "").strip()
    lower = text.lower()
    if _HEX32_RE.fullmatch(lower):
        return lower
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _rewrite_v3_doc_uuids(v3_docs: list[dict[str, Any]], editor_version: str) -> None:
    """Normalize non-CONFIG/non-FONT V3 doc UUIDs and references to 32-hex and stamp editVersion."""
    uuid_map: dict[str, str] = {}
    used_hex: set[str] = set()
    for doc in v3_docs:
        head = doc.get("doc_head")
        if not isinstance(head, dict):
            continue
        head.setdefault("editVersion", editor_version)
        dt = str(head.get("docType") or "")
        if dt in ("CONFIG", "FONT"):
            continue
        raw_uuid = str(head.get("uuid") or "")
        if not raw_uuid:
            continue
        if raw_uuid in uuid_map:
            head["uuid"] = uuid_map[raw_uuid]
            continue
        candidate = _normalize_v3_hex32(raw_uuid)
        salt = 2
        while candidate in used_hex:
            candidate = hashlib.md5(f"{raw_uuid}:{salt}".encode("utf-8")).hexdigest()
            salt += 1
        used_hex.add(candidate)
        uuid_map[raw_uuid] = candidate
        head["uuid"] = candidate

    if not uuid_map:
        return

    ref_keys = ("defaultSheet", "board", "schematic", "Symbol", "Footprint", "Device")
    for doc in v3_docs:
        head = doc.get("doc_head")
        dt = str(head.get("docType") or "") if isinstance(head, dict) else ""
        for rec in doc.get("ordered_records", []):
            if not isinstance(rec, dict):
                continue
            data = rec.get("data")
            if not isinstance(data, dict):
                continue
            rec_type = rec.get("type")
            if rec_type == "META":
                for key in ref_keys:
                    val = data.get(key)
                    if isinstance(val, str) and val in uuid_map:
                        data[key] = uuid_map[val]
                attrs = data.get("attributes")
                if isinstance(attrs, dict):
                    for key in ("Symbol", "Footprint", "Device"):
                        val = attrs.get(key)
                        if isinstance(val, str) and val in uuid_map:
                            attrs[key] = uuid_map[val]
            elif rec_type == "ATTR" and dt in ("SCH_PAGE", "PCB"):
                key = data.get("key")
                val = data.get("value")
                if key in ("Symbol", "Footprint", "Device") and isinstance(val, str) and val in uuid_map:
                    data["value"] = uuid_map[val]


def _write_native_epro2(
    project_info: DMT_ProjectInfo,
    target: Path,
    *,
    overwrite: bool,
) -> NativeExportReport:
    warnings: list[NativeConversionWarning] = []
    lib_registry = _hydrate_library_registry(project_info.libraries)

    native_meta = project_info.native_metadata if isinstance(project_info.native_metadata, dict) else {}
    lib_native_meta = (
        native_meta.get("lib_native_meta") if isinstance(native_meta.get("lib_native_meta"), dict) else {}
    )
    symbols_extra = (
        lib_native_meta.get("symbols_extra") if isinstance(lib_native_meta.get("symbols_extra"), dict) else {}
    )
    footprints_extra = (
        lib_native_meta.get("footprints_extra") if isinstance(lib_native_meta.get("footprints_extra"), dict) else {}
    )
    devices_extra = (
        lib_native_meta.get("devices_extra") if isinstance(lib_native_meta.get("devices_extra"), dict) else {}
    )
    sheets_native_meta = (
        native_meta.get("sheets_native_meta") if isinstance(native_meta.get("sheets_native_meta"), dict) else {}
    )
    boards_native_meta = (
        native_meta.get("boards_native_meta") if isinstance(native_meta.get("boards_native_meta"), dict) else {}
    )
    raw_zip_entries = (
        native_meta.get("raw_zip_entries") if isinstance(native_meta.get("raw_zip_entries"), dict) else {}
    )

    sch_rev_map = {
        str(v): str(k)
        for k, v in (native_meta.get("sch_uuid_map") or {}).items()
        if isinstance(native_meta.get("sch_uuid_map"), dict)
    }
    sheet_rev_map = {
        str(v): str(k)
        for k, v in (native_meta.get("sheet_uuid_map") or {}).items()
        if isinstance(native_meta.get("sheet_uuid_map"), dict)
    }
    pcb_rev_map = {
        str(v): str(k)
        for k, v in (native_meta.get("pcb_uuid_map") or {}).items()
        if isinstance(native_meta.get("pcb_uuid_map"), dict)
    }

    # Precompute sheet output UUIDs and board container UUIDs
    first_sheet_out_uuid = ""
    sch_san_to_out: dict[str, str] = {}
    for sch in project_info.schematics:
        sch_san_to_out[sch.uuid] = sch_rev_map.get(sch.uuid, sch.uuid)
        for page in sch.pages:
            if not first_sheet_out_uuid:
                smeta = (
                    sheets_native_meta.get(page.uuid)
                    if isinstance(sheets_native_meta.get(page.uuid), dict)
                    else None
                )
                first_sheet_out_uuid = str(
                    (smeta or {}).get("_native_sheet_uuid")
                    or sheet_rev_map.get(page.uuid)
                    or page.uuid
                )

    v3_docs: list[dict[str, Any]] = []

    # 1. CONFIG document
    saved_configs = native_meta.get("v3_config_docs")
    if isinstance(saved_configs, list) and saved_configs and isinstance(saved_configs[0], dict):
        cfg_doc = copy.deepcopy(saved_configs[0])
        updated_meta = False
        for rec in cfg_doc.get("ordered_records", []):
            if isinstance(rec, dict) and rec.get("type") == "META" and isinstance(rec.get("data"), dict):
                rec["data"]["defaultSheet"] = first_sheet_out_uuid
                updated_meta = True
                break
        if not updated_meta:
            cfg_doc.setdefault("ordered_records", []).append(
                {"type": "META", "id": "META", "ticket": 2, "data": {"defaultSheet": first_sheet_out_uuid}}
            )
        v3_docs.append(cfg_doc)
    else:
        v3_docs.append(
            {
                "doc_head": {
                    "docType": "CONFIG",
                    "uuid": "CONFIG",
                    "client": _DEFAULT_V3_CLIENT,
                    "updateTime": 0,
                    "version": "1",
                },
                "ordered_records": [
                    {
                        "type": "META",
                        "id": "META",
                        "ticket": 2,
                        "data": {"defaultSheet": first_sheet_out_uuid},
                    }
                ],
            }
        )

    # 2. BOARD containers linking schematics and PCBs
    board_container_by_brd_uuid: dict[str, str] = {}
    board_container_by_sch_uuid: dict[str, str] = {}
    board_container_defs: list[tuple[str, str]] = []
    used_board_containers: set[str] = set()

    for idx, brd in enumerate(project_info.boards, start=1):
        bmeta = (
            boards_native_meta.get(brd.uuid)
            if isinstance(boards_native_meta.get(brd.uuid), dict)
            else None
        )
        raw_board_id = str((bmeta or {}).get("_native_board_uuid") or f"brd_{brd.uuid}")
        b_container_uuid = _alloc_unique_uuid(raw_board_id, "brd", used_board_containers)
        board_container_by_brd_uuid[brd.uuid] = b_container_uuid
        b_title = str((bmeta or {}).get("_native_board_name") or brd.name or f"Board{idx}")
        board_container_defs.append((b_container_uuid, b_title))
        if brd.schematic_uuid and brd.schematic_uuid not in board_container_by_sch_uuid:
            board_container_by_sch_uuid[brd.schematic_uuid] = b_container_uuid

    for idx, sch in enumerate(project_info.schematics, start=1):
        if sch.uuid not in board_container_by_sch_uuid:
            b_container_uuid = _alloc_unique_uuid(f"brd_sch_{sch.uuid}", "brd", used_board_containers)
            board_container_by_sch_uuid[sch.uuid] = b_container_uuid
            board_container_defs.append((b_container_uuid, f"Board_{sch.name or idx}"))

    for z_idx, (b_container_uuid, b_title) in enumerate(board_container_defs, start=1):
        v3_docs.append(
            {
                "doc_head": {
                    "docType": "BOARD",
                    "uuid": b_container_uuid,
                    "client": _DEFAULT_V3_CLIENT,
                    "updateTime": 0,
                    "version": "1",
                },
                "ordered_records": [
                    {
                        "type": "META",
                        "id": "META",
                        "ticket": 2,
                        "data": {"title": b_title, "zIndex": z_idx},
                    }
                ],
            }
        )

    # 3. SCH + SCH_PAGE (Y-DOWN for .epro2)
    for sch in project_info.schematics:
        out_sch_uuid = sch_san_to_out[sch.uuid]
        v3_docs.append(
            {
                "doc_head": {
                    "docType": "SCH",
                    "uuid": out_sch_uuid,
                    "client": _DEFAULT_V3_CLIENT,
                    "updateTime": 0,
                    "version": "1",
                },
                "ordered_records": [
                    {
                        "type": "META",
                        "id": "META",
                        "ticket": 2,
                        "data": {
                            "board": board_container_by_sch_uuid[sch.uuid],
                            "title": sch.name,
                            "source": "",
                            "zIndex": None,
                        },
                    }
                ],
            }
        )
        for page in sch.pages:
            smeta = (
                sheets_native_meta.get(page.uuid)
                if isinstance(sheets_native_meta.get(page.uuid), dict)
                else None
            )
            out_sheet_uuid = str(
                (smeta or {}).get("_native_sheet_uuid")
                or sheet_rev_map.get(page.uuid)
                or page.uuid
            )
            if page.document_data:
                sch_doc = SCH_Document.from_dict(page.document_data)
            else:
                sch_doc = SCH_Document(
                    doc_uuid=page.uuid,
                    name=page.name,
                    sheet_number=page.sheet_number,
                )
            v3_docs.append(
                export_v3_schematic_sheet(
                    sch_doc,
                    sheet_uuid=out_sheet_uuid,
                    sch_uuid=out_sch_uuid,
                    y_down=True,
                    lib_registry=lib_registry,
                    sheet_native_meta=smeta,
                )
            )

    # 4. PCB documents
    for brd in project_info.boards:
        bmeta = (
            boards_native_meta.get(brd.uuid)
            if isinstance(boards_native_meta.get(brd.uuid), dict)
            else None
        )
        out_pcb_uuid = str(
            (bmeta or {}).get("_native_pcb_uuid")
            or pcb_rev_map.get(brd.uuid)
            or brd.uuid
        )
        if brd.document_data:
            pcb_doc = PCB_Document.from_dict(brd.document_data)
        else:
            pcb_doc = PCB_Document(doc_uuid=brd.uuid, name=brd.name)
        v3_docs.append(
            export_v3_pcb(
                pcb_doc,
                pcb_uuid=out_pcb_uuid,
                board_uuid=board_container_by_brd_uuid[brd.uuid],
                lib_registry=lib_registry,
                pcb_native_meta=bmeta,
            )
        )

    # 5. Library documents: SYMBOL (Y-DOWN), FOOTPRINT, DEVICE
    exported_lib = lib_registry.export_library()
    sym_out_uuid_map: dict[str, str] = {}
    fp_out_uuid_map: dict[str, str] = {}

    for sym_dict in exported_lib.get("symbols", []):
        sym = LIB_Symbol.model_validate(sym_dict)
        extra = symbols_extra.get(sym.uuid, {})
        if isinstance(extra, dict) and extra.get("synthetic"):
            continue
        sym_doc = export_v3_symbol_doc(sym, y_down=True, raw_extra=extra if isinstance(extra, dict) else None)
        sym_out_uuid_map[sym.uuid] = str(sym_doc["doc_head"]["uuid"])
        v3_docs.append(sym_doc)

    for fp_dict in exported_lib.get("footprints", []):
        fp = LIB_Footprint.model_validate(fp_dict)
        extra = footprints_extra.get(fp.uuid, {})
        fp_doc = export_v3_footprint_doc(fp, raw_extra=extra if isinstance(extra, dict) else None)
        fp_out_uuid_map[fp.uuid] = str(fp_doc["doc_head"]["uuid"])
        v3_docs.append(fp_doc)

    for dev_dict in exported_lib.get("devices", []):
        dev = LIB_Device.model_validate(dev_dict)
        extra = devices_extra.get(dev.uuid, {})
        extra_d = extra if isinstance(extra, dict) else {}
        out_dev_uuid = str(extra_d.get("original_uuid") or dev.uuid)
        orig_meta = extra_d.get("original_meta") if isinstance(extra_d.get("original_meta"), dict) else {}
        v3_dev_meta = extra_d.get("meta") if isinstance(extra_d.get("meta"), dict) else {}

        attrs: dict[str, str] = {
            str(k): str(v)
            for k, v in dev.attributes.items()
            if not str(k).startswith("_") and str(k) != "original_name"
        }
        sym_extra = symbols_extra.get(dev.symbol_uuid, {})
        if isinstance(sym_extra, dict) and sym_extra.get("synthetic"):
            attrs["Symbol"] = str((orig_meta.get("attributes") or {}).get("Symbol") or "")
        else:
            attrs["Symbol"] = sym_out_uuid_map.get(dev.symbol_uuid, dev.symbol_uuid)
        if dev.footprint_uuid:
            attrs["Footprint"] = fp_out_uuid_map.get(dev.footprint_uuid, dev.footprint_uuid)
        if dev.lcsc_part:
            attrs["Supplier Part"] = dev.lcsc_part
        if dev.mpn:
            attrs["Manufacturer Part"] = dev.mpn
        if dev.manufacturer:
            attrs["Manufacturer"] = dev.manufacturer
        if "Designator" not in attrs:
            sym_obj = lib_registry.get_symbol(dev.symbol_uuid)
            attrs["Designator"] = (
                sym_obj.designator_prefix
                if sym_obj.designator_prefix.endswith("?")
                else f"{sym_obj.designator_prefix}?"
            )

        dev_head = copy.deepcopy(extra_d.get("doc_head")) if isinstance(extra_d.get("doc_head"), dict) else {}
        dev_head["docType"] = "DEVICE"
        dev_head["uuid"] = out_dev_uuid
        dev_head.setdefault("client", _DEFAULT_V3_CLIENT)
        dev_head.setdefault("updateTime", 0)
        dev_head.setdefault("version", "1")

        orig_name = str(
            dev.attributes.get("original_name")
            or v3_dev_meta.get("title")
            or orig_meta.get("display_title")
            or dev.name
        )
        v3_docs.append(
            {
                "doc_head": dev_head,
                "ordered_records": [
                    {
                        "type": "META",
                        "id": "META",
                        "ticket": 2,
                        "data": {
                            "title": orig_name,
                            "source": str(v3_dev_meta.get("source") or ""),
                            "tags": list(v3_dev_meta.get("tags") or []),
                            "images": list(v3_dev_meta.get("images") or []),
                            "attributes": attrs,
                        },
                    }
                ],
            }
        )

    # 6. Restore preserved unmapped V3 DOCHEAD blocks verbatim
    for unmapped_doc in native_meta.get("unmapped_v3_docs", []):
        if isinstance(unmapped_doc, dict) and isinstance(unmapped_doc.get("doc_head"), dict):
            v3_docs.append(copy.deepcopy(unmapped_doc))

    saved_p2 = (
        copy.deepcopy(native_meta.get("project2_meta"))
        if isinstance(native_meta.get("project2_meta"), dict)
        else {}
    )
    saved_p2.pop("uuid", None)

    raw_cbb = saved_p2.get("cbb_project", 0)
    cbb_int = (
        1
        if (
            raw_cbb is True
            or raw_cbb == 1
            or (isinstance(raw_cbb, str) and raw_cbb.strip().lower() in ("1", "true"))
        )
        else 0
    )

    raw_tags = saved_p2.get("custom_tags")
    if raw_tags is None or (isinstance(raw_tags, str) and not raw_tags.strip()):
        custom_tags_str = "[]"
    elif isinstance(raw_tags, (list, tuple)):
        custom_tags_str = json.dumps(
            list(raw_tags),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    elif isinstance(raw_tags, str):
        try:
            parsed_tags = json.loads(raw_tags, parse_constant=_reject_json_constant)
        except json.JSONDecodeError:
            custom_tags_str = json.dumps(
                [raw_tags],
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        else:
            if isinstance(parsed_tags, list):
                custom_tags_str = json.dumps(
                    parsed_tags,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            else:
                custom_tags_str = json.dumps(
                    [raw_tags],
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
    else:
        custom_tags_str = (
            "[]"
            if not raw_tags
            else json.dumps(
                [str(raw_tags)],
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        )

    editor_version = str(saved_p2.get("editorVersion") or _V3_DEFAULT_EDITOR_VERSION)
    _rewrite_v3_doc_uuids(v3_docs, editor_version)

    project2_json: dict[str, Any] = {
        **saved_p2,
        "title": project_info.name,
        "cbb_project": cbb_int,
        "editorVersion": editor_version,
        "introduction": str(saved_p2.get("introduction") or ""),
        "description": project_info.description or str(saved_p2.get("description") or ""),
        "custom_tags": custom_tags_str,
    }

    epru_filename = f"{_safe_filename_stem(project_info.name)}.epru"
    epru_bytes = serialize_v3_stream(v3_docs).encode("utf-8")

    entries: list[tuple[str, bytes]] = [
        ("project2.json", _dump_json_bytes(project2_json, "project2.json")),
        (epru_filename, epru_bytes),
    ]
    written_names = {"project2.json", epru_filename}

    source_was_epro2 = native_meta.get("source_format") == ArchiveFormat.NATIVE_EPRO2.value
    for entry_name, b64_data in raw_zip_entries.items():
        if not isinstance(entry_name, str) or entry_name in written_names:
            continue
        if not isinstance(b64_data, str):
            continue
        if not source_was_epro2 and not entry_name.upper().startswith("IMAGE/"):
            continue
        safe_name = _validate_safe_entry_name(entry_name)
        try:
            raw_bytes = base64.b64decode(b64_data.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError) as exc:
            warnings.append(
                NativeConversionWarning(
                    code="INVALID_RAW_ZIP_ENTRY",
                    message=f"Skipped corrupt base64 raw_zip_entry {entry_name!r}: {exc}",
                    source=entry_name,
                )
            )
            continue
        entries.append((safe_name, raw_bytes))
        written_names.add(safe_name)

    _atomic_write_zip(target, entries, overwrite=overwrite)
    return NativeExportReport(
        output_path=str(target),
        target_format=ArchiveFormat.NATIVE_EPRO2,
        project_name=project_info.name,
        entries_written=[name for name, _ in entries],
        warnings=warnings,
    )


def write_native_project(
    project_info: DMT_ProjectInfo,
    output_path: str | Path,
    *,
    target_format: ArchiveFormat = ArchiveFormat.NATIVE_EPRO_V2,
    overwrite: bool = True,
) -> NativeExportReport:
    """Export a DMT_ProjectInfo to a native EasyEDA Pro V2 (.epro) or V3 (.epro2) archive."""
    if not isinstance(project_info, DMT_ProjectInfo):
        raise ValidationError(
            f"project_info must be a DMT_ProjectInfo instance, got {type(project_info).__name__}"
        )
    if not isinstance(target_format, ArchiveFormat):
        raise ValidationError(
            f"target_format must be an ArchiveFormat, got {type(target_format).__name__}"
        )
    target = _validate_path_arg(output_path, "output_path")

    if target_format == ArchiveFormat.NATIVE_EPRJ2:
        raise ExportError(
            "Direct SQLite .eprj2 synthesis is prohibited by official EasyEDA Pro format "
            "specifications; export to native V2 .epro (ArchiveFormat.NATIVE_EPRO_V2) or "
            "native V3 .epro2 (ArchiveFormat.NATIVE_EPRO2) instead.",
            code="UNSUPPORTED_EXPORT_FORMAT",
            details={"target_format": target_format.value, "output_path": str(target)},
        )
    if target_format == ArchiveFormat.NATIVE_EPRO_V2:
        return _write_native_epro_v2(project_info, target, overwrite=overwrite)
    if target_format == ArchiveFormat.NATIVE_EPRO2:
        return _write_native_epro2(project_info, target, overwrite=overwrite)

    raise ExportError(
        f"write_native_project only supports NATIVE_EPRO_V2 and NATIVE_EPRO2, got {target_format.value!r}",
        code="UNSUPPORTED_EXPORT_FORMAT",
        details={"target_format": target_format.value, "output_path": str(target)},
    )


def _resolve_target_format(
    target_format: ArchiveFormat | str | None,
    *,
    src_format: ArchiveFormat,
    dst_path: Path,
) -> ArchiveFormat:
    if target_format is None or (
        isinstance(target_format, str) and target_format.strip().lower() in ("", "auto")
    ):
        suffix = dst_path.suffix.lower()
        if suffix == ".epro2":
            return ArchiveFormat.NATIVE_EPRO2
        if suffix == ".eprj2":
            return ArchiveFormat.NATIVE_EPRJ2
        if suffix == ".epro":
            if src_format == ArchiveFormat.JLCEDA_EPRO:
                return ArchiveFormat.NATIVE_EPRO_V2
            return ArchiveFormat.JLCEDA_EPRO
        if src_format == ArchiveFormat.JLCEDA_EPRO:
            return ArchiveFormat.NATIVE_EPRO_V2
        return ArchiveFormat.JLCEDA_EPRO

    if isinstance(target_format, ArchiveFormat):
        return target_format
    if isinstance(target_format, str):
        key = target_format.strip().lower()
        mapped = _FORMAT_ALIASES.get(key)
        if mapped is not None:
            return mapped
        raise ValidationError(
            f"Unsupported target format {target_format!r}. "
            "Expected one of: auto, jlceda, epro, epro2.",
            details={"target_format": target_format},
        )
    raise ValidationError(
        f"target_format must be ArchiveFormat, str, or None, got {type(target_format).__name__}"
    )


def convert_project(
    src_path: str | Path,
    dst_path: str | Path,
    *,
    target_format: ArchiveFormat | str | None = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Convert a project between any supported jlceda and EasyEDA Pro native archive formats."""
    src_resolved = _validate_path_arg(src_path, "src_path")
    dst_resolved = _validate_path_arg(dst_path, "dst_path")

    src_format = detect_archive_format(src_resolved)
    resolved_target = _resolve_target_format(
        target_format,
        src_format=src_format,
        dst_path=dst_resolved,
    )

    if resolved_target == ArchiveFormat.NATIVE_EPRJ2:
        raise ExportError(
            "Direct SQLite .eprj2 export is prohibited by official EasyEDA Pro format "
            "specifications; choose .epro (native V2), .epro2 (native V3), or jlceda format instead.",
            code="UNSUPPORTED_EXPORT_FORMAT",
            details={"target_format": resolved_target.value, "dst": str(dst_resolved)},
        )
    if resolved_target == ArchiveFormat.NATIVE_EPRJ3:
        raise ExportError(
            "Direct .eprj3 folder export is not supported; export to .epro2 (native V3) or .epro (native V2).",
            code="UNSUPPORTED_EXPORT_FORMAT",
            details={"target_format": resolved_target.value, "dst": str(dst_resolved)},
        )

    from jlceda.dmt.project import DMT_Project, write_jlceda_archive

    warnings_list: list[dict[str, Any]] = []
    if src_format == ArchiveFormat.JLCEDA_EPRO:
        dmt = DMT_Project()
        project_info = dmt.open_project(src_resolved)
        saved_warnings = project_info.native_metadata.get("warnings")
        if isinstance(saved_warnings, list):
            warnings_list.extend(copy.deepcopy(saved_warnings))
    else:
        project_info, import_report = read_native_project(src_resolved)
        warnings_list.extend(w.model_dump(mode="json") for w in import_report.warnings)

    if resolved_target == ArchiveFormat.JLCEDA_EPRO:
        entries_written = write_jlceda_archive(project_info, dst_resolved, overwrite=overwrite)
    else:
        export_report = write_native_project(
            project_info,
            dst_resolved,
            target_format=resolved_target,
            overwrite=overwrite,
        )
        entries_written = list(export_report.entries_written)
        warnings_list.extend(w.model_dump(mode="json") for w in export_report.warnings)

    dev_count, sym_count, fp_count = _count_library_items(project_info.libraries)
    return {
        "source_format": src_format.value,
        "target_format": resolved_target.value,
        "src": str(src_resolved),
        "dst": str(dst_resolved),
        "project_name": project_info.name,
        "schematics": len(project_info.schematics),
        "sheets": sum(len(s.pages) for s in project_info.schematics),
        "boards": len(project_info.boards),
        "devices": dev_count,
        "symbols": sym_count,
        "footprints": fp_count,
        "entries_written": entries_written,
        "warnings": warnings_list,
        "warning_count": len(warnings_list),
    }


def inspect_archive(path: str | Path) -> dict[str, Any]:
    """Detect format and return a structured project summary and warnings for any supported archive."""
    resolved = _validate_path_arg(path, "path")
    fmt = detect_archive_format(resolved)

    from jlceda.dmt.project import DMT_Project

    if fmt == ArchiveFormat.JLCEDA_EPRO:
        project_info = DMT_Project().open_project(resolved)
        raw_warnings = project_info.native_metadata.get("warnings")
        warning_dicts = copy.deepcopy(raw_warnings) if isinstance(raw_warnings, list) else []
    else:
        project_info, report = read_native_project(resolved)
        warning_dicts = [w.model_dump(mode="json") for w in report.warnings]

    dev_count, sym_count, fp_count = _count_library_items(project_info.libraries)
    return {
        "path": str(resolved),
        "format": fmt.value,
        "uuid": project_info.uuid,
        "name": project_info.name,
        "description": project_info.description,
        "schematics": len(project_info.schematics),
        "sheets": sum(len(s.pages) for s in project_info.schematics),
        "boards": len(project_info.boards),
        "devices": dev_count,
        "symbols": sym_count,
        "footprints": fp_count,
        "warnings": warning_dicts,
        "warning_count": len(warning_dicts),
    }


__all__ = [
    "read_native_project",
    "write_native_project",
    "convert_project",
    "inspect_archive",
]
