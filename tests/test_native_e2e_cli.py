"""End-to-end integration, CLI, security, and real-sample tests for native EasyEDA Pro archives."""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

import jlceda.dmt as dmt_pkg
import jlceda.dmt.native as native_pkg
from jlceda import EdaAPI
from jlceda.cli import app
from jlceda.core.errors import ConflictError, ExportError, SecurityError, ValidationError
from jlceda.dmt import (
    ArchiveFormat,
    DMT_Project,
    NativeConversionWarning,
    NativeExportReport,
    NativeImportReport,
    convert_project,
    detect_archive_format,
    inspect_archive,
    read_native_project,
    write_native_project,
)
from jlceda.dmt.native.jsonl import serialize_v2_jsonl, serialize_v3_stream
from jlceda.lib.models import LIB_SimulationModel
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb import PCB_Document, PCB_LayerId
from jlceda.sch import SCH_Document, SCH_Netlist
from jlceda.sys import SYS_MessageBus

runner = CliRunner()

SAMPLE_DIR = Path(r"X:\Users\Administrator\Documents\LCEDA-Pro\example-projects")
QUICKSTART_EPRJ2 = SAMPLE_DIR / "示例工程_快速入门.eprj2"
FPC_EPRJ2 = SAMPLE_DIR / "示例工程_FPC补强设计.eprj2"
COLORSILK_EPRJ2 = SAMPLE_DIR / "示例工程_彩色丝印设计.eprj2"
PANELPRINT_EPRJ2 = SAMPLE_DIR / "示例工程_面板打印设计.eprj2"
SHELL3D_EPRJ2 = SAMPLE_DIR / "示例工程_3D外壳设计.eprj2"
SAMPLE_41128_EPRO2 = (
    SAMPLE_DIR
    / "示例工程_3D外壳设计_backup"
    / "示例工程_3D外壳设计_2026-12-23-15-41.epro2"
)


def _build_sample_jlceda_project(workspace: Path, filename: str = "sample.epro") -> tuple[EdaAPI, Path]:
    api = EdaAPI(workspace_root=workspace)
    api.dmt_Project.create_project("NativeE2EProj", description="Roundtrip test board")
    sch = api.dmt_Project.create_schematic("MainSch")
    brd = api.dmt_Project.create_board("MainPCB", schematic_uuid=sch.uuid)

    api.bind_schematic(sch.pages[0].uuid)
    dev_r = api.lib_LibrariesList.get_device("R_0603")
    sym_r = api.lib_LibrariesList.get_symbol(dev_r.symbol_uuid)
    dev_hdr = api.lib_LibrariesList.get_device("HDR_1x4")
    sym_hdr = api.lib_LibrariesList.get_symbol(dev_hdr.symbol_uuid)

    r1 = api.sch_Document.place_device(dev_r, sym_r, "R1", x=10.0, y=20.0, value="10k")
    j1 = api.sch_Document.place_device(dev_hdr, sym_hdr, "J1", x=40.0, y=10.0)
    api.sch_Document.create_wire([r1.world_pin_position("1"), j1.world_pin_position("1")], net_name="VCC")
    api.sch_Document.create_wire([r1.world_pin_position("2"), j1.world_pin_position("2")], net_name="SIG")
    api.sch_Document.create_net_flag("GND", *j1.world_pin_position("3").to_tuple(), flag_type="GND")
    api.sch_Document.create_net_flag("NC_PIN", *j1.world_pin_position("4").to_tuple(), flag_type="NET_LABEL")

    api.bind_board(brd.uuid)
    api.pcb_Document.set_board_outline([(0, 0), (50, 0), (50, 40), (0, 40)], auto_close=True)
    fp_0603 = api.lib_LibrariesList.get_footprint("0603_SMD")
    fp_hdr = api.lib_LibrariesList.get_footprint("HDR_1x4_2.54MM")
    pcb_r1 = api.pcb_Document.place_component("R1", fp_0603, x=12.0, y=20.0)
    pcb_j1 = api.pcb_Document.place_component("J1", fp_hdr, x=28.0, y=20.0)
    api.sync_schematic_to_pcb(auto_place_missing=False)

    p_r1_1 = pcb_r1.world_pad_position("1")
    p_j1_1 = pcb_j1.world_pad_position("1")
    api.pcb_Document.create_track(p_r1_1, (p_r1_1.x, 26.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")
    api.pcb_Document.create_track((p_r1_1.x, 26.0), (p_j1_1.x, 26.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")
    api.pcb_Document.create_track((p_j1_1.x, 26.0), p_j1_1, width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")

    p_r1_2 = pcb_r1.world_pad_position("2")
    p_j1_2 = pcb_j1.world_pad_position("2")
    api.pcb_Document.create_track(p_r1_2, (16.0, 14.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="SIG")
    api.pcb_Document.create_via(16.0, 14.0, diameter=0.50, drill_diameter=0.25, net_name="SIG")
    api.pcb_Document.create_track((16.0, 14.0), (p_j1_2.x, 14.0), width=0.25, layer=PCB_LayerId.BOTTOM_LAYER, net_name="SIG")
    api.pcb_Document.create_track((p_j1_2.x, 14.0), p_j1_2, width=0.25, layer=PCB_LayerId.BOTTOM_LAYER, net_name="SIG")

    api.sync_active_to_project()
    saved = api.dmt_Project.save_project(filename)
    return api, saved


def _create_synthetic_eprj3_dir(base_dir: Path) -> Path:
    proj_dir = base_dir / "SynthEprj3"
    (proj_dir / "sch" / "MainSch").mkdir(parents=True, exist_ok=True)
    (proj_dir / "pcb").mkdir(parents=True, exist_ok=True)
    (proj_dir / "lib").mkdir(parents=True, exist_ok=True)
    (proj_dir / "IMAGE").mkdir(parents=True, exist_ok=True)

    # Manifest file (*.eprj3) as JSON metadata
    (proj_dir / "SynthEprj3.eprj3").write_text(
        json.dumps(
            {
                "title": "SynthEprj3Proj",
                "description": "Unpacked V4 eprj3 synthetic test",
                "editorVersion": "4.1.128",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    sym_uuid = "aaaaaaaaaaaaaaaa"
    fp_uuid = "bbbbbbbbbbbbbbbb"
    dev_uuid = "cccccccccccccccc"
    board_uuid = "dddddddddddddddd"
    sch_uuid = "eeeeeeeeeeeeeeee"
    page_uuid = "ffffffffffffffff"
    pcb_uuid = "1111111111111111"

    # Library V3 stream (SYMBOL with yAxisDirection: "up", FOOTPRINT, DEVICE)
    lib_docs = [
        {
            "doc_head": {"docType": "SYMBOL", "uuid": sym_uuid, "client": "0000000000000001", "updateTime": 1, "version": "1"},
            "ordered_records": [
                {"type": "META", "id": "META", "ticket": 2, "data": {"title": "RES_SYM", "description": "", "tags": [], "source": "", "docType": 2}},
                {"type": "PART", "id": "part1", "ticket": 3, "data": {"name": "RES_SYM.1"}},
                {"type": "PIN", "id": "p1", "ticket": 4, "data": {"partId": "part1", "display": True, "x": -20, "y": 0, "length": 10, "rotation": 180, "pinShape": "NONE", "locked": False, "yAxisDirection": "up"}},
                {"type": "ATTR", "id": "a1", "ticket": 5, "data": {"parentId": "p1", "key": "Pin Number", "value": "1", "keyVisible": False, "valueVisible": True, "yAxisDirection": "up"}},
                {"type": "ATTR", "id": "a2", "ticket": 6, "data": {"parentId": "p1", "key": "Pin Name", "value": "1", "keyVisible": False, "valueVisible": True, "yAxisDirection": "up"}},
                {"type": "PIN", "id": "p2", "ticket": 7, "data": {"partId": "part1", "display": True, "x": 20, "y": 0, "length": 10, "rotation": 0, "pinShape": "NONE", "locked": False, "yAxisDirection": "up"}},
                {"type": "ATTR", "id": "a3", "ticket": 8, "data": {"parentId": "p2", "key": "Pin Number", "value": "2", "keyVisible": False, "valueVisible": True, "yAxisDirection": "up"}},
                {"type": "ATTR", "id": "a4", "ticket": 9, "data": {"parentId": "p2", "key": "Pin Name", "value": "2", "keyVisible": False, "valueVisible": True, "yAxisDirection": "up"}},
            ],
        },
        {
            "doc_head": {"docType": "FOOTPRINT", "uuid": fp_uuid, "client": "0000000000000001", "updateTime": 1, "version": "1"},
            "ordered_records": [
                {"type": "META", "id": "META", "ticket": 2, "data": {"title": "R0603_FP", "description": "", "tags": [], "source": ""}},
                {"type": "PAD", "id": "pad1", "ticket": 3, "data": {"groupId": 0, "layerId": 1, "locked": False, "netName": "", "num": "1", "centerX": -30, "centerY": 0, "padAngle": 0, "hole": None, "defaultPad": {"padType": "RECT", "width": 32, "height": 36, "radius": 0}, "plated": True}},
                {"type": "PAD", "id": "pad2", "ticket": 4, "data": {"groupId": 0, "layerId": 1, "locked": False, "netName": "", "num": "2", "centerX": 30, "centerY": 0, "padAngle": 0, "hole": None, "defaultPad": {"padType": "RECT", "width": 32, "height": 36, "radius": 0}, "plated": True}},
            ],
        },
        {
            "doc_head": {"docType": "DEVICE", "uuid": dev_uuid, "client": "0000000000000001", "updateTime": 1, "version": "1"},
            "ordered_records": [
                {
                    "type": "META",
                    "id": "META",
                    "ticket": 2,
                    "data": {
                        "title": "R_10K_EPRJ3",
                        "source": "",
                        "tags": [],
                        "images": [],
                        "attributes": {
                            "Symbol": sym_uuid,
                            "Footprint": fp_uuid,
                            "Designator": "R?",
                            "Value": "10k",
                        },
                    },
                }
            ],
        },
    ]
    (proj_dir / "lib" / "parts.epru").write_text(serialize_v3_stream(lib_docs), encoding="utf-8")

    # SCH container + BOARD container
    sch_cfg_docs = [
        {
            "doc_head": {"docType": "BOARD", "uuid": board_uuid, "client": "0000000000000001", "updateTime": 1, "version": "1"},
            "ordered_records": [{"type": "META", "id": "META", "ticket": 2, "data": {"title": "MainBoard", "zIndex": 1}}],
        },
        {
            "doc_head": {"docType": "SCH", "uuid": sch_uuid, "client": "0000000000000001", "updateTime": 1, "version": "1"},
            "ordered_records": [{"type": "META", "id": "META", "ticket": 2, "data": {"board": board_uuid, "title": "MainSch", "source": "", "zIndex": None}}],
        },
    ]
    (proj_dir / "sch" / "MainSch" / "MainSch.ecfg").write_text(serialize_v3_stream(sch_cfg_docs), encoding="utf-8")

    # SCH_PAGE with yAxisDirection: "up" and component at (100, 50) -> (+25.4 mm, +12.7 mm)
    sch_page_docs = [
        {
            "doc_head": {"docType": "SCH_PAGE", "uuid": page_uuid, "client": "0000000000000001", "updateTime": 1, "version": "1"},
            "ordered_records": [
                {"type": "META", "id": "META", "ticket": 2, "data": {"schematic": sch_uuid, "title": "Page1", "source": "", "zIndex": 0}},
                {"type": "CANVAS", "id": "CANVAS", "ticket": 3, "data": {"originX": 0, "originY": 0, "yAxisDirection": "up"}},
                {"type": "COMPONENT", "id": "c1", "ticket": 4, "data": {"partName": "RES_SYM.1", "x": 100, "y": 50, "rotation": 0, "isMirror": False, "locked": False, "customAttrs": {}, "yAxisDirection": "up"}},
                {"type": "ATTR", "id": "ca1", "ticket": 5, "data": {"parentId": "c1", "key": "Designator", "value": "R1", "yAxisDirection": "up"}},
                {"type": "ATTR", "id": "ca2", "ticket": 6, "data": {"parentId": "c1", "key": "Device", "value": dev_uuid, "yAxisDirection": "up"}},
                {"type": "ATTR", "id": "ca3", "ticket": 7, "data": {"parentId": "c1", "key": "Symbol", "value": sym_uuid, "yAxisDirection": "up"}},
                {"type": "ATTR", "id": "ca4", "ticket": 8, "data": {"parentId": "c1", "key": "Value", "value": "10k", "yAxisDirection": "up"}},
                {"type": "WIRE", "id": "w1", "ticket": 9, "data": {"groupId": "", "locked": False, "zIndex": 1}},
                {"type": "LINE", "id": "wl1", "ticket": 10, "data": {"lineGroup": "w1", "startX": 80, "startY": 50, "endX": 40, "endY": 50, "yAxisDirection": "up"}},
                {"type": "ATTR", "id": "wa1", "ticket": 11, "data": {"parentId": "w1", "key": "NET", "value": "VIN", "yAxisDirection": "up"}},
            ],
        }
    ]
    (proj_dir / "sch" / "MainSch" / "Page1.esch2").write_text(serialize_v3_stream(sch_page_docs), encoding="utf-8")

    # PCB (.epcb2)
    pcb_docs = [
        {
            "doc_head": {"docType": "PCB", "uuid": pcb_uuid, "client": "0000000000000001", "updateTime": 1, "version": "1"},
            "ordered_records": [
                {"type": "META", "id": "META", "ticket": 2, "data": {"board": board_uuid, "parent": "", "title": "MainPCB", "source": "", "zIndex": None}},
                {"type": "BOARD", "id": "BOARD", "ticket": 3, "data": {"path": [["R", 0, 1000, 2000, 1000, 0, 0]]}},
                {"type": "COMPONENT", "id": "pc1", "ticket": 4, "data": {"groupId": 0, "layerId": 1, "locked": False, "x": 500, "y": 500, "angle": 0, "attrs": {}}},
                {"type": "ATTR", "id": "pa1", "ticket": 5, "data": {"parentId": "pc1", "layerId": 3, "key": "Designator", "value": "R1"}},
                {"type": "ATTR", "id": "pa2", "ticket": 6, "data": {"parentId": "pc1", "layerId": 3, "key": "Footprint", "value": fp_uuid}},
                {"type": "PAD_NET", "id": "pn1", "ticket": 7, "data": {"componentId": "pc1", "padNumber": "1", "netName": "VIN", "fpPadId": "pad1"}},
            ],
        }
    ]
    (proj_dir / "pcb" / "MainPCB.epcb2").write_text(serialize_v3_stream(pcb_docs), encoding="utf-8")
    (proj_dir / "IMAGE" / "thumb.webp").write_bytes(b"RIFF\x10\x00\x00\x00WEBPVP8 ")
    return proj_dir


# ---------------------------------------------------------------------------
# 1. Public exports, backward compatibility, and event emission
# ---------------------------------------------------------------------------


def test_public_exports_and_backward_compatible_jlceda_save(tmp_path: Path) -> None:
    expected_symbols = [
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
    for sym in expected_symbols:
        assert hasattr(native_pkg, sym), f"Missing {sym} in jlceda.dmt.native"
        assert hasattr(dmt_pkg, sym), f"Missing {sym} in jlceda.dmt"

    bus = SYS_MessageBus()
    events: list[dict[str, object]] = []
    bus.subscribe("dmt.project.opened", lambda ev: events.append(dict(ev.payload)))

    dmt = DMT_Project(bus=bus)
    info = dmt.create_project("PlainJlcProj")
    assert info.native_metadata == {}
    sch = dmt.create_schematic("S1")
    brd = dmt.create_board("B1", schematic_uuid=sch.uuid)

    plain_epro = dmt.save_project(tmp_path / "plain.epro")
    with zipfile.ZipFile(plain_epro, "r") as zf:
        pj = json.loads(zf.read("project.json").decode("utf-8"))
        # Empty native_metadata is omitted so jlceda .epro output stays identical
        assert "native_metadata" not in pj
        assert f"schematics/{sch.pages[0].uuid}.json" in zf.namelist()
        assert f"boards/{brd.uuid}.json" in zf.namelist()
        assert "libraries/library.json" in zf.namelist()

    # read_native_project rejects jlceda .epro; DMT_Project.open_project opens it cleanly
    with pytest.raises(ValidationError) as exc_info:
        read_native_project(plain_epro)
    assert exc_info.value.code == "NOT_NATIVE_ARCHIVE"

    reopened = dmt.open_project(plain_epro)
    assert reopened.name == "PlainJlcProj"
    assert reopened.native_metadata == {}
    assert events and events[-1]["format"] == ArchiveFormat.JLCEDA_EPRO.value

    # Non-empty native_metadata IS serialized and preserved across jlceda .epro roundtrip
    reopened.native_metadata = {"source_format": "native_epro_v2", "custom_tag": "kept"}
    meta_epro = dmt.save_project(tmp_path / "with_meta.epro")
    reloaded = DMT_Project().open_project(meta_epro)
    assert reloaded.native_metadata == {"source_format": "native_epro_v2", "custom_tag": "kept"}


# ---------------------------------------------------------------------------
# 2. Cross-format roundtrip: jlceda <-> native V2 .epro <-> native V3 .epro2 + CLI
# ---------------------------------------------------------------------------


def test_full_cross_format_roundtrip_and_cli_commands(tmp_path: Path) -> None:
    api, jlc_epro = _build_sample_jlceda_project(tmp_path, "orig_jlc.epro")
    assert detect_archive_format(jlc_epro) == ArchiveFormat.JLCEDA_EPRO

    # Direct save_project("*.epro2") dispatches to native V3 .epro2
    direct_epro2 = api.dmt_Project.save_project(tmp_path / "direct.epro2")
    assert detect_archive_format(direct_epro2) == ArchiveFormat.NATIVE_EPRO2
    with zipfile.ZipFile(direct_epro2, "r") as zf:
        names = set(zf.namelist())
        assert "project2.json" in names
        assert any(n.endswith(".epru") for n in names)

    # CLI convert: jlceda .epro -> native V2 .epro (auto target inference)
    v2_epro = tmp_path / "converted_v2.epro"
    res_to_v2 = runner.invoke(app, ["convert", str(jlc_epro), str(v2_epro), "--json"])
    assert res_to_v2.exit_code == 0, res_to_v2.output
    conv_v2 = json.loads(res_to_v2.stdout)
    assert conv_v2["source_format"] == ArchiveFormat.JLCEDA_EPRO.value
    assert conv_v2["target_format"] == ArchiveFormat.NATIVE_EPRO_V2.value
    assert detect_archive_format(v2_epro) == ArchiveFormat.NATIVE_EPRO_V2
    with zipfile.ZipFile(v2_epro, "r") as zf:
        v2_names = set(zf.namelist())
        assert "project.json" in v2_names
        assert any(n.startswith("SYMBOL/") and n.endswith(".esym") for n in v2_names)
        assert any(n.startswith("FOOTPRINT/") and n.endswith(".efoo") for n in v2_names)
        assert any(n.startswith("SHEET/") and n.endswith(".esch") for n in v2_names)
        assert any(n.startswith("PCB/") and n.endswith(".epcb") for n in v2_names)

    # CLI convert: native V2 .epro -> native V3 .epro2
    v3_epro2 = tmp_path / "converted_v3.epro2"
    res_to_v3 = runner.invoke(app, ["convert", str(v2_epro), str(v3_epro2), "--format", "epro2", "--json"])
    assert res_to_v3.exit_code == 0, res_to_v3.output
    conv_v3 = json.loads(res_to_v3.stdout)
    assert conv_v3["source_format"] == ArchiveFormat.NATIVE_EPRO_V2.value
    assert conv_v3["target_format"] == ArchiveFormat.NATIVE_EPRO2.value
    assert detect_archive_format(v3_epro2) == ArchiveFormat.NATIVE_EPRO2

    # CLI convert: native V3 .epro2 -> jlceda .epro (auto target inference)
    rt_jlc = tmp_path / "roundtrip_jlc.epro"
    res_to_jlc = runner.invoke(app, ["convert", str(v3_epro2), str(rt_jlc), "--json"])
    assert res_to_jlc.exit_code == 0, res_to_jlc.output
    conv_jlc = json.loads(res_to_jlc.stdout)
    assert conv_jlc["source_format"] == ArchiveFormat.NATIVE_EPRO2.value
    assert conv_jlc["target_format"] == ArchiveFormat.JLCEDA_EPRO.value
    assert detect_archive_format(rt_jlc) == ArchiveFormat.JLCEDA_EPRO

    # Load all three formats via EdaAPI and verify components, nets, outline, and CLI inspect/drc/export-mfg
    for expected_fmt, archive_path in [
        (ArchiveFormat.NATIVE_EPRO_V2, v2_epro),
        (ArchiveFormat.NATIVE_EPRO2, v3_epro2),
        (ArchiveFormat.JLCEDA_EPRO, rt_jlc),
    ]:
        api_loaded = EdaAPI(workspace_root=tmp_path)
        pinfo = api_loaded.load_project(archive_path)
        assert pinfo.name == "NativeE2EProj"
        sch_designators = sorted(c.designator for c in api_loaded.sch_Document.list_primitives("component"))
        pcb_designators = sorted(c.designator for c in api_loaded.pcb_Document.list_primitives("component"))
        pcb_nets = sorted(n.name for n in api_loaded.pcb_Document.list_nets())
        assert sch_designators == ["J1", "R1"]
        assert pcb_designators == ["J1", "R1"]
        assert "VCC" in pcb_nets and "SIG" in pcb_nets
        assert len(api_loaded.pcb_Document.get_board_outline()) >= 4

        # inspect_archive Python API
        ins_py = inspect_archive(archive_path)
        assert ins_py["format"] == expected_fmt.value
        assert ins_py["schematics"] == 1
        assert ins_py["sheets"] == 1
        assert ins_py["boards"] == 1
        assert ins_py["devices"] >= 2

        # jlceda inspect CLI
        res_ins = runner.invoke(app, ["inspect", str(archive_path), "--json"])
        assert res_ins.exit_code == 0, res_ins.output
        ins_cli = json.loads(res_ins.stdout)
        assert ins_cli["format"] == expected_fmt.value
        assert "native_warnings_count" in ins_cli
        assert ins_cli["board_count"] == 1
        assert ins_cli["schematic_page_count"] == 1

    # Manufacturing export works directly on native .epro2 without manual conversion
    mfg_out = tmp_path / "mfg_from_epro2"
    res_mfg = runner.invoke(app, ["export-mfg", str(v3_epro2), "--out", str(mfg_out), "--json"])
    assert res_mfg.exit_code == 0, res_mfg.output
    assert (mfg_out / "Gerber_TopLayer.GTL").exists()
    assert (mfg_out / "BOM.csv").exists()

    # Invalid --format flag fails cleanly
    res_bad_fmt = runner.invoke(app, ["convert", str(jlc_epro), str(tmp_path / "bad.epro"), "--format", "bogus"])
    assert res_bad_fmt.exit_code != 0


# ---------------------------------------------------------------------------
# 3. Lossless raw ZIP entries & unmapped V3 DOCHEAD preservation
# ---------------------------------------------------------------------------


def test_lossless_passthrough_raw_zip_entries_and_unmapped_v3_blocks(tmp_path: Path) -> None:
    _, jlc_epro = _build_sample_jlceda_project(tmp_path, "base.epro")

    # A. Native V2 .epro: inject BLOB/, FONT/, POUR/, PANEL/, INSTANCE/, IMAGE/ entries
    v2_src = tmp_path / "v2_with_assets.epro"
    convert_project(jlc_epro, v2_src, target_format="epro")
    extra_v2_assets = {
        "BLOB/hash123.eblob": b'["DOCTYPE","BLOB","1.0"]\n["BLOB","hash123","data:text/plain;base64,aGk="]\n',
        "FONT/custom.efon": b"FONT_CACHE_PAYLOAD",
        "POUR/pcb1_0.ecop": b'["COPPER","dummy"]\n',
        "PANEL/pan1.epan": b'["DOCTYPE","PANEL","1.0"]\n',
        "INSTANCE/inst1.eins": b'["INSTANCE","1"]\n',
        "IMAGE/logo.webp": b"RIFF\x0c\x00\x00\x00WEBPVP8 ",
    }
    with zipfile.ZipFile(v2_src, "a", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in extra_v2_assets.items():
            zf.writestr(name, payload)

    proj_v2, rep_v2 = read_native_project(v2_src)
    assert isinstance(rep_v2, NativeImportReport)
    for name, payload in extra_v2_assets.items():
        assert name in proj_v2.native_metadata["raw_zip_entries"]
        assert base64.b64decode(proj_v2.native_metadata["raw_zip_entries"][name]) == payload

    v2_dst = tmp_path / "v2_reexported.epro"
    exp_v2 = write_native_project(proj_v2, v2_dst, target_format=ArchiveFormat.NATIVE_EPRO_V2)
    assert isinstance(exp_v2, NativeExportReport)
    with zipfile.ZipFile(v2_dst, "r") as zf:
        for name, payload in extra_v2_assets.items():
            assert zf.read(name) == payload

    # B. Native V3 .epro2: inject IMAGE/* and unmapped DOCHEAD blocks (BLOB, PANEL)
    v3_src = tmp_path / "v3_with_extras.epro2"
    convert_project(jlc_epro, v3_src, target_format="epro2")
    unmapped_v3_text = serialize_v3_stream(
        [
            {
                "doc_head": {"docType": "BLOB", "uuid": "BLOB", "client": "0000000000000001", "updateTime": 1, "version": "1"},
                "ordered_records": [{"type": "BLOB", "id": "b1", "ticket": 2, "data": {"filename": "a.svg", "content": "data:image/svg+xml;base64,AA=="}}],
            },
            {
                "doc_head": {"docType": "PANEL", "uuid": "panel_u1", "client": "0000000000000001", "updateTime": 1, "version": "1"},
                "ordered_records": [{"type": "META", "id": "META", "ticket": 2, "data": {"title": "FrontPanel", "zIndex": None}}],
            },
        ]
    )
    img_bytes = b"RIFF\x12\x00\x00\x00WEBPVP8 payload"
    v3_patched = tmp_path / "v3_patched.epro2"
    with zipfile.ZipFile(v3_src, "r") as zin, zipfile.ZipFile(v3_patched, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            raw = zin.read(info.filename)
            if info.filename.endswith(".epru"):
                raw = (raw.decode("utf-8") + unmapped_v3_text).encode("utf-8")
            zout.writestr(info.filename, raw)
        zout.writestr("IMAGE/preview.webp", img_bytes)

    proj_v3, _ = read_native_project(v3_patched)
    assert base64.b64decode(proj_v3.native_metadata["raw_zip_entries"]["IMAGE/preview.webp"]) == img_bytes
    unmapped_types = {d["doc_head"]["docType"] for d in proj_v3.native_metadata["unmapped_v3_docs"]}
    assert {"BLOB", "PANEL"} <= unmapped_types

    v3_dst = tmp_path / "v3_reexported.epro2"
    write_native_project(proj_v3, v3_dst, target_format=ArchiveFormat.NATIVE_EPRO2)
    with zipfile.ZipFile(v3_dst, "r") as zf:
        assert zf.read("IMAGE/preview.webp") == img_bytes
    proj_v3_rt, _ = read_native_project(v3_dst)
    rt_unmapped_types = {d["doc_head"]["docType"] for d in proj_v3_rt.native_metadata["unmapped_v3_docs"]}
    assert {"BLOB", "PANEL"} <= rt_unmapped_types


# ---------------------------------------------------------------------------
# 4. Synthetic .eprj3 folder (V4 unpacked, yAxisDirection: "up")
# ---------------------------------------------------------------------------


def test_synthetic_eprj3_folder_y_up_and_conversion(tmp_path: Path) -> None:
    eprj3_dir = _create_synthetic_eprj3_dir(tmp_path)
    assert detect_archive_format(eprj3_dir) == ArchiveFormat.NATIVE_EPRJ3

    # Open via DMT_Project and EdaAPI
    api = EdaAPI(workspace_root=tmp_path)
    proj = api.load_project(eprj3_dir)
    assert proj.name == "SynthEprj3Proj"
    assert len(proj.schematics) == 1
    assert len(proj.boards) == 1
    assert "IMAGE/thumb.webp" in proj.native_metadata["raw_zip_entries"]

    # Verify yAxisDirection == "up" did NOT negate Y coordinate: (100, 50) * 0.254 = (+25.4, +12.7)
    comps = api.sch_Document.list_primitives("component")
    assert len(comps) == 1
    assert comps[0].designator == "R1"
    assert comps[0].x == pytest.approx(25.4, abs=1e-4)
    assert comps[0].y == pytest.approx(12.7, abs=1e-4)

    # Verify PCB component & net & outline
    pcb_comps = api.pcb_Document.list_primitives("component")
    assert [c.designator for c in pcb_comps] == ["R1"]
    assert "VIN" in [n.name for n in api.pcb_Document.list_nets()]
    assert len(api.pcb_Document.get_board_outline()) >= 4

    # Verify CLI inspect & convert on .eprj3 directory
    res_ins = runner.invoke(app, ["inspect", str(eprj3_dir), "--json"])
    assert res_ins.exit_code == 0, res_ins.output
    ins_data = json.loads(res_ins.stdout)
    assert ins_data["format"] == ArchiveFormat.NATIVE_EPRJ3.value
    assert ins_data["name"] == "SynthEprj3Proj"

    out_epro2 = tmp_path / "from_eprj3.epro2"
    res_conv = runner.invoke(app, ["convert", str(eprj3_dir), str(out_epro2), "--json"])
    assert res_conv.exit_code == 0, res_conv.output
    assert detect_archive_format(out_epro2) == ArchiveFormat.NATIVE_EPRO2

    # Reload converted .epro2 (Y-DOWN on disk -> back to Y-UP in memory) and verify Y == +12.7 mm
    api2 = EdaAPI(workspace_root=tmp_path)
    api2.load_project(out_epro2)
    comps2 = api2.sch_Document.list_primitives("component")
    assert len(comps2) == 1
    assert comps2[0].x == pytest.approx(25.4, abs=1e-4)
    assert comps2[0].y == pytest.approx(12.7, abs=1e-4)


# ---------------------------------------------------------------------------
# 5. Security, overwrite=False ConflictError, .eprj2 ExportError, atomic retry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("archive_kind", ["v2_epro", "v3_epro2"])
@pytest.mark.parametrize(
    ("bad_entry", "is_symlink"),
    [
        ("../escape.txt", False),
        ("/abs/escape.txt", False),
        ("win\\escape.txt", False),
        ("C:drive.txt", False),
        ("null\x00byte.txt", False),
        ("IMAGE/link.webp", True),
    ],
)
def test_native_zip_security_rejects_zip_slip_and_symlinks(
    tmp_path: Path,
    archive_kind: str,
    bad_entry: str,
    is_symlink: bool,
) -> None:
    suffix = ".epro" if archive_kind == "v2_epro" else ".epro2"
    bad_zip = tmp_path / f"evil_{archive_kind}{suffix}"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        if archive_kind == "v2_epro":
            zf.writestr("project.json", json.dumps({"config": {"title": "Evil"}, "schematics": {}, "boards": {}}))
        else:
            zf.writestr("project2.json", json.dumps({"title": "Evil"}))
            zf.writestr("Evil.epru", "")
        zi = zipfile.ZipInfo("placeholder.txt")
        zi.filename = bad_entry
        if is_symlink:
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "evil")

    with pytest.raises(SecurityError):
        detect_archive_format(bad_zip)
    with pytest.raises(SecurityError):
        read_native_project(bad_zip)
    with pytest.raises(SecurityError):
        DMT_Project().open_project(bad_zip)
    with pytest.raises(SecurityError):
        convert_project(bad_zip, tmp_path / "out.epro2")


def test_overwrite_conflict_eprj2_export_refusal_and_atomic_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, jlc_epro = _build_sample_jlceda_project(tmp_path, "guards.epro")
    proj = api.dmt_Project.get_project_info()

    # 1. overwrite=False -> ConflictError across write_native_project, save_project(.epro2), convert_project, CLI
    existing_v2 = tmp_path / "existing_v2.epro"
    write_native_project(proj, existing_v2, target_format=ArchiveFormat.NATIVE_EPRO_V2, overwrite=True)
    with pytest.raises(ConflictError):
        write_native_project(proj, existing_v2, target_format=ArchiveFormat.NATIVE_EPRO_V2, overwrite=False)

    existing_v3 = tmp_path / "existing_v3.epro2"
    api.dmt_Project.save_project(existing_v3, overwrite=True)
    with pytest.raises(ConflictError):
        api.dmt_Project.save_project(existing_v3, overwrite=False)
    with pytest.raises(ConflictError):
        write_native_project(proj, existing_v3, target_format=ArchiveFormat.NATIVE_EPRO2, overwrite=False)
    with pytest.raises(ConflictError):
        convert_project(jlc_epro, existing_v3, overwrite=False)

    res_no_ow = runner.invoke(app, ["convert", str(jlc_epro), str(existing_v3), "--no-overwrite"])
    assert res_no_ow.exit_code != 0
    assert "CONFLICT" in res_no_ow.output

    # 2. .eprj2 export refused with ExportError everywhere
    eprj2_target = tmp_path / "forbidden.eprj2"
    with pytest.raises(ExportError) as exc1:
        write_native_project(proj, eprj2_target, target_format=ArchiveFormat.NATIVE_EPRJ2)
    assert exc1.value.code == "UNSUPPORTED_EXPORT_FORMAT"

    with pytest.raises(ExportError):
        api.dmt_Project.save_project(eprj2_target)

    with pytest.raises(ExportError):
        convert_project(jlc_epro, eprj2_target)

    res_eprj2_cli = runner.invoke(app, ["convert", str(jlc_epro), str(eprj2_target)])
    assert res_eprj2_cli.exit_code != 0
    assert "UNSUPPORTED_EXPORT_FORMAT" in res_eprj2_cli.output

    # 3. Atomic write retries transient PermissionError via _replace_with_retry
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        attempts["count"] += 1
        if attempts["count"] <= 2:
            raise PermissionError(13, "transient lock")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    retry_out = tmp_path / "retry_native.epro2"
    write_native_project(proj, retry_out, target_format=ArchiveFormat.NATIVE_EPRO2)
    assert attempts["count"] == 3
    assert detect_archive_format(retry_out) == ArchiveFormat.NATIVE_EPRO2


# ---------------------------------------------------------------------------
# 6. Real EasyEDA Pro 4.1.128 sample projects (guarded with skipif)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not SAMPLE_DIR.exists(), reason="EasyEDA Pro 4.1.128 sample projects not installed")
def test_real_samples_load_and_opaque_3d_shell_error(tmp_path: Path) -> None:
    for sample_path, min_boards, min_devices in [
        (QUICKSTART_EPRJ2, 1, 20),
        (FPC_EPRJ2, 1, 3),
        (COLORSILK_EPRJ2, 2, 4),
        (PANELPRINT_EPRJ2, 0, 100),
    ]:
        if not sample_path.exists():
            continue
        info = inspect_archive(sample_path)
        assert info["format"] == ArchiveFormat.NATIVE_EPRJ2.value
        assert info["boards"] >= min_boards
        assert info["devices"] >= min_devices

        dmt = DMT_Project()
        opened = dmt.open_project(sample_path)
        assert opened.name
        assert len(opened.boards) == info["boards"]

    # 3D shell project has opaque V3-only history_data -> clear ValidationError
    if SHELL3D_EPRJ2.exists():
        with pytest.raises(ValidationError) as exc_info:
            DMT_Project().open_project(SHELL3D_EPRJ2)
        assert exc_info.value.code == "OPAQUE_V3_HISTORY_DATA"
        assert "history_data" in exc_info.value.message

        res_cli = runner.invoke(app, ["inspect", str(SHELL3D_EPRJ2)])
        assert res_cli.exit_code != 0
        assert "OPAQUE_V3_HISTORY_DATA" in res_cli.output


@pytest.mark.skipif(not QUICKSTART_EPRJ2.exists(), reason="Quickstart .eprj2 sample not present")
def test_real_quickstart_full_conversion_matrix_and_zero_sidecars(tmp_path: Path) -> None:
    # Copy .eprj2 into isolated tmp_path so we can prove zero -shm/-wal sidecars are created
    qs_copy = tmp_path / QUICKSTART_EPRJ2.name
    shutil.copy2(QUICKSTART_EPRJ2, qs_copy)

    assert detect_archive_format(qs_copy) == ArchiveFormat.NATIVE_EPRJ2
    proj_orig, rep_orig = read_native_project(qs_copy)
    assert rep_orig.schematic_count == 1
    assert rep_orig.sheet_count == 1
    assert rep_orig.board_count == 1

    sch_orig = SCH_Document.from_dict(proj_orig.schematics[0].pages[0].document_data)
    pcb_orig = PCB_Document.from_dict(proj_orig.boards[0].document_data)
    lib_orig = LIB_LibrariesList(include_standard_parts=False)
    lib_orig.import_library(proj_orig.libraries, overwrite=True)
    nl_orig = SCH_Netlist().extract([sch_orig], lib_registry=lib_orig)

    orig_sch_comps = len(sch_orig.list_primitives("component"))
    orig_sch_nets = len(nl_orig.nets)
    orig_pcb_comps = len(pcb_orig.list_primitives("component"))
    orig_pcb_nets = {n.name for n in pcb_orig.list_nets()}
    orig_outline_len = len(pcb_orig.get_board_outline())
    assert orig_sch_comps >= 30
    assert orig_sch_nets >= 15
    assert orig_pcb_comps >= 30
    assert orig_outline_len >= 4

    # 1. Quickstart .eprj2 -> native V2 .epro -> reload
    v2_out = tmp_path / "quickstart_v2.epro"
    res_v2 = runner.invoke(app, ["convert", str(qs_copy), str(v2_out), "--format", "epro", "--json"])
    assert res_v2.exit_code == 0, res_v2.output
    assert detect_archive_format(v2_out) == ArchiveFormat.NATIVE_EPRO_V2
    proj_v2, _ = read_native_project(v2_out)
    sch_v2 = SCH_Document.from_dict(proj_v2.schematics[0].pages[0].document_data)
    pcb_v2 = PCB_Document.from_dict(proj_v2.boards[0].document_data)
    lib_v2 = LIB_LibrariesList(include_standard_parts=False)
    lib_v2.import_library(proj_v2.libraries, overwrite=True)
    nl_v2 = SCH_Netlist().extract([sch_v2], lib_registry=lib_v2)
    assert len(sch_v2.list_primitives("component")) == orig_sch_comps
    assert len(nl_v2.nets) == orig_sch_nets
    assert len(pcb_v2.list_primitives("component")) == orig_pcb_comps
    assert {n.name for n in pcb_v2.list_nets()} == orig_pcb_nets
    assert len(pcb_v2.get_board_outline()) == orig_outline_len

    # 2. Quickstart .eprj2 -> native V3 .epro2 -> reload
    v3_out = tmp_path / "quickstart_v3.epro2"
    res_v3 = runner.invoke(app, ["convert", str(qs_copy), str(v3_out), "--json"])
    assert res_v3.exit_code == 0, res_v3.output
    assert detect_archive_format(v3_out) == ArchiveFormat.NATIVE_EPRO2
    proj_v3, _ = read_native_project(v3_out)
    sch_v3 = SCH_Document.from_dict(proj_v3.schematics[0].pages[0].document_data)
    pcb_v3 = PCB_Document.from_dict(proj_v3.boards[0].document_data)
    lib_v3 = LIB_LibrariesList(include_standard_parts=False)
    lib_v3.import_library(proj_v3.libraries, overwrite=True)
    nl_v3 = SCH_Netlist().extract([sch_v3], lib_registry=lib_v3)
    assert len(sch_v3.list_primitives("component")) == orig_sch_comps
    assert len(nl_v3.nets) == orig_sch_nets
    assert len(pcb_v3.list_primitives("component")) == orig_pcb_comps
    assert {n.name for n in pcb_v3.list_nets()} == orig_pcb_nets
    assert len(pcb_v3.get_board_outline()) == orig_outline_len

    # 3. Quickstart .eprj2 -> jlceda .epro -> reload via EdaAPI
    jlc_out = tmp_path / "quickstart_jlc.epro"
    res_jlc = runner.invoke(app, ["convert", str(qs_copy), str(jlc_out), "--json"])
    assert res_jlc.exit_code == 0, res_jlc.output
    assert detect_archive_format(jlc_out) == ArchiveFormat.JLCEDA_EPRO
    api = EdaAPI(workspace_root=tmp_path)
    api.load_project(jlc_out)
    assert len(api.sch_Document.list_primitives("component")) == orig_sch_comps
    assert len(api.pcb_Document.list_primitives("component")) == orig_pcb_comps
    assert {n.name for n in api.pcb_Document.list_nets()} == orig_pcb_nets
    assert len(api.pcb_Document.get_board_outline()) == orig_outline_len

    # 4. CLI inspect on Quickstart .eprj2 directly
    res_ins = runner.invoke(app, ["inspect", str(qs_copy), "--json"])
    assert res_ins.exit_code == 0, res_ins.output
    ins_json = json.loads(res_ins.stdout)
    assert ins_json["format"] == ArchiveFormat.NATIVE_EPRJ2.value
    assert ins_json["board_count"] == 1
    assert ins_json["schematic_page_count"] == 1

    # 5. Strictly verify ZERO SQLite -shm / -wal sidecar files were created
    assert not (tmp_path / f"{qs_copy.name}-shm").exists()
    assert not (tmp_path / f"{qs_copy.name}-wal").exists()
    assert not (tmp_path / f"{qs_copy.name}-journal").exists()


# ---------------------------------------------------------------------------
# 7. Regression tests: standard-part name-collision overwrite & referential integrity
# ---------------------------------------------------------------------------


def test_standard_part_name_collision_sync_save_and_convert(tmp_path: Path) -> None:
    """Native footprints/symbols/sim-models sharing names with std parts must not corrupt libraries."""
    # Direct registry check: overwriting symbol, footprint, and sim model by name with new UUIDs
    reg = LIB_LibrariesList(include_standard_parts=True)
    new_sim = LIB_SimulationModel(
        uuid="custom-sim-2n7002",
        name="M2N7002",
        model_type="SPICE_MODEL",
        spice_text=".MODEL M2N7002 NMOS(VTO=2.0 KP=0.4)",
        pin_order=["3", "1", "2"],
    )
    reg.register_simulation_model(new_sim, overwrite=True)
    assert reg.get_device("NMOS_2N7002").simulation_model_uuid is None
    exported_after_sim = reg.export_library()
    reimported_sim = LIB_LibrariesList(include_standard_parts=False)
    reimported_sim.import_library(exported_after_sim, overwrite=True)

    # Build a native V2 .epro whose footprint is named "SOT-23" and symbol is named "SYM_R_0603"
    sym_uuid = "11223344556677889900aabbccddeeff"
    fp_uuid = "ffeeddccbbaa00998877665544332211"
    dev_uuid = "aabbccddeeff11223344556677889900"
    native_v2_src = tmp_path / "sot23_collision_v2.epro"
    project_json = {
        "config": {"title": "CollisionProj", "cbbProject": False, "editorVersion": "2.2.0"},
        "boards": {},
        "schematics": {},
        "pcbs": {},
        "symbols": {
            sym_uuid: {"uuid": sym_uuid, "title": "SYM_R_0603", "display_title": "SYM_R_0603", "type": 2, "desc": ""},
        },
        "footprints": {
            fp_uuid: {"uuid": fp_uuid, "title": "SOT-23", "display_title": "SOT-23", "type": 4, "desc": ""},
        },
        "devices": {
            dev_uuid: {
                "uuid": dev_uuid,
                "title": "CUSTOM_SOT23_PART",
                "display_title": "CUSTOM_SOT23_PART",
                "description": "",
                "attributes": {
                    "Symbol": sym_uuid,
                    "Footprint": fp_uuid,
                    "Designator": "Q?",
                    "Value": "Q_CUSTOM",
                },
            }
        },
    }
    sym_records = [
        ["DOCTYPE", "SYMBOL", "1.0"],
        ["HEAD", {"originX": 0, "originY": 0, "version": "2.1.20", "symbolType": 2}],
        ["PART", "SYM_R_0603.1", {"BBOX": [-20, -10, 20, 10]}],
        ["PIN", "e1", 1, 0, -20, 0, 10, 0, None, 0, 0, 1],
        ["ATTR", "e2", "e1", "NUMBER", "1", 0, 1, None, None, 0, "st1", 0],
        ["ATTR", "e3", "e1", "NAME", "G", 0, 1, None, None, 0, "st1", 0],
        ["PIN", "e4", 1, 1, 20, 0, 10, 180, None, 0, 0, 1],
        ["ATTR", "e5", "e4", "NUMBER", "2", 0, 1, None, None, 0, "st1", 0],
        ["ATTR", "e6", "e4", "NAME", "D", 0, 1, None, None, 0, "st1", 0],
    ]
    fp_records = [
        ["DOCTYPE", "FOOTPRINT", "1.3"],
        ["PAD", "p1", 0, "", 1, "1", -40, 0, 0, None, ["RECT", 24, 28, 0], [], 0, 0, 0, 1, 0, 2, 2, 0, 0, 0],
        ["PAD", "p2", 0, "", 1, "2", 40, 0, 0, None, ["RECT", 24, 28, 0], [], 0, 0, 0, 1, 0, 2, 2, 0, 0, 0],
    ]
    with zipfile.ZipFile(native_v2_src, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("project.json", json.dumps(project_json, ensure_ascii=False))
        zf.writestr(f"SYMBOL/{sym_uuid}.esym", serialize_v2_jsonl(sym_records))
        zf.writestr(f"FOOTPRINT/{fp_uuid}.efoo", serialize_v2_jsonl(fp_records))

    # Load into EdaAPI (include_standard_parts=True), sync, save .epro & .epro2, convert to V2 .epro
    api = EdaAPI(workspace_root=tmp_path, include_standard_parts=True)
    api.load_project(native_v2_src)
    api.sync_active_to_project()

    # Evicted standard parts (std-fp-sot23, std-sym-r-0603) must not leave dangling devices
    exported_lib = api.lib_LibrariesList.export_library()
    fresh_reg = LIB_LibrariesList(include_standard_parts=False)
    fresh_reg.import_library(exported_lib, overwrite=True)
    assert fresh_reg.get_footprint("SOT-23").uuid == fp_uuid
    assert fresh_reg.get_symbol("SYM_R_0603").uuid == sym_uuid
    assert fresh_reg.get_device("CUSTOM_SOT23_PART").uuid == dev_uuid

    saved_jlc = api.dmt_Project.save_project(tmp_path / "collision_jlc.epro", overwrite=True)
    saved_epro2 = api.dmt_Project.save_project(tmp_path / "collision_v3.epro2", overwrite=True)
    assert detect_archive_format(saved_jlc) == ArchiveFormat.JLCEDA_EPRO
    assert detect_archive_format(saved_epro2) == ArchiveFormat.NATIVE_EPRO2

    conv_v2 = tmp_path / "collision_conv_v2.epro"
    convert_project(saved_jlc, conv_v2, target_format="epro")
    assert detect_archive_format(conv_v2) == ArchiveFormat.NATIVE_EPRO_V2

    # Reload both saved_epro2 and conv_v2 cleanly
    for reloaded_path in (saved_epro2, conv_v2):
        api_rt = EdaAPI(workspace_root=tmp_path, include_standard_parts=True)
        api_rt.load_project(reloaded_path)
        assert api_rt.lib_LibrariesList.get_device("CUSTOM_SOT23_PART").footprint_uuid == fp_uuid


@pytest.mark.skipif(not PANELPRINT_EPRJ2.exists(), reason="Panel-print .eprj2 sample not present")
def test_real_panelprint_sync_save_and_convert_with_sot23_collision(tmp_path: Path) -> None:
    api = EdaAPI(workspace_root=tmp_path, include_standard_parts=True)
    api.load_project(PANELPRINT_EPRJ2)
    api.sync_active_to_project()

    out_epro2 = api.dmt_Project.save_project(tmp_path / "panel_out.epro2", overwrite=True)
    out_jlc = api.dmt_Project.save_project(tmp_path / "panel_out.epro", overwrite=True)
    assert detect_archive_format(out_epro2) == ArchiveFormat.NATIVE_EPRO2
    assert detect_archive_format(out_jlc) == ArchiveFormat.JLCEDA_EPRO

    out_v2 = tmp_path / "panel_out_v2.epro"
    convert_project(out_jlc, out_v2, target_format="epro")
    assert detect_archive_format(out_v2) == ArchiveFormat.NATIVE_EPRO_V2

    reloaded_v3, _ = read_native_project(out_epro2)
    reloaded_v2, _ = read_native_project(out_v2)
    assert reloaded_v3.name == reloaded_v2.name


# ---------------------------------------------------------------------------
# 8. EasyEDA Pro 4.1.128 CLI inspect/convert tombstones & project2.json compat
# ---------------------------------------------------------------------------


def test_cli_inspect_and_convert_triple_pipe_epro2_and_project2_compat(tmp_path: Path) -> None:
    # 1. Synthetic 4.1.128 .epro2 with ||| tombstones across RULE, RULE_SELECTOR, FOOTPRINT_NET, DELETE_DOC
    epru_text = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1}||{"docType":"CONFIG","uuid":"CONFIG","client":"c1","updateTime":1,"version":"1"}|',
            '{"type":"CONFIG","id":"DEFAULT","ticket":2}||{"title":"Synth41128"}|',
            '{"type":"DOCHEAD","ticket":1}||{"docType":"BOARD","uuid":"brd1","client":"c1","updateTime":1,"version":"1"}|',
            '{"type":"META","id":"META","ticket":2}||{"title":"MainBoard","zIndex":1}|',
            '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"pcb1","client":"c1","updateTime":1,"version":"1"}|',
            '{"type":"META","id":"META","ticket":2}||{"board":"brd1","title":"MainPCB"}|',
            '{"type":"BOARD","id":"BOARD","ticket":3}||{"path":[["R",0,0,1000,1000,0,0]]}|',
            '{"type":"RULE","id":"[\\"RULE\\",\\"SAFE\\",\\"Common\\"]","ticket":4}||{"clearance":10}|',
            '{"type":"RULE","id":"[\\"RULE\\",\\"SAFE\\",\\"Common\\"]","ticket":5,"firstTicket":4}|||',
            '{"type":"RULE_SELECTOR","id":"rs1","ticket":6}|||',
            '{"type":"FOOTPRINT_NET","id":"fn1","ticket":7}|||',
            '{"type":"DOCHEAD","ticket":1}||{"docType":"SYMBOL","uuid":"sym_deleted","client":"c1","updateTime":1,"version":"1"}|',
            '{"type":"META","id":"META","ticket":2}||{"title":"GoneSym"}|',
            '{"type":"DELETE_DOC","ticket":3}|||',
        ]
    ) + "\n"

    src_epro2 = tmp_path / "synth_41128.epro2"
    with zipfile.ZipFile(src_epro2, "w") as zf:
        zf.writestr(
            "project2.json",
            json.dumps(
                {
                    "title": "Synth41128",
                    "cbb_project": 0,
                    "editorVersion": "4.1.128",
                    "introduction": "",
                    "description": "Synthetic 4.1.128 archive",
                    "custom_tags": "[]",
                },
                ensure_ascii=False,
            ),
        )
        zf.writestr("Synth41128.epru", epru_text)

    res_ins = runner.invoke(app, ["inspect", str(src_epro2), "--json"])
    assert res_ins.exit_code == 0, res_ins.output
    ins = json.loads(res_ins.stdout)
    assert ins["format"] == ArchiveFormat.NATIVE_EPRO2.value
    assert ins["name"] == "Synth41128"
    assert ins["board_count"] == 1

    # Convert synthetic 4.1.128 .epro2 -> .epro2 and verify 4.1.128 project2.json schema
    out_epro2 = tmp_path / "out_41128.epro2"
    res_conv = runner.invoke(app, ["convert", str(src_epro2), str(out_epro2), "--format", "epro2", "--json"])
    assert res_conv.exit_code == 0, res_conv.output
    with zipfile.ZipFile(out_epro2, "r") as zf:
        p2 = json.loads(zf.read("project2.json").decode("utf-8"))
    assert "uuid" not in p2
    assert type(p2["cbb_project"]) is int
    assert p2["cbb_project"] == 0
    assert p2["custom_tags"] == "[]"

    # Convert fresh jlceda .epro -> .epro2 via CLI and verify 4.1.128 project2.json schema
    _, jlc_epro = _build_sample_jlceda_project(tmp_path, "fresh_for_41128.epro")
    fresh_epro2 = tmp_path / "fresh_to_41128.epro2"
    res_fresh = runner.invoke(app, ["convert", str(jlc_epro), str(fresh_epro2), "--format", "epro2", "--json"])
    assert res_fresh.exit_code == 0, res_fresh.output
    with zipfile.ZipFile(fresh_epro2, "r") as zf:
        p2_fresh = json.loads(zf.read("project2.json").decode("utf-8"))
    assert "uuid" not in p2_fresh
    assert type(p2_fresh["cbb_project"]) is int
    assert p2_fresh["cbb_project"] == 0
    assert p2_fresh["custom_tags"] == "[]"


@pytest.mark.skipif(
    not SAMPLE_41128_EPRO2.exists(),
    reason="Real EasyEDA Pro 4.1.128 .epro2 sample not present",
)
def test_cli_inspect_and_convert_real_41128_epro2_zero_sidecars(tmp_path: Path) -> None:
    def _sidecar_files() -> set[Path]:
        found: set[Path] = set()
        for pat in ("*-shm", "*-wal", "*-journal"):
            found.update(SAMPLE_DIR.rglob(pat))
        return found

    before_sidecars = _sidecar_files()

    res_ins = runner.invoke(app, ["inspect", str(SAMPLE_41128_EPRO2), "--json"])
    assert res_ins.exit_code == 0, res_ins.output
    ins = json.loads(res_ins.stdout)
    assert ins["format"] == ArchiveFormat.NATIVE_EPRO2.value
    assert ins["name"] == "示例工程_3D外壳设计"
    assert ins["board_count"] == 2
    assert ins["library_devices"] >= 85

    out_epro2 = tmp_path / "real_3d_roundtrip.epro2"
    res_conv = runner.invoke(app, ["convert", str(SAMPLE_41128_EPRO2), str(out_epro2), "--format", "epro2", "--json"])
    assert res_conv.exit_code == 0, res_conv.output
    with zipfile.ZipFile(out_epro2, "r") as zf:
        p2 = json.loads(zf.read("project2.json").decode("utf-8"))
    assert "uuid" not in p2
    assert type(p2["cbb_project"]) is int
    assert p2["cbb_project"] == 0
    assert p2["custom_tags"] == "[]"

    after_sidecars = _sidecar_files()
    assert after_sidecars == before_sidecars
    assert len(after_sidecars) == 0

