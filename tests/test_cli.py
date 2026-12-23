"""CLI tests for `jlceda` Typer application and console entrypoint."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from typer.testing import CliRunner

from jlceda import EdaAPI
from jlceda.cli import app
from jlceda.pcb import PCB_LayerId

runner = CliRunner()


def _create_clean_project_epro(workspace: Path, filename: str = "clean.epro") -> Path:
    api = EdaAPI(workspace_root=workspace)
    api.dmt_Project.create_project("CliCleanProj")
    sch = api.dmt_Project.create_schematic("Main")
    brd = api.dmt_Project.create_board("MainBoard", schematic_uuid=sch.uuid)

    api.bind_schematic(sch.pages[0].uuid)
    dev_r = api.lib_LibrariesList.get_device("R_0603")
    sym_r = api.lib_LibrariesList.get_symbol(dev_r.symbol_uuid)
    dev_hdr = api.lib_LibrariesList.get_device("HDR_1x4")
    sym_hdr = api.lib_LibrariesList.get_symbol(dev_hdr.symbol_uuid)

    r1 = api.sch_Document.place_device(dev_r, sym_r, "R1", x=0.0, y=10.0, value="10k")
    j1 = api.sch_Document.place_device(dev_hdr, sym_hdr, "J1", x=40.0, y=0.0)
    api.sch_Document.create_net_flag("VCC", *r1.world_pin_position("1").to_tuple(), flag_type="NET_LABEL")
    api.sch_Document.create_net_flag("SIG", *r1.world_pin_position("2").to_tuple(), flag_type="NET_LABEL")
    api.sch_Document.create_net_flag("VCC", *j1.world_pin_position("1").to_tuple(), flag_type="NET_LABEL")
    api.sch_Document.create_net_flag("SIG", *j1.world_pin_position("2").to_tuple(), flag_type="NET_LABEL")
    api.sch_Document.create_net_flag("GND", *j1.world_pin_position("3").to_tuple(), flag_type="GND")
    api.sch_Document.create_net_flag("NC_BUS", *j1.world_pin_position("4").to_tuple(), flag_type="NET_LABEL")

    api.bind_board(brd.uuid)
    api.pcb_Document.set_board_outline([(0, 0), (50, 0), (50, 40), (0, 40)], auto_close=True)
    api.sync_schematic_to_pcb(auto_place_missing=False)

    fp_0603 = api.lib_LibrariesList.get_footprint("0603_SMD")
    fp_hdr = api.lib_LibrariesList.get_footprint("HDR_1x4_2.54MM")
    pcb_r1 = api.pcb_Document.place_component("R1", fp_0603, x=10.0, y=20.0)
    pcb_j1 = api.pcb_Document.place_component("J1", fp_hdr, x=25.0, y=20.0)
    api.sync_schematic_to_pcb(auto_place_missing=False)

    p_r1_1 = pcb_r1.world_pad_position("1")
    p_j1_1 = pcb_j1.world_pad_position("1")
    api.pcb_Document.create_track(p_r1_1, (p_r1_1.x, 25.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")
    api.pcb_Document.create_track((p_r1_1.x, 25.0), (p_j1_1.x, 25.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")
    api.pcb_Document.create_track((p_j1_1.x, 25.0), p_j1_1, width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")

    p_r1_2 = pcb_r1.world_pad_position("2")
    p_j1_2 = pcb_j1.world_pad_position("2")
    api.pcb_Document.create_track(p_r1_2, (14.0, 14.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="SIG")
    api.pcb_Document.create_via(14.0, 14.0, diameter=0.50, drill_diameter=0.25, net_name="SIG")
    api.pcb_Document.create_track((14.0, 14.0), (p_j1_2.x, 14.0), width=0.25, layer=PCB_LayerId.BOTTOM_LAYER, net_name="SIG")
    api.pcb_Document.create_track((p_j1_2.x, 14.0), p_j1_2, width=0.25, layer=PCB_LayerId.BOTTOM_LAYER, net_name="SIG")

    api.sync_active_to_project()
    return api.dmt_Project.save_project(filename)


def test_cli_catalog_and_verify_manifest() -> None:
    res_cat = runner.invoke(app, ["catalog", "--domain", "pcb", "--json"])
    assert res_cat.exit_code == 0
    parsed = json.loads(res_cat.stdout)
    assert len(parsed) > 0
    assert all(item["domain"] == "pcb" for item in parsed)

    res_man = runner.invoke(app, ["verify-manifest", "--strict", "--json"])
    assert res_man.exit_code == 0
    man = json.loads(res_man.stdout)
    assert man["ok"] is True
    assert man["stubs"] == []


def test_cli_project_commands_happy_paths(tmp_path: Path) -> None:
    epro = _create_clean_project_epro(tmp_path)

    res_ins = runner.invoke(app, ["inspect", str(epro), "--json"])
    assert res_ins.exit_code == 0
    ins_data = json.loads(res_ins.stdout)
    assert ins_data["name"] == "CliCleanProj"
    assert ins_data["board_count"] == 1

    res_erc = runner.invoke(app, ["erc", str(epro), "--json"])
    assert res_erc.exit_code == 0
    assert json.loads(res_erc.stdout)["passed"] is True

    res_drc = runner.invoke(app, ["drc", str(epro), "--json"])
    assert res_drc.exit_code == 0
    assert json.loads(res_drc.stdout)["passed"] is True

    res_val = runner.invoke(app, ["validate", str(epro), "--json"])
    assert res_val.exit_code == 0
    assert json.loads(res_val.stdout)["passed"] is True

    mfg_dir = tmp_path / "mfg_out"
    res_mfg = runner.invoke(app, ["export-mfg", str(epro), "--out", str(mfg_dir), "--json"])
    assert res_mfg.exit_code == 0
    mfg_data = json.loads(res_mfg.stdout)
    assert (mfg_dir / "Gerber_TopLayer.GTL").exists()
    assert (mfg_dir / "BOM.csv").exists()
    assert (mfg_dir / "CPL.csv").exists()
    assert "files" in mfg_data


def test_cli_board_selection_and_failure_exit_codes(tmp_path: Path) -> None:
    # 1. Multi-board project requires --board for drc & export-mfg
    api = EdaAPI(workspace_root=tmp_path)
    api.dmt_Project.create_project("MultiBoard")
    sch = api.dmt_Project.create_schematic("S1")
    b1 = api.dmt_Project.create_board("B1", schematic_uuid=sch.uuid)
    b2 = api.dmt_Project.create_board("B2", schematic_uuid=sch.uuid)

    api.bind_board(b1.uuid)
    api.pcb_Document.set_board_outline([(0, 0), (20, 0), (20, 20), (0, 20)], auto_close=True)
    api.bind_board(b2.uuid)
    api.pcb_Document.set_board_outline([(0, 0), (25, 0), (25, 25), (0, 25)], auto_close=True)
    api.sync_active_to_project()
    multi_epro = api.dmt_Project.save_project("multi.epro")

    assert runner.invoke(app, ["drc", str(multi_epro)]).exit_code != 0
    assert runner.invoke(app, ["export-mfg", str(multi_epro), "--out", str(tmp_path / "o1")]).exit_code != 0
    assert runner.invoke(app, ["drc", str(multi_epro), "--board", "B1"]).exit_code == 0
    assert runner.invoke(app, ["drc", str(multi_epro), "--board", "MissingBoard"]).exit_code != 0

    # 2. Zero-board project fails drc / export-mfg
    api_zero = EdaAPI(workspace_root=tmp_path)
    api_zero.dmt_Project.create_project("ZeroBoard")
    api_zero.dmt_Project.create_schematic("S1")
    zero_epro = api_zero.dmt_Project.save_project("zero.epro")
    assert runner.invoke(app, ["drc", str(zero_epro)]).exit_code != 0
    assert runner.invoke(app, ["export-mfg", str(zero_epro), "--out", str(tmp_path / "o2")]).exit_code != 0

    # 3. Failing ERC and DRC return non-zero exit codes
    api_bad = EdaAPI(workspace_root=tmp_path)
    api_bad.dmt_Project.create_project("BadDesign")
    s_bad = api_bad.dmt_Project.create_schematic("Main")
    b_bad = api_bad.dmt_Project.create_board("MainBoard", schematic_uuid=s_bad.uuid)
    api_bad.bind_schematic(s_bad.pages[0].uuid)
    dev_r = api_bad.lib_LibrariesList.get_device("R_0603")
    sym_r = api_bad.lib_LibrariesList.get_symbol(dev_r.symbol_uuid)
    api_bad.sch_Document.place_device(dev_r, sym_r, "R?", x=0.0, y=0.0)
    api_bad.bind_board(b_bad.uuid)
    # Missing outline triggers DRC001 error
    api_bad.sync_active_to_project()
    bad_epro = api_bad.dmt_Project.save_project("bad.epro")

    assert runner.invoke(app, ["erc", str(bad_epro)]).exit_code != 0
    assert runner.invoke(app, ["drc", str(bad_epro)]).exit_code != 0
    assert runner.invoke(app, ["validate", str(bad_epro)]).exit_code != 0
    assert runner.invoke(app, ["inspect", str(tmp_path / "missing.epro")]).exit_code != 0


def test_installed_console_entrypoint_verify_manifest() -> None:
    proc = subprocess.run(
        ["jlceda", "verify-manifest", "--strict", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert sys.version_info >= (3, 11)
