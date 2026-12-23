"""Independent black-box acceptance tests for Milestone M4 (eda, catalog, cli, E2E).

Verified against SPEC.md §5.4 and §6 observable contracts.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

import jlceda
from jlceda import EdaAPI, INTERFACE_CATALOG, eda, get_interface_catalog, verify_manifest
from jlceda.cli import app as cli_app
from jlceda.lib import (
    LIB_Classification,
    LIB_Device,
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_Symbol,
    LIB_SymbolPin,
    PadShape,
    PadType,
    PinElectricalType,
)
from jlceda.pcb import PCB_Document, PCB_LayerId
from jlceda.sch import SCH_Document


def _register_custom_sensor_device(api: EdaAPI) -> tuple[LIB_Device, LIB_Symbol]:
    sym = LIB_Symbol(
        uuid="sym-custom-sensor",
        name="CustomSensor",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(
                pin_number="1",
                pin_name="VCC",
                electrical_type=PinElectricalType.POWER_IN,
                x=-7.62,
                y=0.0,
            ),
            LIB_SymbolPin(
                pin_number="2",
                pin_name="SIG",
                electrical_type=PinElectricalType.OUTPUT,
                x=7.62,
                y=0.0,
            ),
            LIB_SymbolPin(
                pin_number="3",
                pin_name="GND",
                electrical_type=PinElectricalType.POWER_IN,
                x=0.0,
                y=-5.08,
            ),
        ],
    )
    fp = LIB_Footprint(
        uuid="fp-custom-sensor",
        name="SOT23_3_CUSTOM",
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=-1.5,
                y=0.0,
                width=0.9,
                height=1.0,
            ),
            LIB_FootprintPad(
                pad_number="2",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=1.5,
                y=0.0,
                width=0.9,
                height=1.0,
            ),
            LIB_FootprintPad(
                pad_number="3",
                shape=PadShape.ROUND,
                pad_type=PadType.THT,
                x=0.0,
                y=2.5,
                width=1.5,
                height=1.5,
                drill_diameter=0.8,
                layer=12,
            ),
        ],
    )
    dev = LIB_Device(
        uuid="dev-custom-sensor",
        name="TEMP_SENSOR_CUSTOM",
        lcsc_part="C777888",
        mpn="TMP-XYZ",
        manufacturer="JLC-Test",
        classification=LIB_Classification.IC,
        symbol_uuid=sym.uuid,
        footprint_uuid=fp.uuid,
        pin_map={"1": "1", "2": "2", "3": "3"},
    )
    api.lib_LibrariesList.register_symbol(sym)
    api.lib_LibrariesList.register_footprint(fp)
    api.lib_LibrariesList.register_device(dev)
    return dev, sym


def _build_valid_multisheet_routed_project(
    workspace: Path,
    epro_rel_path: str = "build/multisheet_e2e.epro",
) -> tuple[EdaAPI, Path]:
    api = EdaAPI(
        workspace_root=workspace,
        storage_path=workspace / "storage.json",
        include_standard_parts=True,
    )
    api.dmt_Project.create_project("E2E_MultiSheet_Board", description="Black-box E2E test")
    sch = api.dmt_Project.create_schematic("MainSch")
    page1 = sch.pages[0]
    page2 = api.dmt_Project.create_schematic_page(sch.uuid, "Page2")
    board_meta = api.dmt_Project.create_board("MainBoard", schematic_uuid=sch.uuid)

    # Custom 4-layer board preset before binding
    b_init = PCB_Document(doc_uuid=board_meta.uuid, name=board_meta.name, copper_layers=4)
    b_init.set_board_outline([(0.0, 0.0), (80.0, 0.0), (80.0, 60.0), (0.0, 60.0)], auto_close=True)
    api.dmt_Project.update_board_data(board_meta.uuid, b_init.to_dict())

    dev_sensor, sym_sensor = _register_custom_sensor_device(api)
    r_dev = api.lib_LibrariesList.get_device("R_0603")
    r_sym = api.lib_LibrariesList.get_symbol(r_dev.symbol_uuid)
    vcc_dev = api.lib_LibrariesList.get_device("PWR_VCC_3V3")
    vcc_sym = api.lib_LibrariesList.get_symbol(vcc_dev.symbol_uuid)
    gnd_dev = api.lib_LibrariesList.get_device("PWR_GND")
    gnd_sym = api.lib_LibrariesList.get_symbol(gnd_dev.symbol_uuid)

    # Sheet 1: U1 sensor + VCC_3V3 + GND + NetPort SENS_OUT
    api.bind_schematic(page1.uuid)
    api.sch_Document.place_device(dev_sensor, sym_sensor, designator="U1", x=0.0, y=0.0, value="TMP-XYZ")
    api.sch_Document.place_device(vcc_dev, vcc_sym, designator="#PWR1", x=-7.62, y=0.0)
    api.sch_Document.place_device(gnd_dev, gnd_sym, designator="#PWR2", x=0.0, y=-5.08)
    api.sch_Document.create_wire([(7.62, 0.0), (20.0, 0.0)])
    api.sch_Document.create_net_port("SENS_OUT", 20.0, 0.0, direction="OUTPUT")

    # Switch to Sheet 2 (auto-flushes Page1): R1 pulls SENS_OUT to GND
    api.bind_schematic(page2.uuid)
    api.sch_Document.place_device(r_dev, r_sym, designator="R1", x=0.0, y=0.0, value="10k")
    api.sch_Document.create_wire([(-5.08, 0.0), (-15.0, 0.0)])
    api.sch_Document.create_net_port("SENS_OUT", -15.0, 0.0, direction="INPUT")
    api.sch_Document.place_device(gnd_dev, gnd_sym, designator="#PWR3", x=5.08, y=0.0)

    # Bind board (syncs 4-layer stackup) and run project-wide ECO sync
    api.bind_board(board_meta.uuid)
    assert api.pcb_Layer.is_copper_layer(PCB_LayerId.INNER_1) is True
    eco = api.sync_schematic_to_pcb(auto_place_missing=True)
    assert set(eco["added"]) == {"U1", "R1"}

    # Position components inside 80x60 outline and route ALL nets cleanly (GND, SENS_OUT)
    u1_pcb = api.pcb_Document.move_component("U1", x=25.0, y=30.0, rotation=0.0)
    r1_pcb = api.pcb_Document.move_component("R1", x=45.0, y=30.0, rotation=0.0)

    # SENS_OUT connects U1.2 (26.5, 30.0) to R1.1
    u1_p2 = u1_pcb.world_pad_position("2")
    r1_p1 = r1_pcb.world_pad_position("1")
    api.pcb_Document.create_track(u1_p2, (35.0, 30.0), width=0.25, layer=1, net_name="SENS_OUT")
    api.pcb_Document.create_via(35.0, 30.0, diameter=0.6, drill_diameter=0.3, net_name="SENS_OUT", start_layer=1, end_layer=2)
    api.pcb_Document.create_track((35.0, 30.0), (40.0, 30.0), width=0.25, layer=2, net_name="SENS_OUT")
    api.pcb_Document.create_via(40.0, 30.0, diameter=0.6, drill_diameter=0.3, net_name="SENS_OUT", start_layer=1, end_layer=2)
    api.pcb_Document.create_track((40.0, 30.0), r1_p1, width=0.25, layer=1, net_name="SENS_OUT")

    # GND connects U1.3 (THT MULTI_LAYER at 25.0, 32.5) to R1.2 via bottom layer + via
    u1_p3 = u1_pcb.world_pad_position("3")
    r1_p2 = r1_pcb.world_pad_position("2")
    api.pcb_Document.create_track(u1_p3, (48.0, 36.0), width=0.25, layer=2, net_name="GND")
    api.pcb_Document.create_via(48.0, 36.0, diameter=0.6, drill_diameter=0.3, net_name="GND", start_layer=1, end_layer=2)
    api.pcb_Document.create_track((48.0, 36.0), r1_p2, width=0.25, layer=1, net_name="GND")

    assert api.pcb_Document.compute_ratsnest() == []

    # Verify ERC & DRC clean before save
    all_pages = [
        SCH_Document.from_dict(p.document_data)
        for s in api.dmt_Project.get_project_info().schematics
        for p in s.pages
    ]
    erc_report = api.sch_DRC.check(all_pages, lib_registry=api.lib_LibrariesList, raise_on_error=True)
    assert erc_report.error_count == 0
    drc_report = api.pcb_DRC.check(api.pcb_Document, raise_on_error=True)
    assert drc_report.error_count == 0

    api.sync_active_to_project()
    epro_path = api.dmt_Project.save_project(epro_rel_path, overwrite=True)
    return api, epro_path


# ---------------------------------------------------------------------------
# 1. EdaAPI Facade Lifecycle, Auto-Flush, Layer Sync & E2E Roundtrip
# ---------------------------------------------------------------------------


def test_eda_facade_singleton_and_auto_flush_layer_sync(tmp_path: Path) -> None:
    expected_attrs = [
        "sys_Environment",
        "sys_FileManager",
        "sys_Storage",
        "sys_MessageBus",
        "sys_ToastMessage",
        "sys_Dialog",
        "sys_Bridge",
        "dmt_Project",
        "dmt_SelectControl",
        "dmt_EditorControl",
        "lib_LibrariesList",
        "sch_Document",
        "sch_SelectControl",
        "sch_Netlist",
        "sch_DRC",
        "sch_ManufactureData",
        "pcb_Document",
        "pcb_SelectControl",
        "pcb_Layer",
        "pcb_DRC",
        "pcb_ManufactureData",
    ]
    for attr in expected_attrs:
        assert hasattr(eda, attr), f"Missing EdaAPI attribute: {attr}"

    api = EdaAPI(workspace_root=tmp_path / "ws1")
    api.dmt_Project.create_project("FlushSync")
    sch = api.dmt_Project.create_schematic("Sch1")
    p1 = sch.pages[0]
    p2 = api.dmt_Project.create_schematic_page(sch.uuid, "Page2")

    b1_meta = api.dmt_Project.create_board("Board2L", schematic_uuid=sch.uuid)
    b2_meta = api.dmt_Project.create_board("Board4L", schematic_uuid=sch.uuid)
    b4 = PCB_Document(doc_uuid=b2_meta.uuid, name="Board4L", copper_layers=4)
    api.dmt_Project.update_board_data(b2_meta.uuid, b4.to_dict())

    # Bind p1, add text, switch to p2 -> p1 must be auto-flushed into project
    api.bind_schematic(p1.uuid)
    api.sch_Document.create_text("AutoFlushed", 1.0, 2.0)
    api.bind_schematic(p2.uuid)
    p1_reloaded = SCH_Document.from_dict(api.dmt_Project.get_schematic_page(p1.uuid).document_data)
    assert len(p1_reloaded.list_primitives(kind="text")) == 1

    # Bind Board2L -> 2 layers, add track, switch to Board4L -> Board2L auto-flushed + pcb_Layer synced to 4 layers
    api.bind_board(b1_meta.uuid)
    assert api.pcb_Layer.is_copper_layer(PCB_LayerId.INNER_1) is False
    api.pcb_Document.create_track((0.0, 0.0), (10.0, 0.0), width=0.2, layer=1)
    api.bind_board(b2_meta.uuid)
    assert api.pcb_Layer.is_copper_layer(PCB_LayerId.INNER_1) is True
    b1_reloaded = PCB_Document.from_dict(api.dmt_Project.get_board(b1_meta.uuid).document_data)
    assert len(b1_reloaded.list_primitives(kind="line")) == 1


def test_eda_full_e2e_workflow_save_reload_and_mfg_export(tmp_path: Path) -> None:
    _, epro_path = _build_valid_multisheet_routed_project(tmp_path / "ws_e2e")

    # Reload into a brand-new EdaAPI instance
    api2 = EdaAPI(workspace_root=tmp_path / "ws_reload")
    loaded = api2.load_project(epro_path)
    assert loaded.name == "E2E_MultiSheet_Board"
    # Custom device from libraries/library.json must be restored into lib_LibrariesList
    restored_dev = api2.lib_LibrariesList.get_device("TEMP_SENSOR_CUSTOM")
    assert restored_dev.lcsc_part == "C777888"
    assert api2.pcb_Layer.is_copper_layer(PCB_LayerId.INNER_1) is True

    # Re-run ERC across all reloaded pages & DRC on reloaded board
    pages = [
        SCH_Document.from_dict(p.document_data)
        for s in loaded.schematics
        for p in s.pages
    ]
    assert api2.sch_DRC.check(pages, lib_registry=api2.lib_LibrariesList, raise_on_error=True).error_count == 0
    assert api2.pcb_DRC.check(api2.pcb_Document, raise_on_error=True).error_count == 0

    mfg_dir = tmp_path / "mfg_bundle"
    files = api2.pcb_ManufactureData.export_all(api2.pcb_Document, mfg_dir)
    assert (mfg_dir / "BOM.csv").exists()
    assert (mfg_dir / "CPL.csv").exists()
    assert (mfg_dir / "netlist_report.json").exists()
    assert any(p.suffix == ".drl" for p in files.values())


# ---------------------------------------------------------------------------
# 2. Catalog, AST Manifest Verifier & Documentation Sync
# ---------------------------------------------------------------------------


def test_catalog_manifest_verification_and_docs_sync() -> None:
    entries = eda.catalog()
    assert entries == INTERFACE_CATALOG
    assert len(entries) == len(get_interface_catalog())
    domains = {e.domain for e in entries}
    assert domains == {"eda", "sys", "dmt", "lib", "sch", "pcb"}

    for dom in domains:
        filtered = eda.catalog(domain=dom)
        assert len(filtered) > 0
        assert all(e.domain == dom for e in filtered)

    report = verify_manifest(strict=True)
    assert report["ok"] is True
    assert report["missing"] == []
    assert report["signature_mismatches"] == []
    assert report["stubs"] == []
    assert report["missing_eda_attrs"] == []
    assert report["duplicate_interface_ids"] == []
    assert report["verified_entries"] == len(entries)

    # Verify docs/INTERFACE_CATALOG.md matches live catalog 100%
    repo_root = Path(__file__).resolve().parent.parent
    catalog_md = (repo_root / "docs" / "INTERFACE_CATALOG.md").read_text(encoding="utf-8")
    m = re.search(r"Total declared interfaces:\s*\*\*(\d+)\*\*", catalog_md)
    assert m is not None
    assert int(m.group(1)) == len(entries)
    for entry in entries:
        assert f"`{entry.interface_id}`" in catalog_md, f"Missing {entry.interface_id} in INTERFACE_CATALOG.md"


# ---------------------------------------------------------------------------
# 3. CLI Happy Paths & Error Paths (`jlceda`)
# ---------------------------------------------------------------------------


def test_cli_happy_and_error_paths(tmp_path: Path) -> None:
    runner = CliRunner()

    res_cat = runner.invoke(cli_app, ["catalog", "--json"])
    assert res_cat.exit_code == 0
    cat_data = json.loads(res_cat.stdout)
    assert len(cat_data) == len(eda.catalog())

    res_man = runner.invoke(cli_app, ["verify-manifest", "--strict"])
    assert res_man.exit_code == 0
    assert "PASSED" in res_man.stdout

    # Build clean routed .epro for CLI tests
    _, valid_epro = _build_valid_multisheet_routed_project(tmp_path / "cli_valid")
    assert runner.invoke(cli_app, ["inspect", str(valid_epro)]).exit_code == 0
    assert runner.invoke(cli_app, ["erc", str(valid_epro)]).exit_code == 0
    assert runner.invoke(cli_app, ["drc", str(valid_epro)]).exit_code == 0
    assert runner.invoke(cli_app, ["validate", str(valid_epro)]).exit_code == 0

    cli_mfg_out = tmp_path / "cli_mfg_out"
    res_mfg = runner.invoke(cli_app, ["export-mfg", str(valid_epro), "--out", str(cli_mfg_out)])
    assert res_mfg.exit_code == 0
    assert (cli_mfg_out / "BOM.csv").exists()
    assert (cli_mfg_out / "CPL.csv").exists()
    assert (cli_mfg_out / "netlist_report.json").exists()

    # Error path 1: non-existent .epro
    assert runner.invoke(cli_app, ["inspect", str(tmp_path / "no_such.epro")]).exit_code != 0

    # Error path 2: failing ERC (unannotated R?) -> erc & validate exit non-zero
    api_erc_fail = EdaAPI(workspace_root=tmp_path / "cli_erc_fail")
    api_erc_fail.dmt_Project.create_project("ErcFail")
    s = api_erc_fail.dmt_Project.create_schematic("S1")
    api_erc_fail.bind_schematic(s.pages[0].uuid)
    r_dev = api_erc_fail.lib_LibrariesList.get_device("R_0603")
    api_erc_fail.sch_Document.place_device(r_dev, api_erc_fail.lib_LibrariesList.get_symbol(r_dev.symbol_uuid), "R?", 0.0, 0.0)
    api_erc_fail.sync_active_to_project()
    erc_fail_epro = api_erc_fail.dmt_Project.save_project("erc_fail.epro")
    assert runner.invoke(cli_app, ["erc", str(erc_fail_epro)]).exit_code != 0
    assert runner.invoke(cli_app, ["validate", str(erc_fail_epro)]).exit_code != 0

    # Error path 3: 0 boards -> drc & export-mfg exit non-zero
    assert runner.invoke(cli_app, ["drc", str(erc_fail_epro)]).exit_code != 0
    assert runner.invoke(cli_app, ["export-mfg", str(erc_fail_epro), "--out", str(tmp_path / "x")]).exit_code != 0

    # Error path 4: >1 boards without --board exits non-zero; with --board succeeds; failing DRC exits non-zero
    api_multi = EdaAPI(workspace_root=tmp_path / "cli_multi_board")
    api_multi.dmt_Project.create_project("MultiBoard")
    b_good = api_multi.dmt_Project.create_board("GoodBoard")
    b_bad = api_multi.dmt_Project.create_board("BadBoard")
    good_doc = PCB_Document(doc_uuid=b_good.uuid, name="GoodBoard")
    good_doc.set_board_outline([(0.0, 0.0), (40.0, 0.0), (40.0, 30.0), (0.0, 30.0)], auto_close=True)
    bad_doc = PCB_Document(doc_uuid=b_bad.uuid, name="BadBoard")  # no outline -> DRC001 error
    api_multi.dmt_Project.update_board_data(b_good.uuid, good_doc.to_dict())
    api_multi.dmt_Project.update_board_data(b_bad.uuid, bad_doc.to_dict())
    multi_epro = api_multi.dmt_Project.save_project("multi.epro")

    assert runner.invoke(cli_app, ["drc", str(multi_epro)]).exit_code != 0
    assert runner.invoke(cli_app, ["export-mfg", str(multi_epro), "--out", str(tmp_path / "m_out")]).exit_code != 0
    assert runner.invoke(cli_app, ["drc", str(multi_epro), "--board", "GoodBoard"]).exit_code == 0
    assert runner.invoke(cli_app, ["drc", str(multi_epro), "--board", "BadBoard"]).exit_code != 0
    assert runner.invoke(cli_app, ["export-mfg", str(multi_epro), "--board", "GoodBoard", "--out", str(tmp_path / "m_good")]).exit_code == 0
    assert runner.invoke(cli_app, ["validate", str(multi_epro)]).exit_code != 0


def test_installed_console_script_verify_manifest() -> None:
    proc = subprocess.run(
        ["jlceda", "verify-manifest", "--strict"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0
    assert "PASSED" in proc.stdout

    py_proc = subprocess.run(
        [sys.executable, "-c", "import jlceda; r = jlceda.eda.verify_manifest(strict=True); assert r['ok']"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert py_proc.returncode == 0
