"""Static + behavioural checks for the GitHub Actions CI workflow and cloud/container assets.

These tests deliberately avoid third-party YAML dependencies: a tiny deterministic parser for the
YAML subset used by ``.github/workflows/ci.yml`` and ``deploy/docker-compose.yml`` is included below
(and cross-checked against PyYAML whenever PyYAML happens to be installed).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from jlceda.mcp_auth import ApiKeyStore
from jlceda.mcp_http import JlcEdaHttpMcpServer
from jlceda.mcp_server import JlcEdaMcpServer

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
DOCKERFILE = REPO_ROOT / "Dockerfile"
DOCKERIGNORE = REPO_ROOT / ".dockerignore"
DEPLOY = REPO_ROOT / "deploy"
COMPOSE = DEPLOY / "docker-compose.yml"
CADDYFILE = DEPLOY / "Caddyfile"
NGINX = DEPLOY / "nginx.conf.example"
USERS_EXAMPLE = DEPLOY / "users.example.json"
EXT_DIR = REPO_ROOT / "extension" / "easyeda-pro-bridge"


# ---------------------------------------------------------------------------
# Minimal YAML subset parser (mappings, block sequences, scalars, flow lists, | and > scalars)
# ---------------------------------------------------------------------------


def _strip_comment(line: str) -> str:
    quote: str | None = None
    for idx, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'" and (idx == 0 or line[idx - 1] in " [{,:-"):
            quote = ch
        elif ch == "#" and (idx == 0 or line[idx - 1] in " \t"):
            return line[:idx].rstrip()
    return line.rstrip()


def _split_unquoted(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    depth = 0
    for ch in text:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch in "[{":
            depth += 1
            buf.append(ch)
        elif ch in "]}":
            depth -= 1
            buf.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail or parts:
        parts.append(tail)
    return parts


def _scalar(text: str) -> Any:
    text = text.strip()
    if text == "":
        return None
    if text[0] == '"' and text[-1] == '"' and len(text) >= 2:
        return json.loads(text)
    if text[0] == "'" and text[-1] == "'" and len(text) >= 2:
        return text[1:-1].replace("''", "'")
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        return [_scalar(p) for p in _split_unquoted(inner, ",")] if inner else []
    if text == "{}":
        return {}
    low = text.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


def _split_key(text: str) -> tuple[str, str] | None:
    """Split ``key: value`` (key may be quoted). Returns None when text is not a mapping entry."""
    quote: str | None = None
    for idx, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in "\"'" and idx == 0:
            quote = ch
            continue
        if ch == ":" and (idx + 1 == len(text) or text[idx + 1] == " "):
            key = text[:idx].strip()
            if key[:1] in "\"'" and key[-1:] == key[:1] and len(key) >= 2:
                key = key[1:-1]
            return key, text[idx + 1 :].strip()
        if ch in "[{" and idx == 0:
            return None
    return None


class _MiniYaml:
    def __init__(self, text: str) -> None:
        self.lines = text.replace("\r\n", "\n").split("\n")
        self.pos = 0

    @staticmethod
    def _indent(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    def _skip_blank(self) -> None:
        while self.pos < len(self.lines):
            stripped = _strip_comment(self.lines[self.pos]).strip()
            if stripped and stripped != "---":
                return
            self.pos += 1

    def parse(self) -> Any:
        self._skip_blank()
        if self.pos >= len(self.lines):
            return None
        value = self._block(self._indent(self.lines[self.pos]))
        self._skip_blank()
        assert self.pos >= len(self.lines), f"unparsed YAML content at line {self.pos + 1}"
        return value

    def _block(self, indent: int) -> Any:
        self._skip_blank()
        text = _strip_comment(self.lines[self.pos]).strip()
        if text == "-" or text.startswith("- "):
            return self._sequence(indent)
        return self._mapping(indent)

    def _block_scalar(self, parent_indent: int, style: str) -> str:
        collected: list[str] = []
        block_indent: int | None = None
        while self.pos < len(self.lines):
            raw = self.lines[self.pos]
            if raw.strip() == "":
                collected.append("")
                self.pos += 1
                continue
            ind = self._indent(raw)
            if ind <= parent_indent:
                break
            if block_indent is None:
                block_indent = ind
            collected.append(raw[block_indent:])
            self.pos += 1
        while collected and collected[-1] == "":
            collected.pop()
        joiner = "\n" if style.startswith("|") else " "
        body = joiner.join(collected)
        return body if style.endswith("-") else body + "\n"

    def _value(self, rest: str, indent: int) -> Any:
        if rest[:1] in ("|", ">"):
            return self._block_scalar(indent, rest)
        if rest == "":
            self._skip_blank()
            if self.pos >= len(self.lines):
                return None
            nxt = self.lines[self.pos]
            nxt_indent = self._indent(nxt)
            nxt_text = _strip_comment(nxt).strip()
            if nxt_indent > indent or (
                nxt_indent == indent and (nxt_text == "-" or nxt_text.startswith("- "))
            ):
                return self._block(nxt_indent)
            return None
        return _scalar(rest)

    def _mapping(self, indent: int) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while True:
            self._skip_blank()
            if self.pos >= len(self.lines):
                break
            line = _strip_comment(self.lines[self.pos])
            ind = self._indent(line)
            if ind < indent:
                break
            assert ind == indent, f"bad indentation at line {self.pos + 1}: {line!r}"
            text = line.strip()
            if text == "-" or text.startswith("- "):
                break
            split = _split_key(text)
            assert split is not None, f"expected 'key: value' at line {self.pos + 1}: {line!r}"
            key, rest = split
            assert key not in result, f"duplicate key {key!r} at line {self.pos + 1}"
            self.pos += 1
            result[key] = self._value(rest, indent)
        return result

    def _sequence(self, indent: int) -> list[Any]:
        result: list[Any] = []
        while True:
            self._skip_blank()
            if self.pos >= len(self.lines):
                break
            line = _strip_comment(self.lines[self.pos])
            ind = self._indent(line)
            text = line.strip()
            if ind != indent or not (text == "-" or text.startswith("- ")):
                break
            rest = text[1:].lstrip(" ")
            offset = indent + (len(text) - len(rest))
            if rest == "":
                self.pos += 1
                result.append(self._value("", indent))
            elif rest[:1] in ("|", ">"):
                self.pos += 1
                result.append(self._block_scalar(indent, rest))
            elif _split_key(rest) is not None and rest[:1] not in "\"'[{":
                # Re-interpret the remainder of the "- " line as the first key of a nested mapping.
                self.lines[self.pos] = " " * offset + rest
                result.append(self._mapping(offset))
            else:
                self.pos += 1
                result.append(_scalar(rest))
        return result


def parse_yaml(text: str) -> Any:
    return _MiniYaml(text).parse()


def _load(path: Path) -> Any:
    return parse_yaml(path.read_text(encoding="utf-8"))


def test_mini_yaml_parser_self_check() -> None:
    doc = parse_yaml(
        "a: 1\n"
        "b:\n"
        "  - x\n"
        "  - name: y # comment\n"
        "    run: |\n"
        "      echo hi\n"
        "      # kept\n"
        "\n"
        "      echo bye\n"
        "c: [1, 'two', \"three\"]\n"
        "d:\n"
        "- k: v\n"
        "q: ${{ github.event_name == 'pull_request' }}\n"
    )
    assert doc == {
        "a": 1,
        "b": ["x", {"name": "y", "run": "echo hi\n# kept\n\necho bye\n"}],
        "c": [1, "two", "three"],
        "d": [{"k": "v"}],
        "q": "${{ github.event_name == 'pull_request' }}",
    }


@pytest.mark.parametrize("path", [CI_YML, COMPOSE], ids=["ci.yml", "docker-compose.yml"])
def test_mini_yaml_parser_matches_pyyaml_when_available(path: Path) -> None:
    yaml = pytest.importorskip("yaml")
    expected = yaml.safe_load(path.read_text(encoding="utf-8"))

    def norm(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {("on" if k is True else str(k)): norm(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [norm(v) for v in obj]
        return obj

    assert _load(path) == norm(expected)


# ---------------------------------------------------------------------------
# GitHub Actions workflow
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ci() -> dict[str, Any]:
    assert CI_YML.is_file(), ".github/workflows/ci.yml must exist"
    return _load(CI_YML)


def _steps_text(job: dict[str, Any]) -> str:
    chunks: list[str] = []
    for step in job["steps"]:
        for key in ("run", "uses", "name"):
            if key in step:
                chunks.append(str(step[key]))
        for k, v in (step.get("with") or {}).items():
            chunks.append(f"{k}={v}")
    return "\n".join(chunks)


def test_ci_triggers_permissions_and_concurrency(ci: dict[str, Any]) -> None:
    triggers = ci["on"]
    assert triggers["push"]["branches"] == ["main"]
    assert "pull_request" in triggers
    assert "workflow_dispatch" in triggers
    assert "pull_request_target" not in triggers
    assert ci["permissions"] == {"contents": "read"}
    concurrency = ci["concurrency"]
    assert "pull_request.number" in concurrency["group"]
    assert "pull_request" in str(concurrency["cancel-in-progress"])
    assert set(ci["jobs"]) == {"python-tests", "extension-tests", "packaging-and-docker"}


def test_ci_no_secrets_write_permissions_or_unpinned_actions(ci: dict[str, Any]) -> None:
    raw = CI_YML.read_text(encoding="utf-8")
    assert "secrets." not in raw
    assert "write" not in re.findall(r"permissions:.*", raw)
    assert "--insecure" not in raw and "verify=False" not in raw
    for job_name, job in ci["jobs"].items():
        assert isinstance(job.get("timeout-minutes"), int), f"{job_name} needs timeout-minutes"
        assert "permissions" not in job or job["permissions"] == {"contents": "read"}
        for step in job["steps"]:
            uses = step.get("uses")
            if uses:
                assert re.fullmatch(r"[\w.-]+/[\w./-]+@v\d+", uses), f"unpinned action: {uses}"


def test_ci_python_matrix(ci: dict[str, Any]) -> None:
    job = ci["jobs"]["python-tests"]
    include = {(m["os"], str(m["python-version"])) for m in job["strategy"]["matrix"]["include"]}
    assert include == {
        ("ubuntu-latest", "3.11"),
        ("ubuntu-latest", "3.12"),
        ("ubuntu-latest", "3.13"),
        ("windows-latest", "3.12"),
    }
    assert job["strategy"]["fail-fast"] is False
    text = _steps_text(job)
    assert "pip install -e . pytest build" in text
    assert "jlceda verify-manifest --strict" in text
    assert "render_interface_catalog_markdown" in text
    assert "docs/INTERFACE_CATALOG.md" in text
    assert "pytest -q" in text
    assert "openssl" in text
    # The TLS + symlink tests must be proven to execute rather than skip.
    assert "test_native_tls_smoke_when_openssl_available" in text
    assert "test_workspace_sandbox_relative_traversal_absolute_and_symlink" in text
    assert "skipped" in text


def test_ci_python_guard_test_ids_exist() -> None:
    source = (REPO_ROOT / "tests" / "test_mcp_http_multitenant.py").read_text(encoding="utf-8")
    for name in (
        "test_native_tls_smoke_when_openssl_available",
        "test_workspace_sandbox_relative_traversal_absolute_and_symlink",
    ):
        assert f"def {name}(" in source


def test_ci_extension_job_matches_package_json(ci: dict[str, Any]) -> None:
    job = ci["jobs"]["extension-tests"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["defaults"]["run"]["working-directory"] == "extension/easyeda-pro-bridge"
    node_steps = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/setup-node@")]
    assert len(node_steps) == 1
    assert str(node_steps[0]["with"]["node-version"]) == "22"
    assert (EXT_DIR / "package-lock.json").is_file()

    runs = [s["run"].strip() for s in job["steps"] if "run" in s]
    ordered = ["npm ci", "npm run typecheck", "npm run build", "npm test"]
    assert runs[:4] == ordered
    pack = runs[4]
    assert "python3 scripts/pack_eext.py" in pack
    assert "python3 -m zipfile -t" in pack
    assert pack.index("pack_eext.py") < pack.index("zipfile -t")

    package_json = json.loads((EXT_DIR / "package.json").read_text(encoding="utf-8"))
    for script in ("typecheck", "build", "test"):
        assert script in package_json["scripts"]
    assert (EXT_DIR / "scripts" / "pack_eext.py").is_file()


def test_ci_packaging_and_docker_job(ci: dict[str, Any]) -> None:
    job = ci["jobs"]["packaging-and-docker"]
    assert job["runs-on"] == "ubuntu-latest"
    text = _steps_text(job)
    for needle in (
        "python -m build",
        "tests/test_release_packaging.py",
        "Dockerfile",
        ".dockerignore",
        "deploy/docker-compose.yml",
        "docs/CLOUD_DEPLOYMENT.md",
        "docker build -t jlceda-mcp:ci .",
        "id",
        '"10001"',
        "verify-manifest --strict",
        "--init-users",
        "--json",
        '"--http"',
        '"127.0.0.1"',
        '"8766"',
        "--auth-config",
        "/tmp/users.json",
        "/health",
        "multi_user",
        "401",
        "200",
        "generated_admin_token",
        '"method": "ping"',
        "--read-only",
        "--cap-drop ALL",
        "no-new-privileges",
        "State.Health.Status",
        "docker stop",
        "caddy validate",
        "docker compose -f deploy/docker-compose.yml config",
    ):
        assert needle in text, f"packaging-and-docker job is missing {needle!r}"
    assert text.index("docker build -t jlceda-mcp:ci .") < text.index("State.Health.Status")


def test_ci_workflow_has_no_tabs_and_ends_with_newline() -> None:
    raw = CI_YML.read_bytes()
    assert b"\t" not in raw
    assert raw.endswith(b"\n")


def test_ci_python_dash_m_modules_are_runnable(ci: dict[str, Any]) -> None:
    import importlib.util

    stdlib_or_tooling = {"pip", "pytest", "build", "zipfile"}
    seen: set[str] = set()
    for job in ci["jobs"].values():
        for step in job["steps"]:
            seen.update(re.findall(r"\bpython3?\s+-m\s+([\w.]+)", step.get("run", "")))
    assert {"pytest", "build", "zipfile"} <= seen
    for module in seen - stdlib_or_tooling:
        spec = importlib.util.find_spec(module)
        assert spec is not None, f"`python -m {module}` in ci.yml is not importable"
        if spec.submodule_search_locations is not None:  # package -> needs __main__
            assert importlib.util.find_spec(f"{module}.__main__") is not None, (
                f"`python -m {module}` in ci.yml: package has no __main__"
            )


def test_ci_console_scripts_used_in_ci_are_declared() -> None:
    import tomllib

    scripts = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
    raw = CI_YML.read_text(encoding="utf-8")
    for cmd in set(re.findall(r"(?<![\w./-])(jlceda(?:-mcp)?)\s+(?:mcp|verify-manifest)\b", raw)):
        assert cmd in scripts, f"{cmd} is not a declared console script"


def test_ci_embedded_python_snippets_compile(ci: dict[str, Any]) -> None:
    pattern = re.compile(r"<<'PY'\n(.*?)\n\s*PY\n", re.DOTALL)
    snippets = 0
    for job in ci["jobs"].values():
        for step in job["steps"]:
            for body in pattern.findall(step.get("run", "")):
                compile(body, "<ci-snippet>", "exec")
                snippets += 1
    assert snippets >= 4


# ---------------------------------------------------------------------------
# Dockerfile
# ---------------------------------------------------------------------------


def _dockerfile_instructions() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    buf = ""
    for raw in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not buf and (not line or line.startswith("#")):
            continue
        if buf and line.startswith("#"):
            continue
        if line.endswith("\\"):
            buf += line[:-1].rstrip() + " "
            continue
        buf += line
        keyword, _, rest = buf.partition(" ")
        out.append((keyword.upper(), rest.strip()))
        buf = ""
    assert not buf, "dangling line continuation in Dockerfile"
    return out


def _final_stage() -> list[tuple[str, str]]:
    instructions = _dockerfile_instructions()
    last_from = max(i for i, (kw, _) in enumerate(instructions) if kw == "FROM")
    return instructions[last_from:]


def test_dockerfile_base_images_pinned_and_multistage() -> None:
    froms = [rest for kw, rest in _dockerfile_instructions() if kw == "FROM"]
    assert len(froms) == 2, "expected builder + runtime stages"
    for rest in froms:
        image = rest.split()[0]
        assert ":" in image and not image.endswith(":latest"), f"unpinned base image: {image}"
    assert _dockerfile_instructions()[0][0] == "FROM" or DOCKERFILE.read_text().startswith(
        "# syntax=docker/dockerfile:"
    )


def test_dockerfile_runtime_is_non_root_with_writable_data_dirs() -> None:
    stage = _final_stage()
    users = [rest for kw, rest in stage if kw == "USER"]
    assert users, "runtime stage must set USER"
    assert users[-1] == "10001:10001"
    assert all(u not in ("root", "0", "0:0", "root:root") for u in users)
    run_text = " ".join(rest for kw, rest in stage if kw == "RUN")
    assert "--gid 10001" in run_text and "--uid 10001" in run_text
    for data_dir in ("/data/config", "/data/workspaces", "/data/logs"):
        assert data_dir in run_text
    assert "chown -R 10001:10001 /data" in run_text
    # Nothing after USER may switch back to root-only operations.
    user_idx = max(i for i, (kw, _) in enumerate(stage) if kw == "USER")
    assert all(kw != "RUN" for kw, _ in stage[user_idx + 1 :])
    volumes = " ".join(rest for kw, rest in stage if kw == "VOLUME")
    assert "/data/workspaces" in volumes and "/data/logs" in volumes


def test_dockerfile_network_signal_and_cmd_invariants() -> None:
    stage = _final_stage()
    kinds = {kw: rest for kw, rest in stage}
    assert kinds["EXPOSE"] == "8766"
    assert kinds["STOPSIGNAL"] == "SIGTERM"
    cmd = json.loads(kinds["CMD"])  # exec-form must be a valid JSON array
    assert cmd[:3] == ["jlceda", "mcp", "--http"]
    assert cmd[cmd.index("--port") + 1] == "8766"
    assert cmd[cmd.index("--host") + 1] == "0.0.0.0"
    assert "--allow-remote" in cmd
    assert "ENTRYPOINT" not in kinds or kinds["ENTRYPOINT"].startswith("[")
    assert "--no-auth" not in cmd and "--auth-token" not in cmd


def _healthcheck_command() -> list[str]:
    rest = next(rest for kw, rest in _final_stage() if kw == "HEALTHCHECK")
    match = re.match(r"((?:--[\w-]+=\S+\s+)*)CMD\s+(\[.*\])$", rest)
    assert match is not None, f"HEALTHCHECK must use exec-form CMD: {rest}"
    options = dict(opt.lstrip("-").split("=", 1) for opt in match.group(1).split())
    assert {"interval", "timeout", "start-period", "retries"} <= set(options)
    cmd = json.loads(match.group(2))
    assert cmd[:2] == ["python", "-c"]
    return cmd


def test_dockerfile_healthcheck_declares_tls_and_port_handling() -> None:
    code = _healthcheck_command()[2]
    assert "JLCEDA_MCP_TLS_CERT" in code
    assert "JLCEDA_MCP_HEALTH_PORT" in code
    assert "/health" in code and "127.0.0.1" in code
    env_text = " ".join(rest for kw, rest in _final_stage() if kw == "ENV")
    assert "JLCEDA_MCP_HEALTH_PORT=8766" in env_text


def _run_healthcheck(env_extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("JLCEDA_MCP_")}
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-c", _healthcheck_command()[2]],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_dockerfile_healthcheck_behaviour_against_live_server() -> None:
    with JlcEdaHttpMcpServer(
        JlcEdaMcpServer(), host="127.0.0.1", port=0, auth_token="healthcheck-token-12345"
    ) as srv:
        port = str(urllib.parse.urlparse(srv.url).port)
        ok = _run_healthcheck({"JLCEDA_MCP_HEALTH_PORT": port})
        assert ok.returncode == 0, ok.stderr
        # TLS env switches the probe to https, which a plain-HTTP listener cannot answer.
        wrong_scheme = _run_healthcheck(
            {"JLCEDA_MCP_HEALTH_PORT": port, "JLCEDA_MCP_TLS_CERT": "/nonexistent/cert.pem"}
        )
        assert wrong_scheme.returncode != 0
    closed = _run_healthcheck({"JLCEDA_MCP_HEALTH_PORT": port})
    assert closed.returncode != 0


def test_dockerfile_contains_no_baked_secrets() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    for kw, rest in _dockerfile_instructions():
        if kw in ("ENV", "ARG", "LABEL"):
            for name, value in re.findall(r"([A-Za-z_][\w.-]*)=(\S*)", rest):
                if re.search(r"TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE", name, re.I):
                    pytest.fail(f"secret-like {kw} {name} baked into Dockerfile")
        assert not (kw == "ADD" and rest.startswith(("http://", "https://")))
        if kw == "COPY":
            assert "users.json" not in rest and ".env" not in rest and ".pem" not in rest
    assert "-----BEGIN" not in text
    assert not re.search(r"\b[0-9a-f]{40,}\b", text)
    assert "--no-auth" not in text


def test_dockerfile_copy_sources_are_allowed_by_dockerignore() -> None:
    patterns = [
        line.strip()
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert patterns[0] == "*", ".dockerignore must start from deny-all"
    allowed = {p[1:].rstrip("/").removesuffix("/**") for p in patterns if p.startswith("!")}
    for kw, rest in _dockerfile_instructions():
        if kw != "COPY" or "--from=" in rest:
            continue
        *sources, _dest = rest.split()
        for src in sources:
            assert src.removeprefix("./").rstrip("/") in allowed, f"COPY {src} excluded by .dockerignore"
    for secret_pattern in ("**/.env", "**/*.pem", "**/*.key", "**/users.json", "**/__pycache__"):
        assert secret_pattern in patterns
    assert "!deploy" not in allowed and "!.git" not in allowed


def test_dockerfile_copy_sources_exist() -> None:
    for kw, rest in _dockerfile_instructions():
        if kw == "COPY" and "--from=" not in rest:
            *sources, _dest = rest.split()
            for src in sources:
                assert (REPO_ROOT / src).exists(), f"COPY source missing: {src}"


# ---------------------------------------------------------------------------
# docker-compose / Caddy / Nginx / users.example.json
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def compose() -> dict[str, Any]:
    return _load(COMPOSE)


def test_compose_jlceda_service_is_hardened(compose: dict[str, Any]) -> None:
    svc = compose["services"]["jlceda-mcp"]
    assert re.fullmatch(r"jlceda-mcp:\d+\.\d+\.\d+", svc["image"])
    assert svc["read_only"] is True
    assert svc["user"] == "10001:10001"
    assert svc["init"] is True
    assert "no-new-privileges:true" in svc["security_opt"]
    assert svc["cap_drop"] == ["ALL"]
    assert "cap_add" not in svc
    assert svc["restart"] == "unless-stopped"
    assert svc["stop_signal"] == "SIGTERM"
    assert svc["pids_limit"] > 0
    assert svc["mem_limit"] and float(svc["cpus"]) > 0
    assert "ports" not in svc, "backend must not publish host ports"
    assert [str(p) for p in svc["expose"]] == ["8766"]
    assert svc["networks"] == ["mcp_internal"]
    assert any(str(t).startswith("/tmp:") for t in svc["tmpfs"]), "read_only needs a /tmp tmpfs"
    assert svc["logging"]["options"]["max-size"]


def test_compose_jlceda_volumes_env_and_healthcheck(compose: dict[str, Any]) -> None:
    svc = compose["services"]["jlceda-mcp"]
    volumes = svc["volumes"]
    assert "./users.json:/data/config/users.json:ro" in volumes
    mounts = {v.split(":")[0]: v.split(":")[1] for v in volumes}
    assert mounts["jlceda_workspaces"] == "/data/workspaces"
    assert mounts["jlceda_logs"] == "/data/logs"
    for named in ("jlceda_workspaces", "jlceda_logs"):
        assert named in compose["volumes"]

    env = svc["environment"]
    assert env["JLCEDA_MCP_USERS_FILE"] == "/data/config/users.json"
    assert env["JLCEDA_MCP_AUDIT_LOG"].startswith("/data/logs/")
    assert "JLCEDA_MCP_TOKEN" not in env, "multi-user key store must be used, not a shared token"
    assert "jlceda-mcp" in env["JLCEDA_MCP_ALLOWED_HOSTS"]
    assert "JLCEDA_MCP_ALLOWED_ORIGINS" in env
    cli_source = (REPO_ROOT / "src" / "jlceda" / "cli.py").read_text(encoding="utf-8")
    for name in env:
        if name.startswith("JLCEDA_MCP_"):
            assert f'"{name}"' in cli_source, f"{name} is not a recognised CLI environment variable"

    health = svc["healthcheck"]
    assert health["test"][0] == "CMD"
    assert "/health" in " ".join(health["test"]) and "8766" in " ".join(health["test"])
    for key in ("interval", "timeout", "retries", "start_period"):
        assert key in health


def test_compose_caddy_waits_for_healthy_backend_and_is_hardened(compose: dict[str, Any]) -> None:
    caddy = compose["services"]["caddy"]
    assert caddy["depends_on"] == {"jlceda-mcp": {"condition": "service_healthy"}}
    assert caddy["ports"] == ["80:80", "443:443"]
    assert "no-new-privileges:true" in caddy["security_opt"]
    assert caddy["cap_drop"] == ["ALL"]
    assert caddy["cap_add"] == ["NET_BIND_SERVICE"]
    assert caddy["read_only"] is True
    assert "./Caddyfile:/etc/caddy/Caddyfile:ro" in caddy["volumes"]
    assert set(caddy["networks"]) == {"mcp_internal", "edge"}
    for named in ("caddy_data", "caddy_config"):
        assert named in compose["volumes"]
    assert caddy["mem_limit"] and caddy["pids_limit"] > 0


def test_compose_networks_isolate_backend(compose: dict[str, Any]) -> None:
    assert compose["networks"]["mcp_internal"]["internal"] is True
    assert "internal" not in compose["networks"]["edge"]
    all_networks = {n for svc in compose["services"].values() for n in svc["networks"]}
    assert all_networks <= set(compose["networks"])
    used_volumes = {
        v.split(":")[0]
        for svc in compose["services"].values()
        for v in svc.get("volumes", [])
        if not v.startswith(".")
    }
    assert used_volumes <= set(compose["volumes"])
    raw = COMPOSE.read_text(encoding="utf-8")
    assert not re.search(r"(?im)^\s*(JLCEDA_MCP_TOKEN|JLCEDA_BRIDGE_TOKEN)\s*:", raw)
    assert "privileged" not in raw and "network_mode: host" not in raw
    assert "/var/run/docker.sock" not in raw


def test_caddyfile_streams_sse_and_reaches_backend() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    assert "flush_interval -1" in text
    assert "reverse_proxy jlceda-mcp:8766" in text
    assert "{$MCP_DOMAIN" in text
    assert "Strict-Transport-Security" in text
    assert "-Server" in text
    assert "max_size" in text
    assert "health_uri /health" in text
    assert "Passive" not in text
    assert text.count("{") == text.count("}")
    assert "tls internal" not in text and "skip_verify" not in text and "insecure" not in text


def test_nginx_example_streams_sse_over_tls() -> None:
    text = NGINX.read_text(encoding="utf-8")
    assert "proxy_buffering off" in text
    assert "proxy_pass http://127.0.0.1:8766" in text
    assert "proxy_http_version 1.1" in text
    assert re.search(r"proxy_read_timeout\s+\d+s", text)
    assert "TLSv1.2" in text and "TLSv1.3" in text
    assert "SSLv3" not in text and "TLSv1.1" not in text and "TLSv1;" not in text
    assert "Strict-Transport-Security" in text
    assert "limit_req" in text and "client_max_body_size" in text
    # --trust-proxy-headers trusts the FIRST X-Forwarded-For entry, so the proxy must overwrite it.
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in text
    assert "$proxy_add_x_forwarded_for" not in text
    assert text.count("{") == text.count("}")


def test_users_example_json_loads_cleanly_without_plaintext_secrets() -> None:
    store = ApiKeyStore.from_json_file(USERS_EXAMPLE)
    raw = json.loads(USERS_EXAMPLE.read_text(encoding="utf-8"))
    assert raw["version"] == 1 and len(raw["users"]) >= 1
    assert USERS_EXAMPLE.read_bytes().isascii()
    forbidden_keys = {"token", "api_key", "apikey", "secret", "password", "key", "bearer"}
    for user in raw["users"]:
        assert not forbidden_keys & {k.lower() for k in user}, user
        assert re.fullmatch(r"[0-9a-f]{64}", user["token_sha256"])
        assert user["workspace_root"].startswith("/data/workspaces/")
    assert len({u["key_id"] for u in raw["users"]}) == len(raw["users"])
    # Placeholder digests must not authenticate any guessable token.
    for guess in ("", "changeme", "0" * 64, "1" * 64, "alice", "viewer", "password123456"):
        assert store.authenticate(guess)[0] is None


def test_users_example_matches_compose_workspace_mount(compose: dict[str, Any]) -> None:
    raw = json.loads(USERS_EXAMPLE.read_text(encoding="utf-8"))
    mounts = [
        v.split(":")[1]
        for v in compose["services"]["jlceda-mcp"]["volumes"]
        if v.startswith("jlceda_workspaces:")
    ]
    assert mounts == ["/data/workspaces"]
    for user in raw["users"]:
        assert user["workspace_root"].startswith(mounts[0] + "/")


def test_deploy_assets_have_no_embedded_private_keys_or_bare_cr() -> None:
    # Git on Windows may check files out with CRLF (core.autocrlf=true), so only reject lone CRs.
    for path in (CI_YML, DOCKERFILE, DOCKERIGNORE, COMPOSE, CADDYFILE, NGINX, USERS_EXAMPLE):
        data = path.read_bytes()
        assert b"\r" not in data.replace(b"\r\n", b""), f"{path.name} contains a bare CR"
        assert b"-----BEGIN" not in data


def test_gitattributes_pins_lf_for_container_assets_only() -> None:
    rules = [
        line.split()
        for line in (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    by_pattern = {r[0]: set(r[1:]) for r in rules}
    for pattern in (".github/workflows/*.yml", "Dockerfile", ".dockerignore", "deploy/*"):
        assert {"text", "eol=lf"} <= by_pattern[pattern], pattern
    assert "*" not in by_pattern, "no repo-wide eol rule"


def test_compose_documents_users_json_ownership_for_non_root_container() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert "chown 10001:10001 deploy/users.json" in text
    ci_text = _steps_text(_load(CI_YML)["jobs"]["packaging-and-docker"])
    assert "sudo chown 10001:10001 deploy/users.json" in ci_text
    assert "up -d --build --wait" in ci_text
    assert "down -v" in ci_text
