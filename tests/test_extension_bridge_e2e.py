"""Cross-stack E2E tests bridging Python `SYS_RpcServer` and EasyEDA Pro extension v0.1.7."""

from __future__ import annotations

import http.client
import json
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import pytest

from jlceda import EdaAPI
from jlceda.live.client import LiveEdaClient
from jlceda.live.models import mm_to_pcb_mil, mm_to_sch_coord
from jlceda.sys.rpc_server import SYS_RpcServer
from tests.live_stub import LiveDesktopStub

REPO_ROOT = Path(__file__).resolve().parent.parent
EXT_DIR = REPO_ROOT / "extension" / "easyeda-pro-bridge"
MANIFEST_PATH = EXT_DIR / "extension.json"
DIST_ENTRY_PATH = EXT_DIR / "dist" / "index.js"
PACK_SCRIPT_PATH = EXT_DIR / "scripts" / "pack_eext.py"
TEST_RUNNER_PATH = EXT_DIR / "scripts" / "run_tests.mjs"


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


def test_extension_bridge_e2e_unauthenticated_rpc_actions() -> None:
    api = EdaAPI()
    with SYS_RpcServer(api.sys_Bridge, host="127.0.0.1", port=0) as srv:
        h_code, h_raw = _http_get(f"{srv.url}/health")
        assert h_code == 200
        health = json.loads(h_raw)
        assert health["ok"] is True
        for method in ("sys.get_version", "eda.verify_manifest", "eda.catalog", "lib.search"):
            assert method in health["methods"]

        # 1. sys.get_version
        c_ver, r_ver = _http_post_json(
            f"{srv.url}/rpc",
            {"jsonrpc": "2.0", "id": 1, "method": "sys.get_version", "params": {}},
        )
        assert c_ver == 200
        assert json.loads(r_ver)["result"] == api.sys_Environment.get_version()

        # 2. eda.verify_manifest
        c_man, r_man = _http_post_json(
            f"{srv.url}/rpc",
            {"jsonrpc": "2.0", "id": 2, "method": "eda.verify_manifest", "params": {"strict": True}},
        )
        assert c_man == 200
        man_res = json.loads(r_man)["result"]
        assert man_res["ok"] is True
        assert man_res["verified_entries"] == man_res["total_entries"]
        assert man_res["stubs"] == []

        # 3. eda.catalog
        c_cat, r_cat = _http_post_json(
            f"{srv.url}/rpc",
            {"jsonrpc": "2.0", "id": 3, "method": "eda.catalog", "params": {}},
        )
        assert c_cat == 200
        cat_res = json.loads(r_cat)["result"]
        assert isinstance(cat_res, list) and len(cat_res) > 0
        assert all("domain" in entry for entry in cat_res)

        # 4. lib.search (used by extension searchComponentLibrary)
        c_lib, r_lib = _http_post_json(
            f"{srv.url}/rpc",
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "lib.search",
                "params": {"query": "R_0603", "limit": 15},
            },
        )
        assert c_lib == 200
        lib_res = json.loads(r_lib)["result"]
        assert isinstance(lib_res, list) and len(lib_res) >= 1
        first_dev = lib_res[0]
        assert "name" in first_dev
        assert "classification" in first_dev
        assert "footprint_uuid" in first_dev
        assert isinstance(first_dev.get("pin_map"), dict)


def test_extension_bridge_e2e_token_auth_and_reverse_canvas_channel() -> None:
    token = "e2e-bridge-token-555"
    auth_headers = {"Authorization": f"Bearer {token}"}
    wrong_headers = {"Authorization": "Bearer wrong-token"}

    api = EdaAPI()
    with SYS_RpcServer(api.sys_Bridge, host="127.0.0.1", port=0, token=token) as srv:
        h_code, h_raw = _http_get(f"{srv.url}/health")
        assert h_code == 200
        assert json.loads(h_raw)["ok"] is True

        rpc_req = {"jsonrpc": "2.0", "id": 10, "method": "sys.get_version", "params": {}}
        assert _http_post_json(f"{srv.url}/rpc", rpc_req)[0] == 401
        assert _http_post_json(f"{srv.url}/rpc", rpc_req, headers=wrong_headers)[0] == 401
        c_ok, r_ok = _http_post_json(f"{srv.url}/rpc", rpc_req, headers=auth_headers)
        assert c_ok == 200
        assert json.loads(r_ok)["result"] == api.sys_Environment.get_version()

        # /canvas/poll auth checks
        assert _http_get(f"{srv.url}/canvas/poll?wait=0")[0] == 401
        assert _http_get(f"{srv.url}/canvas/poll?wait=0", headers=wrong_headers)[0] == 401
        assert _http_get(f"{srv.url}/canvas/poll?wait=0", headers=auth_headers)[0] == 204

        # /canvas/result auth + 404 checks
        unk_payload = {"id": "nonexistent-cmd", "ok": True, "result": None}
        assert _http_post_json(f"{srv.url}/canvas/result", unk_payload)[0] == 401
        assert _http_post_json(f"{srv.url}/canvas/result", unk_payload, headers=auth_headers)[0] == 404

        # Full reverse canvas roundtrip with Bearer auth
        def _extension_worker() -> None:
            p_code, p_raw = _http_get(f"{srv.url}/canvas/poll?wait=2", headers=auth_headers)
            assert p_code == 200
            cmd = json.loads(p_raw)
            assert cmd["action"] == "ping"
            res_code, _ = _http_post_json(
                f"{srv.url}/canvas/result",
                {
                    "id": cmd["id"],
                    "ok": True,
                    "result": {"ok": True, "client": "easyeda-pro", "has_eda": True},
                },
                headers=auth_headers,
            )
            assert res_code == 200

        worker = threading.Thread(target=_extension_worker, daemon=True)
        worker.start()
        canvas_result = srv.enqueue_canvas_command("ping", {}, timeout=3.0)
        worker.join(timeout=2.0)
        assert canvas_result == {"ok": True, "client": "easyeda-pro", "has_eda": True}


def test_extension_manifest_bundle_ts_tests_and_eext_package(tmp_path: Path) -> None:
    node_exe = shutil.which("node")
    if node_exe is None:
        pytest.skip("Node.js not available in PATH")

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest["version"] == "0.1.7"
    seen_ids: set[str] = set()
    register_fns: set[str] = set()
    for env in ("home", "sch", "pcb"):
        groups = manifest["headerMenus"][env]
        assert len(groups) >= 1
        for group in groups:
            assert group["id"] not in seen_ids
            seen_ids.add(group["id"])
            for item in group["menuItems"]:
                assert item["id"] not in seen_ids
                seen_ids.add(item["id"])
                register_fns.add(item["registerFn"])
    assert len(register_fns) == 12

    assert DIST_ENTRY_PATH.is_file(), f"Missing built bundle: {DIST_ENTRY_PATH}"
    bundle_text = DIST_ENTRY_PATH.read_text(encoding="utf-8")
    enum_leaks = re.findall(r"\b(?:ESYS_|EDMT_|ELIB_|ESCH_|EPCB_)[A-Za-z0-9_]+\b", bundle_text)
    assert enum_leaks == [], f"Unexpected ambient enum references in dist/index.js: {enum_leaks}"

    # Run extension unit/integration tests (`node scripts/run_tests.mjs`)
    ts_proc = subprocess.run(
        [node_exe, str(TEST_RUNNER_PATH)],
        cwd=str(EXT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert ts_proc.returncode == 0, f"stdout:\n{ts_proc.stdout}\nstderr:\n{ts_proc.stderr}"

    # Package .eext archive into tmp_path (never overwrite the tracked archive) and verify contents
    eext_path = tmp_path / "packed" / f"{manifest['name']}-{manifest['version']}.eext"
    pack_proc = subprocess.run(
        [sys.executable, str(PACK_SCRIPT_PATH), str(eext_path)],
        cwd=str(EXT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert pack_proc.returncode == 0, f"stdout:\n{pack_proc.stdout}\nstderr:\n{pack_proc.stderr}"

    assert eext_path.is_file(), f"Expected .eext archive not created: {eext_path}"
    with zipfile.ZipFile(eext_path, "r") as zf:
        assert zf.testzip() is None
        names = set(zf.namelist())
        assert {"extension.json", "dist/index.js"}.issubset(names)
        packed_manifest = json.loads(zf.read("extension.json").decode("utf-8"))
        assert packed_manifest == manifest
        assert zf.read("dist/index.js") == DIST_ENTRY_PATH.read_bytes().replace(b"\r\n", b"\n")


def _load_pack_module() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("jlceda_pack_eext", PACK_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pack_eext_is_deterministic_lf_normalized_and_crlf_checkout_safe(tmp_path: Path) -> None:
    if not DIST_ENTRY_PATH.is_file():
        pytest.skip("dist/index.js not built (run `npm run build`)")
    pack_mod = _load_pack_module()

    first = pack_mod.pack(EXT_DIR, tmp_path / "a" / "first.eext")
    second = pack_mod.pack(EXT_DIR, tmp_path / "b" / "second.eext")
    assert first.read_bytes() == second.read_bytes(), "pack_eext output must be reproducible"

    with zipfile.ZipFile(first) as zf:
        assert zf.namelist() == ["extension.json", "dist/index.js", "README.md"]
        for info in zf.infolist():
            assert info.date_time == (1980, 1, 1, 0, 0, 0)
            assert info.external_attr >> 16 == 0o100644
            assert info.create_system == 3
            assert info.compress_type == zipfile.ZIP_DEFLATED
            assert b"\r\n" not in zf.read(info)

    # Simulate a Windows `core.autocrlf=true` checkout: identical archive bytes expected.
    crlf_root = tmp_path / "crlf-ext"
    (crlf_root / "dist").mkdir(parents=True)
    for rel in ("extension.json", "dist/index.js", "README.md"):
        text = (EXT_DIR / rel).read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        (crlf_root / rel).write_bytes(text)
    crlf_out = pack_mod.pack(crlf_root, tmp_path / "c" / "crlf.eext")
    assert crlf_out.read_bytes() == first.read_bytes()

    # Default output path is unchanged: <ext_root>/<name>-<version>.eext
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert pack_mod.default_output_path(EXT_DIR) == (
        EXT_DIR / f"{manifest['name']}-{manifest['version']}.eext"
    )


def test_packing_current_tree_reproduces_committed_eext_members(tmp_path: Path) -> None:
    if not DIST_ENTRY_PATH.is_file():
        pytest.skip("dist/index.js not built (run `npm run build`)")
    pack_mod = _load_pack_module()
    committed = pack_mod.default_output_path(EXT_DIR)
    assert committed.is_file(), f"tracked .eext missing: {committed}"
    fresh = pack_mod.pack(EXT_DIR, tmp_path / "fresh.eext")

    with zipfile.ZipFile(committed) as old, zipfile.ZipFile(fresh) as new:
        assert old.namelist() == new.namelist()
        for name in new.namelist():
            expected = old.read(name)
            actual = new.read(name)
            if name == "README.md":
                # The committed README member carries a stray CRLF on its last line only.
                expected = expected.replace(b"\r\n", b"\n")
            assert actual == expected, f"{name} differs from the committed .eext member"


def test_extension_bridge_http_keepalive_desync_regression() -> None:
    token = "keepalive-secret-123"
    api = EdaAPI()
    rpc_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "sys.get_version", "params": {}})
    auth_headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}

    with SYS_RpcServer(api.sys_Bridge, host="127.0.0.1", port=0, token=token) as srv:
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
        try:
            # 1. Unauthorized POST /rpc with body -> 401 and Connection: close
            conn.request("POST", "/rpc", body=rpc_body, headers={"Content-Type": "application/json"})
            r1 = conn.getresponse()
            r1.read()
            assert r1.status == 401
            assert (r1.getheader("Connection") or "").lower() == "close"

            # 2. Subsequent authorized POST /rpc on same HTTPConnection -> 200 (never 501)
            conn.request("POST", "/rpc", body=rpc_body, headers=auth_headers)
            r2 = conn.getresponse()
            body2 = json.loads(r2.read().decode("utf-8"))
            assert r2.status == 200
            assert body2["result"] == api.sys_Environment.get_version()

            # 3. POST /missing with body -> 404 and Connection: close
            conn.request("POST", "/missing", body=rpc_body, headers=auth_headers)
            r3 = conn.getresponse()
            r3.read()
            assert r3.status == 404
            assert (r3.getheader("Connection") or "").lower() == "close"

            # 4. Subsequent authorized POST /rpc on same HTTPConnection -> 200 (never 501)
            conn.request("POST", "/rpc", body=rpc_body, headers=auth_headers)
            r4 = conn.getresponse()
            body4 = json.loads(r4.read().decode("utf-8"))
            assert r4.status == 200
            assert body4["result"] == api.sys_Environment.get_version()
        finally:
            conn.close()


def test_extension_dist_bundle_live_token_recovery_e2e() -> None:
    node_exe = shutil.which("node")
    if node_exe is None:
        pytest.skip("Node.js not available in PATH")
    assert DIST_ENTRY_PATH.is_file(), f"Missing built bundle: {DIST_ENTRY_PATH}"

    token = "live-e2e-token-777"
    api = EdaAPI()

    node_script = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");

async function main() {
  const [distPath, baseUrl, token] = process.argv.slice(1);
  const code = fs.readFileSync(distPath, "utf-8");

  const sandbox = {
    console,
    fetch,
    URL,
    setTimeout,
    clearTimeout,
    Blob: typeof Blob !== "undefined" ? Blob : undefined,
    btoa,
    Uint8Array,
    TextEncoder,
    TextDecoder,
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(code, sandbox);
  const mod = sandbox.edaEsbuildExportName;
  assert.equal(typeof mod.createBridgeRuntime, "function");

  const storage = new Map([["jlceda.bridge.url", baseUrl]]);
  const mockEda = {
    sys_Storage: {
      getExtensionUserConfig: (k) => storage.get(k),
      setExtensionUserConfig: async (k, v) => { storage.set(k, v); return true; },
      deleteExtensionUserConfig: async (k) => storage.delete(k),
    },
    sys_Message: {
      showToastMessage: () => {},
      updateToastMessage: () => {},
      closeToastMessage: () => {},
    },
    sys_Log: { add: () => {} },
    sys_Dialog: {
      showInformationMessage: () => {},
      showInputDialog: (_b, _a, _t, _type, _v, _o, cb) => cb(token),
    },
  };

  const runtime = mod.createBridgeRuntime({ getEda: () => mockEda, fetchFn: fetch });

  // 1. Unauthenticated ping hits 401 -> auth_error
  await assert.rejects(() => runtime.pingBridge(), /401/);
  assert.equal(runtime.showBridgeStatus().state, "auth_error");

  // 2. configureToken stores token and triggers reconnectNow() -> connected over real HTTP/1.1 Keep-Alive
  runtime.configureToken();
  for (let i = 0; i < 60; i += 1) {
    if (runtime.showBridgeStatus().state === "connected") break;
    await new Promise((r) => setTimeout(r, 25));
  }
  const snap = runtime.showBridgeStatus();
  assert.equal(snap.state, "connected");
  assert.equal(snap.hasToken, true);
  assert.equal(snap.maskedToken, "****-777");

  // 3. Authenticated RPC via real HTTP/1.1 Keep-Alive
  const manifestRes = await runtime.runRemoteManifestCheck();
  assert.equal(manifestRes.ok, true);

  // 4. Reverse sync roundtrip against real SYS_RpcServer
  runtime.startReverseSync();
  process.stdout.write("READY\n");
  await new Promise((r) => setTimeout(r, 600));
  runtime.stopReverseSync();
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""

    with SYS_RpcServer(api.sys_Bridge, host="127.0.0.1", port=0, token=token) as srv:
        proc = subprocess.Popen(
            [node_exe, "-e", node_script, str(DIST_ENTRY_PATH), srv.url, token],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            assert proc.stdout is not None
            seen_lines: list[str] = []
            ready = False
            for line in proc.stdout:
                stripped = line.strip()
                seen_lines.append(stripped)
                if stripped == "READY":
                    ready = True
                    break
            assert ready, (
                f"Did not receive READY from Node bundle.\nstdout={seen_lines!r}\n"
                f"stderr={proc.stderr.read() if proc.stderr else ''}"
            )
            ping_res = srv.enqueue_canvas_command("ping", {}, timeout=3.0)
            assert ping_res == {"ok": True, "client": "easyeda-pro", "has_eda": True}
            stdout_rest, stderr_rest = proc.communicate(timeout=8.0)
            assert proc.returncode == 0, f"stdout={stdout_rest!r}\nstderr={stderr_rest!r}"
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=3.0)


def test_live_client_search_library_and_place_native_component_e2e() -> None:
    with LiveDesktopStub() as stub:
        stub.omit_library_uuid_in_search = True
        with LiveEdaClient(base_url=stub.url, coord_unit="mm", timeout=5.0) as client:
            # 1. Search device by LCSC part -> injects libraryUuid
            res_lcsc = client.search_library(lcsc_part="C25804", kind="device")
            assert res_lcsc["ok"] is True
            assert res_lcsc["supported"] is True
            assert res_lcsc["fallback_recommended"] is False
            assert res_lcsc["kind"] == "device"
            assert len(res_lcsc["items"]) == 1
            assert res_lcsc["items"][0]["uuid"] == "dev-r-0603"
            assert res_lcsc["items"][0]["libraryUuid"] == stub.system_library_uuid

            # 2. Search device by query (limit <= 10 uses batchSearchDevices path)
            res_query = client.search_library("0603", kind="device", limit=5)
            assert res_query["ok"] is True
            assert len(res_query["items"]) >= 2
            assert all(item["libraryUuid"] == stub.system_library_uuid for item in res_query["items"])

            # 3. Search device by query (limit > 10 uses lib_Device.search path)
            res_large = client.search_library("0603", kind="device", limit=15)
            assert res_large["ok"] is True
            assert len(res_large["items"]) >= 2
            assert all(item["libraryUuid"] == stub.system_library_uuid for item in res_large["items"])

            # 4. Footprint & symbol search
            res_fp = client.search_library("QFN", kind="footprint", limit=5)
            assert res_fp["ok"] is True
            assert res_fp["items"][0]["uuid"] == "fp-qfn24"
            assert res_fp["items"][0]["libraryUuid"] == stub.system_library_uuid

            res_sym = client.search_library("AMS1117", kind="symbol", limit=5)
            assert res_sym["ok"] is True
            assert res_sym["items"][0]["uuid"] == "sym-ams1117"
            assert res_sym["items"][0]["libraryUuid"] == stub.system_library_uuid

            # 5. Offline library mode degrades gracefully
            stub.set_offline_library(True, raises=True)
            res_offline = client.search_library("0603", kind="device")
            assert res_offline["ok"] is False
            assert res_offline["supported"] is False
            assert res_offline["fallback_recommended"] is True
            assert res_offline["items"] == []
            assert res_offline["error"] is not None
            stub.set_offline_library(False, raises=False)

            # 6. Place on PCB (active tab is PCB = 3) with mm -> mil conversion
            placed_pcb = client.place_native_component(
                domain="pcb",
                lcsc_part="C25804",
                x=25.4,
                y=12.7,
                rotation=90.0,
                layer=1,
                designator="R1",
                value="10k",
            )
            assert placed_pcb["placed"] is True
            assert placed_pcb["fallback_recommended"] is False
            assert placed_pcb["designator"] == "R1"
            pcb_comp = stub.active_pcb_doc.components[placed_pcb["primitiveId"]]
            assert pcb_comp["x"] == pytest.approx(mm_to_pcb_mil(25.4), abs=1e-4)
            assert pcb_comp["y"] == pytest.approx(mm_to_pcb_mil(12.7), abs=1e-4)
            assert pcb_comp["otherProperty"]["Value"] == "10k"

            # 7. Attempting SCH placement while PCB tab is active -> wrong_document_type
            wrong_doc = client.place_native_component(
                domain="sch",
                lcsc_part="C25804",
                x=25.4,
                y=25.4,
            )
            assert wrong_doc["placed"] is False
            assert wrong_doc["fallback_recommended"] is True
            assert wrong_doc["reason"] == "wrong_document_type"

            # 8. Switch to SCH document and place with mm -> 10-mil SCH coord conversion
            client.activate_document("tab-sch-1")
            placed_sch = client.place_native_component(
                domain="sch",
                query="AMS1117",
                x=25.4,
                y=50.8,
                rotation=0.0,
                designator="U1",
                value="3.3V",
            )
            assert placed_sch["placed"] is True
            assert placed_sch["designator"] == "U1"
            sch_comp = stub.active_sch_page.components[placed_sch["primitiveId"]]
            assert sch_comp["x"] == pytest.approx(mm_to_sch_coord(25.4), abs=1e-4)
            assert sch_comp["y"] == pytest.approx(mm_to_sch_coord(50.8), abs=1e-4)
            assert sch_comp["otherProperty"]["Value"] == "3.3V"

        # 9. coord_unit="native" passes coordinates unchanged
        with LiveEdaClient(base_url=stub.url, coord_unit="native", timeout=5.0) as native_client:
            native_client.activate_document("tab-pcb-1")
            placed_native = native_client.place_native_component(
                domain="pcb",
                lcsc_part="C14663",
                x=1500.0,
                y=2500.0,
                designator="C1",
            )
            assert placed_native["placed"] is True
            pcb_c1 = stub.active_pcb_doc.components[placed_native["primitiveId"]]
            assert pcb_c1["x"] == pytest.approx(1500.0)
            assert pcb_c1["y"] == pytest.approx(2500.0)


def test_live_client_legacy_extension_fallback_e2e() -> None:
    with LiveDesktopStub() as stub:
        stub.unsupported_canvas_actions = {"search_native_library", "place_native_component"}
        with LiveEdaClient(base_url=stub.url, coord_unit="mm", timeout=5.0) as client:
            res_dev = client.search_library(lcsc_part="C25804", kind="device")
            assert res_dev["ok"] is True
            assert res_dev["items"][0]["uuid"] == "dev-r-0603"

            res_fp = client.search_library("SOT", kind="footprint", limit=5)
            assert res_fp["ok"] is True
            assert res_fp["items"][0]["uuid"] == "fp-sot223"

            res_sym = client.search_library("C_0603", kind="symbol", limit=5)
            assert res_sym["ok"] is True
            assert res_sym["items"][0]["uuid"] == "sym-c-0603"

            placed_pcb = client.place_native_component(
                domain="pcb",
                lcsc_part="C25804",
                x=10.0,
                y=20.0,
                designator="R9",
                value="4.7k",
            )
            assert placed_pcb["placed"] is True
            assert placed_pcb["designator"] == "R9"
            comp_pcb = stub.active_pcb_doc.components[placed_pcb["primitiveId"]]
            assert comp_pcb["x"] == pytest.approx(mm_to_pcb_mil(10.0), abs=1e-4)
            assert comp_pcb["y"] == pytest.approx(mm_to_pcb_mil(20.0), abs=1e-4)

            client.activate_document("tab-sch-1")
            placed_sch = client.place_native_component(
                domain="sch",
                query="LED_0603",
                x=5.08,
                y=10.16,
                designator="D1",
            )
            assert placed_sch["placed"] is True
            assert placed_sch["designator"] == "D1"
            comp_sch = stub.active_sch_page.components[placed_sch["primitiveId"]]
            assert comp_sch["x"] == pytest.approx(mm_to_sch_coord(5.08), abs=1e-4)
            assert comp_sch["y"] == pytest.approx(mm_to_sch_coord(10.16), abs=1e-4)
