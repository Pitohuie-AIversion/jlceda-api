"""Black-box acceptance and regression tests for `jlceda serve`."""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from jlceda import EdaAPI
from jlceda.cli import app, run_serve_loop
from jlceda.sys.rpc_server import SYS_RpcServer

runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _http_get(url: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def _spawn_serve(
    args: list[str],
    *,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.Popen[str]:
    env = os.environ.copy()
    env.pop("JLCEDA_BRIDGE_TOKEN", None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"
    if env_overrides:
        env.update(env_overrides)

    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    return subprocess.Popen(
        [sys.executable, "-m", "jlceda.cli", "serve", *args],
        **popen_kwargs,
    )


def _interrupt_and_collect(proc: subprocess.Popen[str], timeout: float = 8.0) -> tuple[int, str, str]:
    if proc.poll() is None:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.send_signal(signal.SIGINT)
    try:
        stdout_rest, stderr_rest = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout_rest, stderr_rest = proc.communicate(timeout=5)
        raise AssertionError(
            f"jlceda serve did not exit within {timeout}s.\nstdout={stdout_rest!r}\nstderr={stderr_rest!r}"
        )
    return proc.returncode, stdout_rest, stderr_rest


def _read_listening_event(proc: subprocess.Popen[str], timeout: float = 8.0) -> dict[str, Any]:
    assert proc.stdout is not None
    result_box: dict[str, Any] = {}
    err_box: list[BaseException] = []

    def _reader() -> None:
        try:
            assert proc.stdout is not None
            line = proc.stdout.readline()
            if not line:
                return
            result_box["event"] = json.loads(line)
        except BaseException as exc:  # pragma: no cover - diagnostic path
            err_box.append(exc)

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        _interrupt_and_collect(proc, timeout=3.0)
        raise AssertionError("Timed out waiting for NDJSON 'listening' line from jlceda serve")
    if err_box:
        raise AssertionError(f"Failed parsing NDJSON 'listening' line: {err_box[0]}") from err_box[0]
    if "event" not in result_box:
        rc, out, err = _interrupt_and_collect(proc, timeout=3.0)
        raise AssertionError(
            f"jlceda serve exited before emitting 'listening' event (rc={rc}): out={out!r} err={err!r}"
        )
    return result_box["event"]


def _create_sample_epro(workspace: Path) -> Path:
    api = EdaAPI(workspace_root=workspace)
    api.dmt_Project.create_project("ServeSampleProj")
    sch = api.dmt_Project.create_schematic("MainSch")
    api.dmt_Project.create_board("MainPcb", schematic_uuid=sch.uuid)
    api.sync_active_to_project()
    return api.dmt_Project.save_project("serve_sample.epro")


def test_serve_help_documents_options() -> None:
    res = runner.invoke(
        app,
        ["serve", "--help"],
        env={"NO_COLOR": "1", "COLUMNS": "120"},
    )
    assert res.exit_code == 0, res.output
    plain = _strip_ansi(res.output)
    for expected in (
        "--host",
        "--port",
        "8765",
        "--token",
        "JLCEDA_BRIDGE_TOKEN",
        "--allow-remote",
        "--workspace",
        "--project",
        "--json",
    ):
        assert expected in plain, f"Missing {expected!r} in `jlceda serve --help`:\n{plain}"


@pytest.mark.parametrize(
    ("args", "env_overrides"),
    [
        (["serve", "--token", ""], None),
        (["serve", "--token", "   \t  "], None),
        (["serve"], {"JLCEDA_BRIDGE_TOKEN": "   "}),
        (["serve", "--host", "0.0.0.0"], None),
    ],
)
def test_serve_parameter_validation_errors(
    args: list[str],
    env_overrides: dict[str, str] | None,
) -> None:
    env = {"NO_COLOR": "1"}
    if env_overrides:
        env.update(env_overrides)
    res = runner.invoke(app, args, env=env)
    assert res.exit_code == 1
    assert res.output.strip() != ""


def test_serve_missing_project_exits_with_code_1(tmp_path: Path) -> None:
    missing_epro = tmp_path / "does_not_exist.epro"
    res = runner.invoke(app, ["serve", "--port", "0", "--project", str(missing_epro)])
    assert res.exit_code == 1


def test_serve_port_in_use_exits_cleanly() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy_port = sock.getsockname()[1]

        res = runner.invoke(
            app,
            ["serve", "--host", "127.0.0.1", "--port", str(busy_port)],
            env={"NO_COLOR": "1"},
        )
        assert res.exit_code == 1
        assert res.output.strip() != ""
    finally:
        sock.close()


def test_run_serve_loop_stops_on_event_and_restores_signal_handlers() -> None:
    api = EdaAPI()
    srv = SYS_RpcServer(api.sys_Bridge, host="127.0.0.1", port=0)
    srv.start()
    stop_event = threading.Event()
    orig_sigint = signal.getsignal(signal.SIGINT)
    orig_sigterm = signal.getsignal(signal.SIGTERM)
    orig_sigbreak = signal.getsignal(signal.SIGBREAK) if hasattr(signal, "SIGBREAK") else None

    stopper = threading.Timer(0.15, stop_event.set)
    stopper.start()
    try:
        run_serve_loop(srv, stop_event=stop_event, poll_interval=0.05)
    finally:
        stopper.cancel()

    assert srv.is_running is False
    assert signal.getsignal(signal.SIGINT) is orig_sigint
    assert signal.getsignal(signal.SIGTERM) is orig_sigterm
    if hasattr(signal, "SIGBREAK"):
        assert signal.getsignal(signal.SIGBREAK) is orig_sigbreak


def test_run_serve_loop_stops_on_keyboard_interrupt() -> None:
    class _InterruptEvent:
        def __init__(self) -> None:
            self.set_called = False

        def is_set(self) -> bool:
            return self.set_called

        def wait(self, timeout: float | None = None) -> bool:
            raise KeyboardInterrupt

        def set(self) -> None:
            self.set_called = True

    class _StubServer:
        def __init__(self) -> None:
            self.stopped = False

        def stop(self) -> None:
            self.stopped = True

    stub_server = _StubServer()
    fake_event = _InterruptEvent()
    orig_sigint = signal.getsignal(signal.SIGINT)

    run_serve_loop(stub_server, stop_event=fake_event, poll_interval=0.05)  # type: ignore[arg-type]

    assert fake_event.set_called is True
    assert stub_server.stopped is True
    assert signal.getsignal(signal.SIGINT) is orig_sigint


def test_serve_subprocess_no_token_health_rpc_and_graceful_shutdown() -> None:
    proc = _spawn_serve(["--port", "0", "--json"])
    try:
        listening = _read_listening_event(proc)
        assert listening["event"] == "listening"
        assert listening["host"] == "127.0.0.1"
        assert isinstance(listening["port"], int) and listening["port"] > 0
        url = listening["url"]
        assert url == f"http://127.0.0.1:{listening['port']}"
        assert listening["auth_enabled"] is False
        assert "sys.get_version" in listening["methods"]

        health_code, health_raw = _http_get(f"{url}/health")
        assert health_code == 200
        health = json.loads(health_raw)
        assert health["ok"] is True
        assert "sys.get_version" in health["methods"]

        rpc_code, rpc_raw = _http_post_json(
            f"{url}/rpc",
            {"jsonrpc": "2.0", "id": 1, "method": "sys.get_version", "params": {}},
        )
        assert rpc_code == 200
        rpc_data = json.loads(rpc_raw)
        assert rpc_data["id"] == 1
        assert isinstance(rpc_data["result"], str) and len(rpc_data["result"]) > 0
    finally:
        rc, stdout_rest, stderr_rest = _interrupt_and_collect(proc)

    assert rc == 0, f"stderr={stderr_rest!r}"
    stopped_lines = [json.loads(line) for line in stdout_rest.splitlines() if line.strip()]
    assert any(
        evt.get("event") == "stopped" and evt.get("url") == listening["url"]
        for evt in stopped_lines
    ), f"Expected 'stopped' event in stdout_rest={stdout_rest!r}"


@pytest.mark.parametrize("via_env", [False, True])
def test_serve_subprocess_token_auth_and_no_secret_leak(via_env: bool) -> None:
    secret = "super-secret-bridge-token-98765"
    if via_env:
        args = ["--port", "0", "--json"]
        env_overrides = {"JLCEDA_BRIDGE_TOKEN": f"  {secret}  "}
    else:
        args = ["--port", "0", "--token", secret, "--json"]
        env_overrides = None

    proc = _spawn_serve(args, env_overrides=env_overrides)
    listening_raw = ""
    try:
        listening = _read_listening_event(proc)
        listening_raw = json.dumps(listening, ensure_ascii=False)
        assert listening["event"] == "listening"
        assert listening["auth_enabled"] is True
        url = listening["url"]

        # /health remains accessible for readiness probes
        health_code, health_raw = _http_get(f"{url}/health")
        assert health_code == 200
        assert json.loads(health_raw)["ok"] is True

        rpc_payload = {"jsonrpc": "2.0", "id": 10, "method": "sys.get_version", "params": {}}

        # Missing Authorization header -> 401
        code_missing, _ = _http_post_json(f"{url}/rpc", rpc_payload)
        assert code_missing == 401

        # Wrong Bearer token -> 401
        code_wrong, _ = _http_post_json(
            f"{url}/rpc",
            rpc_payload,
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert code_wrong == 401

        # Valid Bearer token -> 200
        code_ok, body_ok = _http_post_json(
            f"{url}/rpc",
            rpc_payload,
            headers={"Authorization": f"Bearer {secret}"},
        )
        assert code_ok == 200
        assert isinstance(json.loads(body_ok)["result"], str)
    finally:
        rc, stdout_rest, stderr_rest = _interrupt_and_collect(proc)

    assert rc == 0, f"stderr={stderr_rest!r}"
    combined_output = listening_raw + "\n" + stdout_rest + "\n" + stderr_rest
    assert secret not in combined_output
    stopped_lines = [json.loads(line) for line in stdout_rest.splitlines() if line.strip()]
    assert any(evt.get("event") == "stopped" for evt in stopped_lines)


def test_serve_subprocess_human_mode_hides_token_and_stops_cleanly() -> None:
    secret = "human-mode-secret-4321"
    proc = _spawn_serve(["--port", "0", "--token", secret])
    assert proc.stdout is not None
    collected_lines: list[str] = []
    ready = threading.Event()
    bound_url_box: list[str] = []

    def _read_until_ready() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            collected_lines.append(line)
            match = re.search(r"(http://127\.0\.0\.1:\d+)", line)
            if match and not bound_url_box:
                bound_url_box.append(match.group(1))
            if "Press Ctrl+C to stop" in line:
                ready.set()
                break

    reader = threading.Thread(target=_read_until_ready, daemon=True)
    reader.start()
    try:
        assert ready.wait(timeout=8.0), f"Server did not become ready: {''.join(collected_lines)!r}"
        assert bound_url_box, f"Listening URL not found in output: {''.join(collected_lines)!r}"
        health_code, _ = _http_get(f"{bound_url_box[0]}/health")
        assert health_code == 200
    finally:
        rc, stdout_rest, stderr_rest = _interrupt_and_collect(proc)
        reader.join(timeout=2.0)

    assert rc == 0, f"stderr={stderr_rest!r}"
    full_output = "".join(collected_lines) + stdout_rest + stderr_rest
    assert secret not in full_output
    assert "enabled" in full_output.lower()
    assert "stopped" in full_output.lower()


def test_serve_subprocess_preloads_project_and_workspace(tmp_path: Path) -> None:
    epro_path = _create_sample_epro(tmp_path)
    proc = _spawn_serve(
        [
            "--port",
            "0",
            "--workspace",
            str(tmp_path),
            "--project",
            str(epro_path),
            "--json",
        ]
    )
    try:
        listening = _read_listening_event(proc)
        url = listening["url"]

        rpc_code, rpc_raw = _http_post_json(
            f"{url}/rpc",
            {"jsonrpc": "2.0", "id": 7, "method": "dmt.list_documents", "params": {}},
        )
        assert rpc_code == 200
        rpc_data = json.loads(rpc_raw)
        docs = rpc_data["result"]
        assert isinstance(docs, list) and len(docs) >= 2
        doc_names = {d.get("name") for d in docs if isinstance(d, dict)}
        assert "MainPcb" in doc_names
    finally:
        rc, _, stderr_rest = _interrupt_and_collect(proc)

    assert rc == 0, f"stderr={stderr_rest!r}"
