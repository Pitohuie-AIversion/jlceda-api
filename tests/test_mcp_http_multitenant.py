"""Multi-user auth, RBAC, workspace sandboxing, host/origin guards, rate limiting, audit & TLS tests."""

from __future__ import annotations

import json
import os
import shutil
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from jlceda.cli import app
from jlceda.core.errors import ValidationError
from jlceda.mcp_auth import (
    ApiKeyStore,
    JlcEdaAuthUser,
    enforce_workspace_sandbox,
    generate_user_entry,
    hash_api_token,
    init_users_config_file,
    required_scope_for_tool,
)
from jlceda.mcp_http import JlcEdaHttpMcpServer
from jlceda.mcp_server import JlcEdaMcpServer


def _http_req(
    method: str,
    url: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data: bytes | None = None
    req_headers = dict(headers or {})
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0, context=ssl_context) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def _call_mcp(
    url: str,
    payload: dict[str, Any],
    *,
    token: str | None = None,
    session_id: str | None = None,
    headers: dict[str, str] | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    req_headers: dict[str, str] = {"Content-Type": "application/json"}
    if token is not None:
        req_headers["Authorization"] = f"Bearer {token}"
    if session_id is not None:
        req_headers["Mcp-Session-Id"] = session_id
    if headers:
        req_headers.update(headers)
    status, resp_hdrs, raw = _http_req(
        "POST", url, body=payload, headers=req_headers, ssl_context=ssl_context
    )
    parsed = json.loads(raw.decode("utf-8")) if raw else {}
    return status, resp_hdrs, parsed


def test_api_key_store_hashed_pbkdf2_revocation_expiry_and_plaintext_rejection(
    tmp_path: Path,
) -> None:
    # Plaintext token fields must be rejected
    bad_cfg = tmp_path / "bad_users.json"
    bad_cfg.write_text(
        json.dumps(
            {
                "version": 1,
                "users": [{"user_id": "bad", "token": "plaintext-secret", "scopes": ["read"]}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="plaintext"):
        ApiKeyStore.from_json_file(bad_cfg)

    alice_tok, alice_entry = generate_user_entry(
        "alice",
        scopes=["read", "design"],
        workspace_root=str(tmp_path / "alice"),
        expires_at="2099-01-01T00:00:00Z",
        algorithm="sha256",
    )
    bob_tok, bob_entry = generate_user_entry(
        "bob",
        scopes=["read"],
        algorithm="pbkdf2_sha256",
    )
    revoked_tok, revoked_entry = generate_user_entry("charlie", scopes=["read"])
    revoked_entry["revoked"] = True
    expired_tok, expired_entry = generate_user_entry(
        "dave", scopes=["read"], expires_at=time.time() - 10.0
    )

    cfg_path = tmp_path / "users.json"
    cfg_path.write_text(
        json.dumps(
            {"version": 1, "users": [alice_entry, bob_entry, revoked_entry, expired_entry]}
        ),
        encoding="utf-8",
    )
    # File must never hold raw tokens
    cfg_text = cfg_path.read_text(encoding="utf-8")
    for secret in (alice_tok, bob_tok, revoked_tok, expired_tok):
        assert secret not in cfg_text

    store = ApiKeyStore.from_json_file(cfg_path)
    user_a, reason_a = store.authenticate(alice_tok)
    assert user_a is not None and user_a.user_id == "alice" and reason_a == "ok"
    assert alice_tok not in repr(user_a)
    assert user_a.token_sha256 not in json.dumps(user_a.to_public_dict())

    user_b, reason_b = store.authenticate(bob_tok)
    assert user_b is not None and user_b.user_id == "bob" and reason_b == "ok"
    assert bob_entry["token_sha256"].startswith("pbkdf2_sha256$")

    assert store.authenticate(revoked_tok) == (None, "revoked")
    assert store.authenticate(expired_tok) == (None, "expired")
    assert store.authenticate("not-a-valid-token") == (None, "invalid")
    assert store.authenticate("") == (None, "missing")

    # Reload picks up newly revoked user
    alice_entry["revoked"] = True
    cfg_path.write_text(json.dumps({"version": 1, "users": [alice_entry]}), encoding="utf-8")
    assert store.reload() == 1
    assert store.authenticate(alice_tok) == (None, "revoked")


def test_required_scope_dynamic_rules() -> None:
    assert required_scope_for_tool("jlceda_catalog") == "read"
    assert required_scope_for_tool("jlceda_fetch_lcsc_part", {"lcsc_part": "C25804"}) == "read"
    assert (
        required_scope_for_tool(
            "jlceda_fetch_lcsc_part", {"lcsc_part": "C25804", "import_to_custom_library": True}
        )
        == "design"
    )
    assert required_scope_for_tool("jlceda_quote_bom", {"project_path": "a.epro"}) == "read"
    assert (
        required_scope_for_tool(
            "jlceda_quote_bom", {"project_path": "a.epro", "output_csv": "out.csv"}
        )
        == "mfg"
    )
    assert required_scope_for_tool("jlceda_export_and_verify_mfg", {"verify_only": True}) == "read"
    assert required_scope_for_tool("jlceda_export_and_verify_mfg", {"verify_only": False}) == "mfg"
    assert required_scope_for_tool("jlceda_export_step", {}) == "mfg"
    assert required_scope_for_tool("jlceda_export_viewer", {}) == "mfg"
    assert required_scope_for_tool("jlceda_export_sch_viewer", {}) == "mfg"
    assert required_scope_for_tool("jlceda_live_desktop", {"action": "ping"}) == "live"


def test_workspace_sandbox_relative_traversal_absolute_and_symlink(tmp_path: Path) -> None:
    root = tmp_path / "tenant_a"
    outside = tmp_path / "tenant_b"
    root.mkdir()
    outside.mkdir()
    secret_file = outside / "secret.epro"
    secret_file.write_text("secret", encoding="utf-8")

    # Relative paths resolve strictly inside workspace_root
    ok = enforce_workspace_sandbox(
        root, {"output_path": "boards/demo.epro2", "project_path": "src/in.epro"}
    )
    assert Path(ok["output_path"]) == (root / "boards/demo.epro2").resolve(strict=False)
    assert Path(ok["project_path"]) == (root / "src/in.epro").resolve(strict=False)

    # Traversal and external absolute path rejected
    with pytest.raises(ValidationError, match="workspace_root"):
        enforce_workspace_sandbox(root, {"output_path": "../tenant_b/pwn.epro"})
    with pytest.raises(ValidationError, match="workspace_root"):
        enforce_workspace_sandbox(root, {"project_path": str(secret_file)})
    with pytest.raises(ValidationError, match="null byte"):
        enforce_workspace_sandbox(root, {"project_path": "ok\x00.epro"})
    with pytest.raises(ValidationError, match="tilde"):
        enforce_workspace_sandbox(root, {"project_path": "~/secret.epro"})

    # Symlink escaping workspace_root rejected (skip cleanly on Windows without symlink privilege)
    link = root / "escape_link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink privilege unavailable on this host")
    with pytest.raises(ValidationError, match="workspace_root"):
        enforce_workspace_sandbox(root, {"project_path": str(link / "secret.epro")})


def test_multitenant_rbac_session_isolation_sandbox_and_audit_redaction(tmp_path: Path) -> None:
    alice_ws = tmp_path / "ws_alice"
    bob_ws = tmp_path / "ws_bob"
    alice_ws.mkdir()
    bob_ws.mkdir()
    audit_path = tmp_path / "audit.jsonl"

    alice_tok = "alice-secret-token-2026-xyz"
    bob_tok = "bob-secret-token-2026-abc"
    store = ApiKeyStore.from_users(
        [
            JlcEdaAuthUser(
                user_id="alice",
                key_id="alice-k1",
                token_sha256=hash_api_token(alice_tok),
                scopes=frozenset({"read", "design"}),
                workspace_root=alice_ws,
                rate_limit_rpm=50,
            ),
            JlcEdaAuthUser(
                user_id="bob",
                key_id="bob-k1",
                token_sha256=hash_api_token(bob_tok),
                scopes=frozenset({"read"}),
                workspace_root=bob_ws,
                rate_limit_rpm=50,
            ),
        ]
    )

    mcp = JlcEdaMcpServer()
    with JlcEdaHttpMcpServer(
        mcp,
        host="127.0.0.1",
        port=0,
        auth_store=store,
        audit_log_path=audit_path,
    ) as srv:
        # /health reports multi_user without leaking secrets
        st_h, hdr_h, raw_h = _http_req("GET", f"{srv.url}/health")
        assert st_h == 200
        assert hdr_h.get("x-content-type-options") == "nosniff"
        health = json.loads(raw_h.decode("utf-8"))
        assert health["auth_mode"] == "multi_user"
        assert alice_tok not in raw_h.decode("utf-8")

        # Bob (read-only) sees fewer tools than Alice (read+design), neither sees live/mfg-only
        st_lt_b, _, lt_b = _call_mcp(
            srv.mcp_url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=bob_tok
        )
        assert st_lt_b == 200
        bob_tools = {t["name"] for t in lt_b["result"]["tools"]}
        assert "jlceda_catalog" in bob_tools
        assert "jlceda_create_project" not in bob_tools
        assert "jlceda_live_desktop" not in bob_tools
        assert "jlceda_export_step" not in bob_tools
        assert "jlceda_export_viewer" not in bob_tools
        assert "jlceda_export_sch_viewer" not in bob_tools

        st_lt_a, _, lt_a = _call_mcp(
            srv.mcp_url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, token=alice_tok
        )
        assert st_lt_a == 200
        alice_tools = {t["name"] for t in lt_a["result"]["tools"]}
        assert "jlceda_create_project" in alice_tools
        assert "jlceda_define_part" in alice_tools
        assert "jlceda_live_desktop" not in alice_tools
        assert "jlceda_export_viewer" not in alice_tools
        assert "jlceda_export_sch_viewer" not in alice_tools

        # Bob cannot call design or mfg tools -> 403
        st_forbid, _, err_forbid = _call_mcp(
            srv.mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "jlceda_define_part", "arguments": {"name": "X", "pins": []}},
            },
            token=bob_tok,
        )
        assert st_forbid == 403
        assert err_forbid["error"]["code"] == -32003

        st_forbid_view, _, err_forbid_view = _call_mcp(
            srv.mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 301,
                "method": "tools/call",
                "params": {
                    "name": "jlceda_export_viewer",
                    "arguments": {"project_path": "a.epro", "output_path": "a.html"},
                },
            },
            token=bob_tok,
        )
        assert st_forbid_view == 403
        assert err_forbid_view["error"]["code"] == -32003

        # Alice creates session -> Bob CANNOT hijack or DELETE Alice's session (403)
        st_init, hdr_init, _ = _call_mcp(
            srv.mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            },
            token=alice_tok,
        )
        assert st_init == 200
        alice_sid = hdr_init["mcp-session-id"]

        st_hijack, _, _ = _call_mcp(
            srv.mcp_url,
            {"jsonrpc": "2.0", "id": 5, "method": "ping"},
            token=bob_tok,
            session_id=alice_sid,
        )
        assert st_hijack == 403

        st_del_hijack, _, _ = _http_req(
            "DELETE",
            srv.mcp_url,
            headers={"Authorization": f"Bearer {bob_tok}", "Mcp-Session-Id": alice_sid},
        )
        assert st_del_hijack == 403

        # Alice CANNOT write outside alice_ws (403 SANDBOX_VIOLATION)
        st_esc, _, esc_body = _call_mcp(
            srv.mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "jlceda_create_project",
                    "arguments": {
                        "output_path": str(bob_ws / "stolen.epro2"),
                        "name": "Escape",
                        "components": [{"designator": "R1", "part": "R_0603"}],
                    },
                },
            },
            token=alice_tok,
            session_id=alice_sid,
        )
        assert st_esc == 403
        assert "workspace_root" in esc_body["error"]["message"]
        assert not (bob_ws / "stolen.epro2").exists()

        # Alice CAN write using a relative path inside her own workspace
        st_ok, _, ok_body = _call_mcp(
            srv.mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "jlceda_create_project",
                    "arguments": {
                        "output_path": "boards/alice_led.epro2",
                        "name": "AliceLED",
                        "components": [
                            {"designator": "R1", "part": "R_0603", "value": "1k"},
                            {"designator": "D1", "part": "LED_0603"},
                        ],
                        "connections": [
                            {"net": "VCC_3V3", "pins": [["R1", "1"]]},
                            {"net": "LED_A", "pins": [["R1", "2"], ["D1", "1"]]},
                            {"net": "GND", "pins": [["D1", "2"]]},
                        ],
                    },
                },
            },
            token=alice_tok,
            session_id=alice_sid,
        )
        assert st_ok == 200
        assert ok_body["result"]["isError"] is False
        assert (alice_ws / "boards" / "alice_led.epro2").is_file()

        # Alice's custom parts are isolated inside alice_ws/.jlceda/custom_parts.json
        st_def, _, def_body = _call_mcp(
            srv.mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "jlceda_define_part",
                    "arguments": {
                        "name": "ALICE_ONLY_PART",
                        "pins": [{"number": "1", "name": "A"}],
                        "footprint_template": "0603_SMD",
                    },
                },
            },
            token=alice_tok,
            session_id=alice_sid,
        )
        assert st_def == 200 and def_body["result"]["isError"] is False
        assert (alice_ws / ".jlceda" / "custom_parts.json").is_file()

        st_bob_search, _, bob_search = _call_mcp(
            srv.mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "jlceda_search_parts", "arguments": {"query": "ALICE_ONLY_PART"}},
            },
            token=bob_tok,
        )
        assert st_bob_search == 200
        bob_parts = json.loads(bob_search["result"]["content"][0]["text"])["parts"]
        assert bob_parts == []

    # Audit log captures events and NEVER leaks raw tokens or secret argument values
    audit_text = audit_path.read_text(encoding="utf-8")
    assert alice_tok not in audit_text
    assert bob_tok not in audit_text
    assert "ALICE_ONLY_PART" not in audit_text
    events = [json.loads(line) for line in audit_text.splitlines() if line.strip()]
    event_names = {e["event"] for e in events}
    assert {"tool_forbidden", "session_hijack_denied", "sandbox_denied", "rpc_call"} <= event_names


def test_mfg_scoped_user_can_export_viewer_within_workspace_sandbox(tmp_path: Path) -> None:
    carol_ws = tmp_path / "ws_carol"
    outside_ws = tmp_path / "ws_outside"
    carol_ws.mkdir()
    outside_ws.mkdir()

    carol_tok = "carol-mfg-token-2026-xyz"
    store = ApiKeyStore.from_users(
        [
            JlcEdaAuthUser(
                user_id="carol",
                key_id="carol-k1",
                token_sha256=hash_api_token(carol_tok),
                scopes=frozenset({"read", "design", "mfg"}),
                workspace_root=carol_ws,
                rate_limit_rpm=50,
            )
        ]
    )

    mcp = JlcEdaMcpServer()
    with JlcEdaHttpMcpServer(mcp, host="127.0.0.1", port=0, auth_store=store) as srv:
        st_lt, _, lt = _call_mcp(
            srv.mcp_url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=carol_tok
        )
        assert st_lt == 200
        carol_tools = {t["name"] for t in lt["result"]["tools"]}
        assert "jlceda_export_viewer" in carol_tools
        assert "jlceda_export_sch_viewer" in carol_tools

        st_cr, _, cr = _call_mcp(
            srv.mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "jlceda_create_project",
                    "arguments": {
                        "output_path": "proj.epro",
                        "name": "CarolProj",
                        "components": [{"designator": "R1", "part": "R_0603"}],
                    },
                },
            },
            token=carol_tok,
        )
        assert st_cr == 200 and cr["result"]["isError"] is False

        # Sandbox blocks writing viewer HTML outside carol_ws
        st_esc, _, esc_body = _call_mcp(
            srv.mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "jlceda_export_viewer",
                    "arguments": {
                        "project_path": "proj.epro",
                        "output_path": str(outside_ws / "escape.html"),
                    },
                },
            },
            token=carol_tok,
        )
        assert st_esc == 403
        assert "workspace_root" in esc_body["error"]["message"]
        assert not (outside_ws / "escape.html").exists()

        # Exporting inside carol_ws succeeds
        st_ok, _, ok_body = _call_mcp(
            srv.mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "jlceda_export_viewer",
                    "arguments": {
                        "project_path": "proj.epro",
                        "output_path": "out/viewer.html",
                    },
                },
            },
            token=carol_tok,
        )
        assert st_ok == 200
        assert ok_body["result"]["isError"] is False
        assert (carol_ws / "out" / "viewer.html").is_file()


def test_allowed_origins_allowed_hosts_and_rate_limiting() -> None:
    tok = "hardened-token-2026-999"
    mcp = JlcEdaMcpServer()
    with JlcEdaHttpMcpServer(
        mcp,
        host="127.0.0.1",
        port=0,
        allow_remote=True,
        auth_token=tok,
        allowed_origins=["https://app.example.com"],
        allowed_hosts=["mcp.example.com", "*.internal.example"],
        rate_limit_rpm=2,
    ) as srv:
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

        # Disallowed Host header rejected (DNS rebinding guard)
        st_bad_host, _, _ = _call_mcp(
            srv.mcp_url, ping, token=tok, headers={"Host": "evil.attacker.com"}
        )
        assert st_bad_host == 403

        # Disallowed Origin rejected (no blind reflection even in allow_remote=True)
        st_bad_origin, hdr_bad_o, _ = _call_mcp(
            srv.mcp_url,
            ping,
            token=tok,
            headers={"Host": "mcp.example.com", "Origin": "https://evil.example.com"},
        )
        assert st_bad_origin == 403
        assert "access-control-allow-origin" not in hdr_bad_o

        # First 2 allowed requests succeed (exact host + wildcard subdomain + allowed origin)
        st_1, hdr_1, _ = _call_mcp(
            srv.mcp_url,
            ping,
            token=tok,
            headers={"Host": "mcp.example.com:443", "Origin": "https://app.example.com"},
        )
        assert st_1 == 200
        assert hdr_1["access-control-allow-origin"] == "https://app.example.com"

        st_2, _, _ = _call_mcp(
            srv.mcp_url,
            ping,
            token=tok,
            headers={"Host": "api.internal.example"},
        )
        assert st_2 == 200

        # 3rd request within window hits rate limit -> 429 + Retry-After
        st_3, hdr_3, body_3 = _call_mcp(
            srv.mcp_url,
            ping,
            token=tok,
            headers={"Host": "mcp.example.com"},
        )
        assert st_3 == 429
        assert int(hdr_3["retry-after"]) >= 1
        assert body_3["error"]["code"] == -32029


def test_remote_mode_without_origin_allowlist_does_not_reflect_arbitrary_origin() -> None:
    tok = "remote-no-origin-list-2026"
    mcp = JlcEdaMcpServer()
    with JlcEdaHttpMcpServer(
        mcp, host="127.0.0.1", port=0, allow_remote=True, auth_token=tok
    ) as srv:
        st, hdrs, _ = _call_mcp(
            srv.mcp_url,
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            token=tok,
            headers={"Origin": "https://arbitrary-browser.example"},
        )
        assert st == 200
        assert "access-control-allow-origin" not in hdrs


def test_cli_init_users_and_validation_errors(tmp_path: Path) -> None:
    runner = CliRunner()
    users_file = tmp_path / "users.json"
    res = runner.invoke(
        app,
        ["mcp", "--init-users", str(users_file), "--json"],
        env={"NO_COLOR": "1"},
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["event"] == "users_initialized"
    raw_token = data["generated_admin_token"]
    assert raw_token not in users_file.read_text(encoding="utf-8")

    # Refuses to overwrite existing file
    res_dup = runner.invoke(
        app, ["mcp", "--init-users", str(users_file)], env={"NO_COLOR": "1"}
    )
    assert res_dup.exit_code != 0

    # Refuses invalid flag combos
    for bad in (
        ["mcp", "--http", "--auth-config", str(users_file), "--no-auth"],
        ["mcp", "--http", "--auth-config", str(users_file), "--auth-token", "abc123456789"],
    ):
        r = runner.invoke(app, bad, env={"NO_COLOR": "1"})
        assert r.exit_code != 0

    # Prints https config check passes cleanly via --auth-config --print-config
    res_cfg = runner.invoke(
        app,
        ["mcp", "--http", "--auth-config", str(users_file), "--print-config"],
        env={"NO_COLOR": "1"},
    )
    assert res_cfg.exit_code == 0, res_cfg.output
    assert raw_token not in res_cfg.output


def test_native_tls_smoke_when_openssl_available(tmp_path: Path) -> None:
    openssl_bin = shutil.which("openssl")
    if openssl_bin is None:
        pytest.skip("openssl not installed on this host")
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    proc = subprocess.run(
        [
            openssl_bin,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"openssl cert generation failed: {proc.stderr}")

    tok = "tls-smoke-token-2026-abc"
    ctx = ssl._create_unverified_context()
    mcp = JlcEdaMcpServer()
    with JlcEdaHttpMcpServer(
        mcp,
        host="127.0.0.1",
        port=0,
        auth_token=tok,
        tls_certfile=cert_path,
        tls_keyfile=key_path,
    ) as srv:
        assert srv.tls_enabled is True
        assert srv.url.startswith("https://127.0.0.1:")
        st_h, _, raw_h = _http_req("GET", f"{srv.url}/health", ssl_context=ctx)
        assert st_h == 200
        assert json.loads(raw_h.decode("utf-8"))["tls_enabled"] is True

        st_p, _, body_p = _call_mcp(
            srv.mcp_url,
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            token=tok,
            ssl_context=ctx,
        )
        assert st_p == 200
        assert body_p["result"] == {}
