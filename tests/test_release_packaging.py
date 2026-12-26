"""Black-box acceptance tests for release version parity and packaging manifests."""

from __future__ import annotations

import ast
import json
import posixpath
import re
import tomllib
from pathlib import Path

from jlceda._version import __version__

REPO_ROOT = Path(__file__).resolve().parent.parent
EXT_DIR = REPO_ROOT / "extension" / "easyeda-pro-bridge"

_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)


def _strip_code_fences(text: str) -> str:
    return _FENCE_RE.sub("", text)


def _extract_relative_links(md_path: Path) -> list[str]:
    text = _strip_code_fences(md_path.read_text(encoding="utf-8"))
    targets: list[str] = []
    for raw_target in _MARKDOWN_LINK_RE.findall(text):
        if raw_target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        path_only = raw_target.split("#", 1)[0]
        if path_only:
            targets.append(path_only)
    return targets


def _bundled_windows_items(version: str) -> set[str]:
    build_script = (REPO_ROOT / "scripts" / "build_windows.py").read_text(encoding="utf-8")
    tree = ast.parse(build_script)
    package_fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "package"
    )
    items: set[str] = set()

    def _collect_expr(expr: ast.AST) -> None:
        if isinstance(expr, ast.Name) and expr.id == "plugin":
            items.add(f"extension/easyeda-pro-bridge/jlceda-python-bridge-{version}.eext")
        elif (
            isinstance(expr, ast.BinOp)
            and isinstance(expr.op, ast.Div)
            and isinstance(expr.left, ast.Name)
            and expr.left.id == "EXT"
            and isinstance(expr.right, ast.Constant)
            and isinstance(expr.right.value, str)
        ):
            items.add(f"extension/easyeda-pro-bridge/{expr.right.value}")
        elif (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "Path"
            and expr.args
            and isinstance(expr.args[0], ast.Constant)
            and isinstance(expr.args[0].value, str)
        ):
            items.add(expr.args[0].value)
        elif isinstance(expr, ast.Starred):
            _collect_expr(expr.value)
        elif isinstance(expr, (ast.ListComp, ast.GeneratorExp)):
            for gen in expr.generators:
                _collect_expr(gen.iter)
        elif (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr in ("glob", "rglob", "iterdir")
        ):
            target = expr.func.value
            is_deploy = (
                isinstance(target, ast.BinOp)
                and isinstance(target.op, ast.Div)
                and isinstance(target.right, ast.Constant)
                and target.right.value == "deploy"
            ) or (
                isinstance(target, ast.Call)
                and isinstance(target.func, ast.Name)
                and target.func.id == "Path"
                and target.args
                and isinstance(target.args[0], ast.Constant)
                and target.args[0].value == "deploy"
            )
            if is_deploy:
                for p in (REPO_ROOT / "deploy").iterdir():
                    if p.is_file():
                        items.add(f"deploy/{p.name}")

    for node in ast.walk(package_fn):
        if isinstance(node, ast.For) and isinstance(node.target, ast.Name) and node.target.id == "item":
            if isinstance(node.iter, (ast.Tuple, ast.List)):
                for elt in node.iter.elts:
                    _collect_expr(elt)
        elif isinstance(node, ast.For):
            _collect_expr(node.iter)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "copytree"
            and node.args
        ):
            arg0 = node.args[0]
            if (
                isinstance(arg0, ast.BinOp)
                and isinstance(arg0.op, ast.Div)
                and isinstance(arg0.right, ast.Constant)
                and arg0.right.value == "deploy"
            ):
                for p in (REPO_ROOT / "deploy").iterdir():
                    if p.is_file():
                        items.add(f"deploy/{p.name}")
    return items


def test_release_version_parity_across_manifests_and_compose() -> None:
    pyproject_data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pyproject_version = pyproject_data["project"]["version"]

    ext_manifest = json.loads((EXT_DIR / "extension.json").read_text(encoding="utf-8"))
    pkg_json = json.loads((EXT_DIR / "package.json").read_text(encoding="utf-8"))
    pkg_lock = json.loads((EXT_DIR / "package-lock.json").read_text(encoding="utf-8"))

    compose_text = (REPO_ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    compose_match = re.search(r"^\s*image:\s*jlceda-mcp:([^\s#]+)", compose_text, re.MULTILINE)
    assert compose_match is not None, "deploy/docker-compose.yml must declare image: jlceda-mcp:<version>"

    controller_ts = (EXT_DIR / "src" / "controller.ts").read_text(encoding="utf-8")
    ctrl_match = re.search(r'EXTENSION_VERSION\s*=\s*"([^"]+)"', controller_ts)
    assert ctrl_match is not None, "extension/src/controller.ts must declare EXTENSION_VERSION"

    manifest_in_lines = [
        line.strip()
        for line in (REPO_ROOT / "MANIFEST.in").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    eext_lines = [line for line in manifest_in_lines if line.endswith(".eext")]
    assert len(eext_lines) == 1, f"MANIFEST.in must list exactly one .eext file, got: {eext_lines}"
    eext_match = re.search(r"jlceda-python-bridge-([0-9]+\.[0-9]+\.[0-9]+)\.eext$", eext_lines[0])
    assert eext_match is not None

    versions = {
        "jlceda._version.__version__": __version__,
        "pyproject.toml": pyproject_version,
        "extension.json": ext_manifest["version"],
        "package.json": pkg_json["version"],
        "package-lock.json": pkg_lock["version"],
        "package-lock.json[packages]['']": pkg_lock["packages"][""]["version"],
        "deploy/docker-compose.yml": compose_match.group(1),
        "extension/src/controller.ts": ctrl_match.group(1),
        "MANIFEST.in(.eext)": eext_match.group(1),
    }
    assert len(set(versions.values())) == 1, f"Version mismatch across release files: {versions}"


def test_sdist_manifest_includes_cloud_deployment_and_single_current_eext() -> None:
    manifest_text = (REPO_ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    manifest_lines = {
        line.strip()
        for line in manifest_text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    expected_eext_rel = f"extension/easyeda-pro-bridge/jlceda-python-bridge-{__version__}.eext"
    for required in (
        "include Dockerfile",
        "include .dockerignore",
        "include deploy/*",
        f"include {expected_eext_rel}",
    ):
        assert required in manifest_lines, f"Missing {required!r} in MANIFEST.in"

    assert (REPO_ROOT / "Dockerfile").is_file()
    assert (REPO_ROOT / ".dockerignore").is_file()
    deploy_files = [p for p in (REPO_ROOT / "deploy").iterdir() if p.is_file()]
    assert deploy_files, "deploy/ must contain deployment configuration files"

    eext_files = sorted(p.name for p in EXT_DIR.glob("*.eext"))
    assert eext_files == [f"jlceda-python-bridge-{__version__}.eext"], (
        f"Expected only current-version .eext in {EXT_DIR}, found: {eext_files}"
    )


def test_windows_packaging_script_bundles_cloud_docs_and_valid_relative_links() -> None:
    bundled = _bundled_windows_items(__version__)
    required_bundled = {
        "Dockerfile",
        "README.md",
        "docs/AGENT_ONBOARDING.md",
        "docs/CLOUD_DEPLOYMENT.md",
        "docs/MCP_AI_GUIDE.md",
        "docs/USAGE.md",
        "docs/INTERFACE_CATALOG.md",
        "extension/easyeda-pro-bridge/README.md",
        f"extension/easyeda-pro-bridge/jlceda-python-bridge-{__version__}.eext",
        "examples/led_board.py",
        "examples/mcp_smoke.py",
        "deploy/Caddyfile",
        "deploy/docker-compose.yml",
        "deploy/nginx.conf.example",
        "deploy/users.example.json",
    }
    missing_from_bundle = sorted(required_bundled - bundled)
    assert not missing_from_bundle, f"scripts/build_windows.py omits: {missing_from_bundle}"

    for rel_item in bundled:
        assert (REPO_ROOT / rel_item).is_file(), f"Bundled item missing in repo/sdist: {rel_item}"

    # Every doc inside the portable Windows bundle must resolve its relative links within the bundle.
    for doc_rel in (
        "README.md",
        "docs/AGENT_ONBOARDING.md",
        "docs/MCP_AI_GUIDE.md",
        "docs/CLOUD_DEPLOYMENT.md",
        "docs/USAGE.md",
        "docs/INTERFACE_CATALOG.md",
    ):
        doc_dir = posixpath.dirname(doc_rel)
        for rel_target in _extract_relative_links(REPO_ROOT / doc_rel):
            resolved = posixpath.normpath(posixpath.join(doc_dir, rel_target))
            assert resolved in bundled, (
                f"Broken Windows bundle link in {doc_rel}: {rel_target!r} -> {resolved!r}"
            )

    # All core docs (including CLOUD_DEPLOYMENT.md) must have valid relative links in repo/sdist.
    for doc_rel in (
        "README.md",
        "docs/AGENT_ONBOARDING.md",
        "docs/CLOUD_DEPLOYMENT.md",
        "docs/MCP_AI_GUIDE.md",
    ):
        doc_path = REPO_ROOT / doc_rel
        for rel_target in _extract_relative_links(doc_path):
            resolved_path = (doc_path.parent / rel_target).resolve()
            assert resolved_path.exists(), (
                f"Broken relative link in {doc_rel}: {rel_target!r} -> {resolved_path}"
            )
