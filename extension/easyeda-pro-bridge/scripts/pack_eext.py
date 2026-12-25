"""Package extension/easyeda-pro-bridge into an importable EasyEDA Pro .eext ZIP archive."""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path


def main() -> None:
    ext_root = Path(__file__).resolve().parent.parent
    manifest_path = ext_root / "extension.json"
    dist_entry = ext_root / "dist" / "index.js"
    readme_path = ext_root / "README.md"

    if not dist_entry.is_file():
        raise FileNotFoundError(f"Built entry not found: {dist_entry}. Run npm run build first.")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    out_path = ext_root / f"{manifest['name']}-{manifest['version']}.eext"

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(manifest_path, arcname="extension.json")
        zf.write(dist_entry, arcname="dist/index.js")
        if readme_path.is_file():
            zf.write(readme_path, arcname="README.md")

    # Windows may expose a legacy GBK stdout.  Workspace paths can contain
    # characters outside that code page, so keep packaging successful and make
    # the diagnostic representable instead of failing after the archive exists.
    stdout = sys.stdout
    if hasattr(stdout, "reconfigure"):
        stdout.reconfigure(errors="backslashreplace")
    print(f"Packaged: {out_path} ({out_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
