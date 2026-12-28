"""Package extension/easyeda-pro-bridge into an importable EasyEDA Pro .eext ZIP archive.

The archive is reproducible: text members are normalized to LF (so a Windows checkout with
``core.autocrlf=true`` packs the same bytes as a Linux one) and every ZIP entry uses a fixed
timestamp, fixed permissions and a fixed creator OS.

Usage::

    python scripts/pack_eext.py [OUTPUT.eext]

Without ``OUTPUT`` the archive is written to ``<ext_root>/<name>-<version>.eext``.
"""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

# ZIP cannot represent dates before 1980.
FIXED_DATE_TIME = (1980, 1, 1, 0, 0, 0)
FIXED_EXTERNAL_ATTR = 0o100644 << 16  # regular file, rw-r--r--
FIXED_CREATE_SYSTEM = 3  # Unix


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _zip_info(arcname: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(arcname, date_time=FIXED_DATE_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = FIXED_EXTERNAL_ATTR
    info.create_system = FIXED_CREATE_SYSTEM
    return info


def default_output_path(ext_root: Path) -> Path:
    manifest = json.loads((ext_root / "extension.json").read_text(encoding="utf-8"))
    return ext_root / f"{manifest['name']}-{manifest['version']}.eext"


def pack(ext_root: Path, out_path: Path | None = None) -> Path:
    """Build the .eext archive for ``ext_root`` and return the written path."""
    manifest_path = ext_root / "extension.json"
    dist_entry = ext_root / "dist" / "index.js"
    readme_path = ext_root / "README.md"

    if not dist_entry.is_file():
        raise FileNotFoundError(f"Built entry not found: {dist_entry}. Run npm run build first.")

    out = out_path if out_path is not None else default_output_path(ext_root)
    out.parent.mkdir(parents=True, exist_ok=True)

    members: list[tuple[str, Path]] = [
        ("extension.json", manifest_path),
        ("dist/index.js", dist_entry),
    ]
    if readme_path.is_file():
        members.append(("README.md", readme_path))

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, src in members:
            zf.writestr(_zip_info(arcname), _lf(src.read_bytes()), compresslevel=9)
    return out


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) > 1 or (args and args[0] in ("-h", "--help")):
        print(__doc__)
        raise SystemExit(0 if args and args[0] in ("-h", "--help") else 2)

    ext_root = Path(__file__).resolve().parent.parent
    out_path = pack(ext_root, Path(args[0]).resolve() if args else None)

    # Windows may expose a legacy GBK stdout.  Workspace paths can contain
    # characters outside that code page, so keep packaging successful and make
    # the diagnostic representable instead of failing after the archive exists.
    stdout = sys.stdout
    if hasattr(stdout, "reconfigure"):
        stdout.reconfigure(errors="backslashreplace")
    print(f"Packaged: {out_path} ({out_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
