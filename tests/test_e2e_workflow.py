"""End-to-end engineering workflow test from project creation to manufacturing & CLI validation."""

from __future__ import annotations

import csv
import json
import subprocess
from pathlib import Path

from jlceda import EdaAPI
from jlceda.lib import (
    LIB_Classification,
    LIB_Device,
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_SimulationModel,
    LIB_Symbol,
    LIB_SymbolPin,
    PadShape,
    PadType,
    PinElectricalType,
)
from jlceda.pcb import PCB_LayerId


def test_full_end_to_end_design_workflow(tmp_path: Path) -> None:
    # 1. Initialize unified EdaAPI workspace
    api = EdaAPI(
        workspace_root=tmp_path,
        storage_path=tmp_path / "eda_state.json",
    )
    api.sys_Storage.set_item("last_project", "E2E_Controller")
    events_seen: list[str] = []
    api.sys_MessageBus.subscribe("eda.*", lambda evt: events_seen.append(evt.topic))

    # 2. Create project with multi-sheet schematic and 4-layer PCB
    proj = api.dmt_Project.create_project("E2E_Controller", description="End-to-end verification board")
    folder = api.dmt_Project.create_folder("Hardware")
    sch = api.dmt_Project.create_schematic("ControllerSch", folder_uuid=folder.uuid)
    page1 = sch.pages[0]
    page2 = api.dmt_Project.create_schematic_page(sch.uuid, "IO_Stage")
    brd = api.dmt_Project.create_board("ControllerPCB", schematic_uuid=sch.uuid, folder_uuid=folder.uuid)

    # 3. Register custom IC + SPICE model in LIB_LibrariesList
    buf_sym = LIB_Symbol(
        uuid="e2e-sym-buf",
        name="BUF_2P",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="IN", electrical_type=PinElectricalType.PASSIVE, x=-5.08, y=0.0),
            LIB_SymbolPin(pin_number="2", pin_name="OUT", electrical_type=PinElectricalType.PASSIVE, x=5.08, y=0.0),
        ],
    )
    buf_fp = LIB_Footprint(
        uuid="e2e-fp-buf",
        name="SOIC-2_TEST",
        pads=[
            LIB_FootprintPad(pad_number="1", shape=PadShape.RECT, pad_type=PadType.SMD, x=-1.5, y=0.0, width=1.0, height=1.0, layer=1),
            LIB_FootprintPad(pad_number="2", shape=PadShape.RECT, pad_type=PadType.SMD, x=1.5, y=0.0, width=1.0, height=1.0, layer=1),
        ],
    )
    buf_spice = LIB_SimulationModel(
        uuid="e2e-sim-buf",
        name="BUF_MODEL",
        model_type="SPICE_SUBCKT",
        spice_text=".SUBCKT BUF_MODEL 1 2\nR1 1 2 10\n.ENDS",
        pin_order=["1", "2"],
    )
    buf_dev = LIB_Device(
        uuid="e2e-dev-buf",
        name="BUF_2P_IC",
        lcsc_part="C999001",
        mpn="BUF-2P",
        manufacturer="JLC-TEST",
        classification=LIB_Classification.IC,
        symbol_uuid=buf_sym.uuid,
        footprint_uuid=buf_fp.uuid,
        simulation_model_uuid=buf_spice.uuid,
        pin_map={"1": "1", "2": "2"},
    )
    api.lib_LibrariesList.register_symbol(buf_sym)
    api.lib_LibrariesList.register_footprint(buf_fp)
    api.lib_LibrariesList.register_simulation_model(buf_spice)
    api.lib_LibrariesList.register_device(buf_dev)

    dev_r = api.lib_LibrariesList.get_device("R_0603")
    sym_r = api.lib_LibrariesList.get_symbol(dev_r.symbol_uuid)
    dev_c = api.lib_LibrariesList.get_device("C_0603")
    sym_c = api.lib_LibrariesList.get_symbol(dev_c.symbol_uuid)

    # 4. Capture Sheet 1 & Sheet 2 connected via NetPort + GND flag
    api.bind_schematic(page1.uuid)
    r1 = api.sch_Document.place_device(dev_r, sym_r, "R1", x=0.0, y=0.0, value="1k")
    u1 = api.sch_Document.place_device(buf_dev, buf_sym, "U1", x=30.0, y=0.0, value="BUF-2P")
    api.sch_Document.create_wire([r1.world_pin_position("2"), u1.world_pin_position("1")], net_name="NET_IN")
    api.sch_Document.create_net_flag("VCC_3V3", *r1.world_pin_position("1").to_tuple(), flag_type="POWER")
    api.sch_Document.create_net_port("STAGE_LINK", *u1.world_pin_position("2").to_tuple(), direction="OUTPUT")

    api.bind_schematic(page2.uuid)
    c1 = api.sch_Document.place_device(dev_c, sym_c, "C1", x=0.0, y=0.0, value="100nF")
    api.sch_Document.create_net_port("STAGE_LINK", *c1.world_pin_position("1").to_tuple(), direction="INPUT")
    api.sch_Document.create_net_flag("GND", *c1.world_pin_position("2").to_tuple(), flag_type="GND")

    # 5. Project-wide ERC, netlist, and BOM verification
    api.sync_active_to_project()
    s1_doc = api.bind_schematic(page1.uuid)
    s2_doc = api.dmt_Project.get_schematic_page(page2.uuid)
    from jlceda.sch import SCH_Document

    all_sheets = [s1_doc, SCH_Document.from_dict(s2_doc.document_data)]
    erc_report = api.sch_DRC.check(all_sheets, lib_registry=api.lib_LibrariesList, raise_on_error=True)
    assert erc_report.passed is True

    spice_txt = api.sch_ManufactureData.export_netlist(all_sheets, lib_registry=api.lib_LibrariesList, fmt="spice")
    assert ".SUBCKT BUF_MODEL" in spice_txt

    sch_bom_path = tmp_path / "sch_bom.csv"
    api.sch_ManufactureData.export_bom_csv(all_sheets, lib_registry=api.lib_LibrariesList, output_path=sch_bom_path)
    assert sch_bom_path.exists()

    # 6. Bind 4-layer PCB, set outline, ECO-sync, place & route cleanly
    api.bind_board(brd.uuid)
    api.pcb_Layer.set_copper_layers(4)
    api.pcb_Document.set_board_outline([(0, 0), (60, 0), (60, 40), (0, 40)], auto_close=True)

    eco = api.sync_schematic_to_pcb(auto_place_missing=True)
    assert set(eco["added"]) == {"R1", "U1", "C1"}
    assert eco["nets"] == 4

    # Position components cleanly with plenty of clearance
    pcb_r1 = api.pcb_Document.move_component("R1", x=10.0, y=20.0)
    pcb_u1 = api.pcb_Document.move_component("U1", x=25.0, y=20.0)
    pcb_c1 = api.pcb_Document.move_component("C1", x=40.0, y=20.0)

    # Route NET_IN (R1.2 -> U1.1) on TopLayer
    api.pcb_Document.create_track(
        pcb_r1.world_pad_position("2"),
        pcb_u1.world_pad_position("1"),
        width=0.25,
        layer=PCB_LayerId.TOP_LAYER,
        net_name="NET_IN",
    )
    # Route STAGE_LINK (U1.2 -> via -> Inner1 -> via -> C1.1)
    p_u1_2 = pcb_u1.world_pad_position("2")
    p_c1_1 = pcb_c1.world_pad_position("1")
    api.pcb_Document.create_track(p_u1_2, (30.0, 20.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="STAGE_LINK")
    api.pcb_Document.create_via(30.0, 20.0, diameter=0.50, drill_diameter=0.25, net_name="STAGE_LINK", start_layer=1, end_layer=2)
    api.pcb_Document.create_track((30.0, 20.0), (35.0, 20.0), width=0.25, layer=PCB_LayerId.INNER_1, net_name="STAGE_LINK")
    api.pcb_Document.create_via(35.0, 20.0, diameter=0.50, drill_diameter=0.25, net_name="STAGE_LINK", start_layer=1, end_layer=2)
    api.pcb_Document.create_track((35.0, 20.0), p_c1_1, width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="STAGE_LINK")

    assert api.pcb_Document.compute_ratsnest() == []
    drc_report = api.pcb_DRC.check(api.pcb_Document, raise_on_error=True)
    assert drc_report.passed is True
    assert drc_report.error_count == 0

    # 7. Sync and save .epro, reload into fresh API, and run CLI validation & manufacturing export
    api.sync_active_to_project()
    epro_path = api.dmt_Project.save_project("e2e_controller.epro")
    assert epro_path.exists()
    assert "eda.project.synced" in events_seen

    reloaded_api = EdaAPI(workspace_root=tmp_path)
    reloaded_proj = reloaded_api.load_project(epro_path)
    assert reloaded_proj.uuid == proj.uuid
    assert reloaded_api.pcb_Document.compute_ratsnest() == []
    assert reloaded_api.pcb_DRC.check(reloaded_api.pcb_Document, raise_on_error=True).passed is True

    mfg_out = tmp_path / "e2e_mfg"
    val_proc = subprocess.run(
        ["jlceda", "validate", str(epro_path), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert val_proc.returncode == 0, val_proc.stderr
    assert json.loads(val_proc.stdout)["passed"] is True

    mfg_proc = subprocess.run(
        ["jlceda", "export-mfg", str(epro_path), "--out", str(mfg_out), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert mfg_proc.returncode == 0, mfg_proc.stderr
    assert (mfg_out / "Gerber_TopLayer.GTL").exists()
    assert (mfg_out / "Gerber_InnerLayer1.G1").exists()
    assert (mfg_out / "Gerber_BoardOutlineLayer.GKO").exists()
    assert (mfg_out / "Drill_Through.drl").exists()
    assert (mfg_out / "CPL.csv").exists()
    assert (mfg_out / "BOM.csv").exists()
    assert (mfg_out / "netlist_report.json").exists()

    with (mfg_out / "BOM.csv").open("r", encoding="utf-8", newline="") as f:
        bom_rows = list(csv.DictReader(f))
    assert len(bom_rows) == 3
