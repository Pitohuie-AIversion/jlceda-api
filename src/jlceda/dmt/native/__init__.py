"""Native EasyEDA Pro archive support (.epro V2, .epro2 V3, .eprj2 SQLite, .eprj3 folder)."""

from jlceda.dmt.native.archive import (
    convert_project,
    inspect_archive,
    read_native_project,
    write_native_project,
)
from jlceda.dmt.native.jsonl import detect_archive_format
from jlceda.dmt.native.models import (
    ArchiveFormat,
    NativeConversionWarning,
    NativeExportReport,
    NativeImportReport,
)

__all__ = [
    "ArchiveFormat",
    "NativeConversionWarning",
    "NativeImportReport",
    "NativeExportReport",
    "detect_archive_format",
    "read_native_project",
    "write_native_project",
    "convert_project",
    "inspect_archive",
]
