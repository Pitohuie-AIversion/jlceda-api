"""Build a portable Windows x64 CLI and MCP server from a clean project venv."""

from __future__ import annotations

import json
import platform
import shutil
import subprocess
import sys
import zipfile
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
EXT = Path("extension/easyeda-pro-bridge")


def bundle() -> Path:
    if sys.platform != "win32" or platform.machine().upper() not in ("AMD64", "X86_64"):
        raise SystemExit("Run this build on Windows x64.")
    subprocess.run(
        [
            sys.executable, "-m", "PyInstaller", "--onedir", "--noupx",
            "--name", "jlceda", "--paths", "src", "--specpath", "build",
            "--collect-data", "jsonschema_specifications", "--exclude-module", "pytest",
            "--exclude-module", "tkinter", "--distpath", str(DIST), str(ROOT / "src/jlceda/cli.py"),
        ],
        cwd=ROOT,
        check=True,
    )
    output = DIST / "jlceda"
    # verify-manifest scans the actual sources, including all package subdirectories.
    for source in (ROOT / "src/jlceda").rglob("*.py"):
        target = output / "_internal" / source.relative_to(ROOT / "src")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    return output


def package(output: Path) -> None:
    manifest = json.loads((ROOT / EXT / "extension.json").read_text(encoding="utf-8"))
    plugin = EXT / f"{manifest['name']}-{manifest['version']}.eext"
    for item in (plugin, EXT / "README.md", Path("README.md"), Path("docs/AGENT_ONBOARDING.md"),
                 Path("docs/CLOUD_DEPLOYMENT.md"), Path("docs/MCP_AI_GUIDE.md"), Path("docs/USAGE.md"),
                 Path("docs/INTERFACE_CATALOG.md"), Path("examples/led_board.py"),
                 Path("examples/mcp_smoke.py"), Path("tests/test_pcb_length_tuning.py"),
                 Path("Dockerfile"), Path(".dockerignore"),
                 Path("deploy/Caddyfile"), Path("deploy/docker-compose.yml"),
                 Path("deploy/nginx.conf.example"), Path("deploy/users.example.json")):
        (output / item).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / item, output / item)
    (output / "MCP-Config.cmd").write_text(
        '@echo off\nchcp 65001 >nul\n"%~dp0jlceda.exe" mcp --print-config\npause\n', encoding="ascii"
    )
    (output / "Start-Bridge.cmd").write_text(
        '@echo off\ncd /d "%~dp0"\n"%~dp0jlceda.exe" serve --port 8765\npause\n', encoding="ascii"
    )
    licenses = output / "licenses"
    licenses.mkdir(exist_ok=True)
    for dist in metadata.distributions():
        for file in dist.files or []:
            if ".dist-info" in str(file) and file.name.lower().startswith(("license", "copying", "notice")):
                dest = licenses / dist.name / file.name
                dest.parent.mkdir(exist_ok=True)
                shutil.copy2(dist.locate_file(file), dest)
    for filename in ("LICENSE.txt", "LICENSE_PYTHON.txt", "LICENSE_PYTHON"):
        source = Path(sys.base_prefix) / filename
        if source.is_file():
            shutil.copy2(source, licenses / "Python.txt")
            break
    exe = output / "jlceda.exe"
    subprocess.run([exe, "verify-manifest", "--strict"], check=True)
    config = json.loads(subprocess.check_output([exe, "mcp", "--print-config"]))
    entry = config["mcpServers"]["jlceda"]
    assert Path(entry["command"]) == exe and entry["args"] == ["mcp"]
    assert len(json.loads(subprocess.check_output([exe, "mcp", "--list-tools"]))) == 19
    archive = DIST / f"jlceda-{manifest['version']}-windows-x64.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file in sorted(output.rglob("*")):
            if file.is_file():
                zf.write(file, file.relative_to(DIST))
    print(archive)


if __name__ == "__main__":
    package(bundle())
