"""Protocol, security, session, SSE, and concurrency tests for Streamable HTTP MCP server."""

from __future__ import annotations

import http.client
import json
import os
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

from jlceda._mcp_tools import tool_definitions
from jlceda.cli import app
from jlceda.core.errors import ValidationError
from jlceda.mcp_http import JlcEdaHttpMcpServer
from jlceda.mcp_server import JlcEdaMcpServer


def _http_request(
    method: str,
    url: str,
    *,
    body: bytes | str | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    data = body.encode("utf-8") if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, resp.read()
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in exc.headers.items()}
        return exc.code, resp_headers, exc.read()


def _mcp_post(
    url: str,
    payload: Any,
    *,
    token: str | None = None,
    session_id: str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req_headers: dict[str, str] = {"Content-Type": "application/json"}
    if token is not None:
        req_headers["Authorization"] = f"Bearer {token}"
    if session_id is not None:
        req_headers["Mcp-Session-Id"] = session_id
    if headers:
        req_headers.update(headers)
    raw = payload if isinstance(payload, (str, bytes)) else json.dumps(payload)
    return _http_request("POST", url, body=raw, headers=req_headers)


# ---------------------------------------------------------------------------
# Construction & Security Validation
# ---------------------------------------------------------------------------


def test_http_mcp_validation_and_token_generation() -> None:
    mcp = JlcEdaMcpServer()

    with pytest.raises(ValidationError, match="non-loopback"):
        JlcEdaHttpMcpServer(mcp, host="0.0.0.0", port=0)

    with pytest.raises(ValidationError, match="non-loopback"):
        JlcEdaHttpMcpServer(mcp, host="192.168.1.50", port=0)

    with pytest.raises(ValidationError, match="authentication"):
        JlcEdaHttpMcpServer(mcp, host="0.0.0.0", port=0, allow_remote=True, require_auth=False)

    for bad_token in ("", "   ", "\t\n"):
        with pytest.raises(ValidationError, match="auth_token"):
            JlcEdaHttpMcpServer(mcp, port=0, auth_token=bad_token)

    for bad_port in (-1, 65536, True, "8766"):
        with pytest.raises(ValidationError, match="port"):
            JlcEdaHttpMcpServer(mcp, port=bad_port)  # type: ignore[arg-type]

    for bad_body in (0, -5, False, "1024"):
        with pytest.raises(ValidationError, match="max_body_bytes"):
            JlcEdaHttpMcpServer(mcp, port=0, max_body_bytes=bad_body)  # type: ignore[arg-type]

    for bad_path in ("", "   ", "/health", "/mcp?x=1", "/mcp#frag"):
        with pytest.raises(ValidationError, match="path"):
            JlcEdaHttpMcpServer(mcp, port=0, path=bad_path)

    # Auto-generated token when require_auth=True and auth_token=None
    srv_auto = JlcEdaHttpMcpServer(mcp, port=0)
    assert srv_auto.host == "127.0.0.1"
    assert srv_auto.path == "/mcp"
    assert srv_auto.require_auth is True
    assert srv_auto.auth_token is not None and len(srv_auto.auth_token) >= 32

    # Loopback --no-auth allowed explicitly
    srv_noauth = JlcEdaHttpMcpServer(mcp, port=0, require_auth=False)
    assert srv_noauth.require_auth is False
    assert srv_noauth.auth_token is None

    # Remote with auth allowed
    srv_remote = JlcEdaHttpMcpServer(
        mcp, host="0.0.0.0", port=0, allow_remote=True, auth_token="remote-secret"
    )
    assert srv_remote.allow_remote is True
    assert srv_remote.auth_token == "remote-secret"

    # IPv6 loopback accepted without allow_remote
    srv_v6 = JlcEdaHttpMcpServer(mcp, host="::1", port=0, auth_token="v6-secret")
    assert srv_v6.url.startswith("http://[::1]:")


# ---------------------------------------------------------------------------
# Health, CORS, Auth & Origin Guard
# ---------------------------------------------------------------------------


def test_http_mcp_health_cors_and_bearer_auth() -> None:
    mcp = JlcEdaMcpServer()
    with JlcEdaHttpMcpServer(mcp, host="127.0.0.1", port=0) as srv:
        token = srv.auth_token
        assert token is not None
        base_url = srv.start()
        assert base_url == srv.url
        assert srv.mcp_url == f"{srv.url}/mcp"
        assert srv.is_running is True

        # /health does not require auth and never exposes auth_token
        st_h, _, raw_h = _http_request("GET", f"{srv.url}/health")
        assert st_h == 200
        health_text = raw_h.decode("utf-8")
        assert token not in health_text
        health = json.loads(health_text)
        assert health["ok"] is True
        assert health["service"] == "jlceda-mcp-http"
        assert health["endpoint"] == "/mcp"
        assert health["auth_enabled"] is True
        assert "2025-11-25" in health["supported_versions"]

        # OPTIONS /mcp returns 204 + CORS headers
        st_opt, hdr_opt, body_opt = _http_request("OPTIONS", srv.mcp_url)
        assert st_opt == 204
        assert body_opt == b""
        assert hdr_opt["access-control-allow-origin"] == "*"
        assert "POST" in hdr_opt["access-control-allow-methods"]
        assert "Mcp-Session-Id" in hdr_opt["access-control-expose-headers"]

        # Missing Bearer token -> 401 + WWW-Authenticate
        ping_msg = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        st_no_auth, hdr_no_auth, raw_no_auth = _mcp_post(srv.mcp_url, ping_msg)
        assert st_no_auth == 401
        assert 'Bearer realm="jlceda-mcp"' in hdr_no_auth["www-authenticate"]
        assert token not in raw_no_auth.decode("utf-8")

        # Wrong token (including non-ASCII latin-1) -> 401
        st_bad, _, _ = _mcp_post(srv.mcp_url, ping_msg, token="wrong-token")
        assert st_bad == 401
        st_unicode, _, _ = _mcp_post(srv.mcp_url, ping_msg, token="caf\xe9-token")
        assert st_unicode == 401

        # Large unauthenticated POST drains cleanly and returns 401 without socket reset
        big_msg = {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {"pad": "x" * 131072}}
        st_big_unauth, _, _ = _mcp_post(srv.mcp_url, big_msg, token="bad")
        assert st_big_unauth == 401

        # Case-insensitive Bearer scheme -> 200
        st_ok, _, raw_ok = _mcp_post(
            srv.mcp_url,
            ping_msg,
            headers={"Authorization": f"bearer {token}"},
        )
        assert st_ok == 200
        assert json.loads(raw_ok.decode("utf-8"))["result"] == {}


def test_http_mcp_origin_dns_rebinding_guard() -> None:
    mcp = JlcEdaMcpServer()
    with JlcEdaHttpMcpServer(mcp, host="127.0.0.1", port=0, auth_token="tok-origin") as srv:
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

        # Disallowed external origins -> 403
        for bad_origin in ("https://evil.example.com", "http://192.168.1.5:3000", "null"):
            st, _, _ = _mcp_post(
                srv.mcp_url, ping, token="tok-origin", headers={"Origin": bad_origin}
            )
            assert st == 403

        # Allowed loopback origins -> 200
        for ok_origin in (
            "http://localhost:3000",
            "http://127.0.0.1:5173",
            "http://[::1]:8080",
        ):
            st, hdr, _ = _mcp_post(
                srv.mcp_url, ping, token="tok-origin", headers={"Origin": ok_origin}
            )
            assert st == 200
            assert hdr["access-control-allow-origin"] == ok_origin

        # Omitted Origin -> 200
        st_omitted, _, _ = _mcp_post(srv.mcp_url, ping, token="tok-origin")
        assert st_omitted == 200


# ---------------------------------------------------------------------------
# Session Lifecycle, Stateless Mode, Content-Type, Batch, SSE
# ---------------------------------------------------------------------------


def test_http_mcp_session_lifecycle_stateless_and_delete() -> None:
    mcp = JlcEdaMcpServer()
    with JlcEdaHttpMcpServer(mcp, host="127.0.0.1", port=0, auth_token="tok-sess") as srv:
        # 1. Initialize creates session and returns Mcp-Session-Id
        st_init, hdr_init, raw_init = _mcp_post(
            srv.mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            },
            token="tok-sess",
        )
        assert st_init == 200
        sid = hdr_init.get("mcp-session-id")
        assert sid and len(sid) >= 32
        assert json.loads(raw_init.decode("utf-8"))["result"]["protocolVersion"] == "2025-11-25"

        # 2. Subsequent POST with active session succeeds
        st_tools, _, raw_tools = _mcp_post(
            srv.mcp_url,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            token="tok-sess",
            session_id=sid,
        )
        assert st_tools == 200
        assert len(json.loads(raw_tools.decode("utf-8"))["result"]["tools"]) == len(tool_definitions()) == 19

        # 3. Unknown Mcp-Session-Id on POST/GET/DELETE -> 404
        st_unk_post, _, _ = _mcp_post(
            srv.mcp_url,
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            token="tok-sess",
            session_id="unknown-session-id",
        )
        assert st_unk_post == 404

        st_unk_get, _, _ = _http_request(
            "GET",
            srv.mcp_url,
            headers={
                "Authorization": "Bearer tok-sess",
                "Mcp-Session-Id": "unknown-session-id",
                "Accept": "text/event-stream",
            },
        )
        assert st_unk_get == 404

        # 4. Stateless POST without Mcp-Session-Id -> 200 (Dify/Coze/n8n compatibility)
        st_stateless, _, raw_stateless = _mcp_post(
            srv.mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "jlceda_verify_manifest", "arguments": {"strict": True}},
            },
            token="tok-sess",
        )
        assert st_stateless == 200
        tool_resp = json.loads(raw_stateless.decode("utf-8"))
        assert tool_resp["result"]["isError"] is False
        manifest_payload = json.loads(tool_resp["result"]["content"][0]["text"])
        assert manifest_payload["ok"] is True

        # 5. DELETE without Mcp-Session-Id -> 400
        st_del_missing, _, _ = _http_request(
            "DELETE", srv.mcp_url, headers={"Authorization": "Bearer tok-sess"}
        )
        assert st_del_missing == 400

        # 6. DELETE with valid session -> 204
        st_del_ok, _, body_del = _http_request(
            "DELETE",
            srv.mcp_url,
            headers={"Authorization": "Bearer tok-sess", "Mcp-Session-Id": sid},
        )
        assert st_del_ok == 204
        assert body_del == b""

        # 7. Terminated session -> 404 on DELETE, POST, GET
        st_del_again, _, _ = _http_request(
            "DELETE",
            srv.mcp_url,
            headers={"Authorization": "Bearer tok-sess", "Mcp-Session-Id": sid},
        )
        assert st_del_again == 404

        st_post_after, _, _ = _mcp_post(
            srv.mcp_url,
            {"jsonrpc": "2.0", "id": 5, "method": "ping"},
            token="tok-sess",
            session_id=sid,
        )
        assert st_post_after == 404


def test_http_mcp_post_validation_notifications_batch_and_sse_response() -> None:
    mcp = JlcEdaMcpServer()
    with JlcEdaHttpMcpServer(mcp, host="127.0.0.1", port=0, require_auth=False) as srv:
        # 415 on non-JSON Content-Type
        st_415, _, _ = _http_request(
            "POST",
            srv.mcp_url,
            body='{"jsonrpc":"2.0","id":1,"method":"ping"}',
            headers={"Content-Type": "text/plain"},
        )
        assert st_415 == 415

        # 400 on malformed JSON, non-finite NaN, empty batch, scalar JSON
        for bad_body in ("{bad", '{"jsonrpc":"2.0","id":1,"method":"ping","x":NaN}', "[]", "123"):
            st_400, _, _ = _mcp_post(srv.mcp_url, bad_body)
            assert st_400 == 400

        # 202 Accepted on notification
        st_note, _, raw_note = _mcp_post(
            srv.mcp_url,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert st_note == 202
        assert raw_note == b""

        # Batch JSON-RPC requests -> 200 array
        st_batch, _, raw_batch = _mcp_post(
            srv.mcp_url,
            [
                {"jsonrpc": "2.0", "id": 10, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 11, "method": "resources/list"},
            ],
        )
        assert st_batch == 200
        batch_data = json.loads(raw_batch.decode("utf-8"))
        assert isinstance(batch_data, list) and len(batch_data) == 2
        assert batch_data[0]["id"] == 10
        assert batch_data[1]["id"] == 11

        # All-notification batch -> 202
        st_batch_note, _, raw_batch_note = _mcp_post(
            srv.mcp_url,
            [{"jsonrpc": "2.0", "method": "notifications/initialized"}],
        )
        assert st_batch_note == 202
        assert raw_batch_note == b""

        # Accept: text/event-stream (without application/json) -> SSE event response
        st_sse, hdr_sse, raw_sse = _mcp_post(
            srv.mcp_url,
            {"jsonrpc": "2.0", "id": 12, "method": "ping"},
            headers={"Accept": "text/event-stream"},
        )
        assert st_sse == 200
        assert hdr_sse["content-type"].startswith("text/event-stream")
        sse_text = raw_sse.decode("utf-8")
        assert sse_text.startswith("event: message\ndata: ")
        data_line = [ln for ln in sse_text.splitlines() if ln.startswith("data: ")][0]
        assert json.loads(data_line[6:])["id"] == 12

        # Accept: application/json, text/event-stream -> JSON response
        st_both, hdr_both, _ = _mcp_post(
            srv.mcp_url,
            {"jsonrpc": "2.0", "id": 13, "method": "ping"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert st_both == 200
        assert hdr_both["content-type"].startswith("application/json")


def test_http_mcp_chunked_and_max_body_bytes() -> None:
    mcp = JlcEdaMcpServer()
    with JlcEdaHttpMcpServer(
        mcp, host="127.0.0.1", port=0, require_auth=False, max_body_bytes=256
    ) as srv:
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode("utf-8")
        raw_req = (
            f"POST /mcp HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{srv.port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Connection: close\r\n\r\n"
            f"{len(body):x}\r\n"
        ).encode("ascii") + body + b"\r\n0\r\n\r\n"
        with socket.create_connection(("127.0.0.1", srv.port), timeout=5) as sock:
            sock.sendall(raw_req)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
        resp_body = b"".join(chunks).decode("utf-8").split("\r\n\r\n", 1)[1]
        assert json.loads(resp_body)["result"] == {}

        too_big = json.dumps({"jsonrpc": "2.0", "id": 8, "method": "ping", "params": {"p": "a" * 400}})
        st_413, _, _ = _mcp_post(srv.mcp_url, too_big)
        assert st_413 == 413


def test_http_mcp_get_sse_stream_and_clean_shutdown() -> None:
    mcp = JlcEdaMcpServer()
    srv = JlcEdaHttpMcpServer(mcp, host="127.0.0.1", port=0, auth_token="tok-sse")
    srv.start()
    try:
        # GET without Accept: text/event-stream -> 405
        st_405, hdr_405, _ = _http_request(
            "GET",
            srv.mcp_url,
            headers={"Authorization": "Bearer tok-sse", "Accept": "application/json"},
        )
        assert st_405 == 405
        assert "POST" in hdr_405["allow"]

        # GET with Accept: text/event-stream opens SSE and stops cleanly on srv.stop()
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
        conn.request(
            "GET",
            "/mcp",
            headers={
                "Authorization": "Bearer tok-sse",
                "Accept": "text/event-stream",
            },
        )
        resp = conn.getresponse()
        assert resp.status == 200
        assert resp.getheader("Content-Type", "").startswith("text/event-stream")
        first_line = resp.fp.readline().decode("utf-8")
        assert first_line == ": connected\n"

        t0 = time.monotonic()
        srv.stop()
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0
        assert srv.is_running is False
        conn.close()
    finally:
        if srv.is_running:
            srv.stop()


def test_http_mcp_concurrent_calls_do_not_serialize() -> None:
    class _ConcurrentBarrierMcpServer(JlcEdaMcpServer):
        def __init__(self) -> None:
            super().__init__()
            self.barrier = threading.Barrier(2, timeout=3.0)

        def handle_message(self, msg: Any) -> dict[str, Any] | None:
            if isinstance(msg, dict) and msg.get("method") == "ping":
                self.barrier.wait()
            return super().handle_message(msg)

    mcp = _ConcurrentBarrierMcpServer()
    with JlcEdaHttpMcpServer(mcp, host="127.0.0.1", port=0, require_auth=False) as srv:
        results: list[tuple[int, dict[str, Any]]] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def _worker(req_id: int) -> None:
            try:
                st, _, raw = _mcp_post(
                    srv.mcp_url, {"jsonrpc": "2.0", "id": req_id, "method": "ping"}
                )
                payload = json.loads(raw.decode("utf-8"))
                with lock:
                    results.append((st, payload))
            except BaseException as exc:  # pragma: no cover - diagnostic capture
                with lock:
                    errors.append(exc)

        t1 = threading.Thread(target=_worker, args=(101,))
        t2 = threading.Thread(target=_worker, args=(102,))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert not errors
        assert len(results) == 2
        assert all(st == 200 for st, _ in results)
        assert {payload["id"] for _, payload in results} == {101, 102}


# ---------------------------------------------------------------------------
# Milestone M2b: CLI / Module --http Entrypoint, Print Config & Subprocess E2E
# ---------------------------------------------------------------------------


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _spawn_http_subprocess(
    cmd: list[str],
    *,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.Popen[str]:
    env = os.environ.copy()
    env.pop("JLCEDA_MCP_TOKEN", None)
    env.pop("JLCEDA_BRIDGE_TOKEN", None)
    env.pop("JLCEDA_CUSTOM_PARTS_PATH", None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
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

    return subprocess.Popen(cmd, **popen_kwargs)


def _interrupt_http_subprocess(
    proc: subprocess.Popen[str], timeout: float = 8.0
) -> tuple[int, str, str]:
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
            f"HTTP MCP subprocess did not exit within {timeout}s.\n"
            f"stdout={stdout_rest!r}\nstderr={stderr_rest!r}"
        )
    return proc.returncode, stdout_rest, stderr_rest


def _read_first_line(proc: subprocess.Popen[str], timeout: float = 8.0) -> str:
    assert proc.stdout is not None
    box: list[str] = []
    errs: list[BaseException] = []

    def _reader() -> None:
        try:
            assert proc.stdout is not None
            line = proc.stdout.readline()
            if line:
                box.append(line)
        except BaseException as exc:  # pragma: no cover - diagnostic capture
            errs.append(exc)

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        _interrupt_http_subprocess(proc, timeout=3.0)
        raise AssertionError("Timed out waiting for startup line from HTTP MCP subprocess")
    if errs:
        raise AssertionError(f"Error reading startup line: {errs[0]}") from errs[0]
    if not box:
        rc, out, err = _interrupt_http_subprocess(proc, timeout=3.0)
        raise AssertionError(
            f"HTTP MCP subprocess exited before printing startup line (rc={rc}): out={out!r} err={err!r}"
        )
    return box[0]


def test_http_client_config_and_cli_print_config_never_leak_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp_secret = "super-secret-mcp-token-xyz"
    bridge_secret = "super-secret-bridge-token-abc"
    monkeypatch.setenv("JLCEDA_MCP_TOKEN", mcp_secret)
    monkeypatch.setenv("JLCEDA_BRIDGE_TOKEN", bridge_secret)

    # Helper method directly
    srv = JlcEdaMcpServer()
    cfg_auth = srv.http_client_config()
    entry_auth = cfg_auth["mcpServers"]["jlceda"]
    assert entry_auth["url"] == "http://127.0.0.1:8766/mcp"
    assert entry_auth["headers"]["Authorization"] == "Bearer ${JLCEDA_MCP_TOKEN}"

    cfg_noauth = srv.http_client_config(url="http://127.0.0.1:9000/custom", require_auth=False)
    assert cfg_noauth["mcpServers"]["jlceda"]["url"] == "http://127.0.0.1:9000/custom"
    assert "headers" not in cfg_noauth["mcpServers"]["jlceda"]

    # CLI: `jlceda mcp --http --print-config`
    runner = CliRunner()
    res_cli = runner.invoke(
        app,
        ["mcp", "--http", "--print-config"],
        env={
            "JLCEDA_MCP_TOKEN": mcp_secret,
            "JLCEDA_BRIDGE_TOKEN": bridge_secret,
            "NO_COLOR": "1",
        },
    )
    assert res_cli.exit_code == 0, res_cli.output
    assert mcp_secret not in res_cli.output
    assert bridge_secret not in res_cli.output
    parsed_cli = json.loads(res_cli.stdout)
    assert parsed_cli["mcpServers"]["jlceda"]["url"] == "http://127.0.0.1:8766/mcp"
    assert (
        parsed_cli["mcpServers"]["jlceda"]["headers"]["Authorization"]
        == "Bearer ${JLCEDA_MCP_TOKEN}"
    )

    # Module: `python -m jlceda.mcp_server --http --port 0 --no-auth --print-config`
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "jlceda.mcp_server",
            "--http",
            "--port",
            "0",
            "--no-auth",
            "--print-config",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={
            **os.environ,
            "JLCEDA_MCP_TOKEN": mcp_secret,
            "JLCEDA_BRIDGE_TOKEN": bridge_secret,
            "PYTHONUTF8": "1",
        },
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert mcp_secret not in proc.stdout and mcp_secret not in proc.stderr
    assert bridge_secret not in proc.stdout and bridge_secret not in proc.stderr
    parsed_mod = json.loads(proc.stdout)
    assert parsed_mod["mcpServers"]["jlceda"]["url"] == "http://127.0.0.1:0/mcp"
    assert "headers" not in parsed_mod["mcpServers"]["jlceda"]


def test_cli_mcp_http_validation_errors() -> None:
    runner = CliRunner()
    for bad_args in (
        ["mcp", "--http", "--no-auth", "--allow-remote"],
        ["mcp", "--http", "--host", "0.0.0.0"],
        ["mcp", "--http", "--auth-token", "   "],
        ["mcp", "--list-tools", "--print-config"],
        ["mcp", "--http", "--path", "/health"],
    ):
        res = runner.invoke(app, bad_args, env={"NO_COLOR": "1"})
        assert res.exit_code != 0, f"Expected non-zero exit for {bad_args}"


def test_module_http_subprocess_auth_tools_persistence_and_shutdown(tmp_path: Path) -> None:
    port = _free_tcp_port()
    token = "subproc-mcp-secret-2026"
    custom_parts_file = tmp_path / "custom_parts.json"
    out_epro2 = tmp_path / "LCEDA-Pro" / "projects" / "http_qfn_demo.epro2"
    out_epro2.parent.mkdir(parents=True)

    proc = _spawn_http_subprocess(
        [
            sys.executable,
            "-m",
            "jlceda.mcp_server",
            "--http",
            "--port",
            str(port),
            "--auth-token",
            token,
            "--custom-parts-file",
            str(custom_parts_file),
            "--json",
        ]
    )
    listening_line = ""
    try:
        listening_line = _read_first_line(proc)
        listening = json.loads(listening_line)
        assert listening["event"] == "listening"
        assert listening["port"] == port
        assert listening["auth_enabled"] is True
        assert "generated_auth_token" not in listening
        assert token not in listening_line

        base_url = listening["url"]
        mcp_url = listening["mcp_url"]
        assert mcp_url == f"http://127.0.0.1:{port}/mcp"

        # 1. /health works without auth and never leaks token
        st_h, _, raw_h = _http_request("GET", f"{base_url}/health")
        assert st_h == 200
        assert token not in raw_h.decode("utf-8")
        assert json.loads(raw_h.decode("utf-8"))["ok"] is True

        # 2. Unauthenticated or wrong Bearer token -> 401
        st_401_missing, _, _ = _mcp_post(mcp_url, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert st_401_missing == 401
        st_401_bad, _, _ = _mcp_post(
            mcp_url,
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            token="wrong-secret",
        )
        assert st_401_bad == 401

        # 3. Initialize session with valid Bearer token -> 200 + Mcp-Session-Id
        st_init, hdr_init, _ = _mcp_post(
            mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            },
            token=token,
        )
        assert st_init == 200
        sid = hdr_init["mcp-session-id"]

        # 4. Call jlceda_define_part over real HTTP
        qfn_pins = [
            {
                "number": str(i),
                "name": "VCC" if i == 1 else ("SIG_A" if i == 2 else f"IO{i}"),
                "electrical_type": "POWER_IN" if i == 1 else "PASSIVE",
                "side": "left" if i <= 12 else "right",
            }
            for i in range(1, 25)
        ] + [{"number": "EP", "name": "GND", "electrical_type": "POWER_IN", "side": "bottom"}]
        st_def, _, raw_def = _mcp_post(
            mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "jlceda_define_part",
                    "arguments": {
                        "name": "HTTP_QFN24_IC",
                        "pins": qfn_pins,
                        "footprint_template": "QFN-24",
                        "exposed_pad": True,
                    },
                },
            },
            token=token,
            session_id=sid,
        )
        assert st_def == 200
        def_resp = json.loads(raw_def.decode("utf-8"))["result"]
        assert def_resp["isError"] is False, def_resp
        assert custom_parts_file.is_file()

        # 5. Call jlceda_create_project using custom part over real HTTP
        st_create, _, raw_create = _mcp_post(
            mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "jlceda_create_project",
                    "arguments": {
                        "output_path": str(out_epro2),
                        "name": "HttpQfnBoard",
                        "board_width_mm": 45.0,
                        "board_height_mm": 35.0,
                        "components": [
                            {"designator": "U1", "part": "HTTP_QFN24_IC"},
                            {"designator": "R1", "part": "R_0603", "value": "1k"},
                        ],
                        "connections": [
                            {"net": "VCC_3V3", "pins": [["U1", "1"]]},
                            {"net": "NET_SIG", "pins": [["U1", "2"], ["R1", "1"]]},
                            {"net": "GND", "pins": [["U1", "EP"], ["R1", "2"]]},
                        ],
                        "auto_place": True,
                        "auto_route": True,
                    },
                },
            },
            token=token,
            session_id=sid,
        )
        assert st_create == 200
        create_resp = json.loads(raw_create.decode("utf-8"))["result"]
        assert create_resp["isError"] is False, create_resp
        create_payload = json.loads(create_resp["content"][0]["text"])
        assert create_payload["ok"] is True
        assert create_payload["desktop_import_ready"] is True
        assert create_payload["erc_errors"] == 0
        assert create_payload["drc_errors"] == 0
        assert create_payload["remaining_airwires"] == 0
        assert out_epro2.is_file()
    finally:
        rc, stdout_rest, stderr_rest = _interrupt_http_subprocess(proc)

    assert rc == 0, f"stderr={stderr_rest!r}"
    combined = listening_line + "\n" + stdout_rest + "\n" + stderr_rest
    assert token not in combined
    stopped_events = [json.loads(ln) for ln in stdout_rest.splitlines() if ln.strip()]
    assert any(evt.get("event") == "stopped" for evt in stopped_events)


def test_cli_mcp_http_subprocess_autogenerated_token_and_clean_shutdown() -> None:
    proc = _spawn_http_subprocess(
        [
            sys.executable,
            "-m",
            "jlceda.cli",
            "mcp",
            "--http",
            "--port",
            "0",
            "--json",
        ]
    )
    try:
        listening_line = _read_first_line(proc)
        listening = json.loads(listening_line)
        assert listening["event"] == "listening"
        assert listening["auth_enabled"] is True
        gen_token = listening.get("generated_auth_token")
        assert isinstance(gen_token, str) and len(gen_token) >= 32
        mcp_url = listening["mcp_url"]

        st_401, _, _ = _mcp_post(mcp_url, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert st_401 == 401

        st_200, _, raw_200 = _mcp_post(
            mcp_url,
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            token=gen_token,
        )
        assert st_200 == 200
        assert json.loads(raw_200.decode("utf-8"))["result"] == {}
    finally:
        rc, stdout_rest, stderr_rest = _interrupt_http_subprocess(proc)

    assert rc == 0, f"stderr={stderr_rest!r}"
    stopped_events = [json.loads(ln) for ln in stdout_rest.splitlines() if ln.strip()]
    assert any(evt.get("event") == "stopped" for evt in stopped_events)
