"""Unit and integration tests for jlceda.eda (EdaAPI facade and default singleton)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import jlceda
from jlceda import EdaAPI, eda
from jlceda.core.errors import NotFoundError, StateError, ValidationError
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
from jlceda.pcb import PCB_LayerId


def test_default_singleton_and_all_domain_attributes() -> None:
    assert isinstance(eda, EdaAPI)
    assert jlceda.eda is eda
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
        assert hasattr(eda, attr), f"Missing attribute: {attr}"
    assert eda.pcb_Layer is eda.pcb_Document.layer_stack


def test_bind_schematic_and_board_auto_flush_and_roundtrip(tmp_path: Path) -> None:
    api = EdaAPI(
        workspace_root=tmp_path,
        storage_path=tmp_path / "settings.json",
    )
    api.dmt_Project.create_project("FacadeProj")
    sch = api.dmt_Project.create_schematic("MainSch")
    page1 = sch.pages[0]
    page2 = api.dmt_Project.create_schematic_page(sch.uuid, "Page2")
    brd1 = api.dmt_Project.create_board("BoardA", schematic_uuid=sch.uuid)
    brd2 = api.dmt_Project.create_board("BoardB", schematic_uuid=sch.uuid)

    dev_r = api.lib_LibrariesList.get_device("R_0603")
    sym_r = api.lib_LibrariesList.get_symbol(dev_r.symbol_uuid)

    # Edit page1, then switch to page2 -> page1 must auto-flush
    api.bind_schematic(page1.uuid)
    api.sch_Document.place_device(dev_r, sym_r, "R1", x=0.0, y=0.0, value="10k")
    api.sch_SelectControl.select_components(["R1"])
    assert len(api.sch_SelectControl.get_selected_primitives()) == 1

    api.bind_schematic(page2.uuid)
    assert api.sch_Document.name == "Page2"
    assert api.sch_Document.list_primitives("component") == []
    api.sch_Document.place_device(dev_r, sym_r, "R2", x=10.0, y=0.0, value="4.7k")

    # Switch back to page1 -> R1 is still present
    api.bind_schematic(page1.uuid)
    p1_comps = api.sch_Document.list_primitives("component")
    assert len(p1_comps) == 1
    assert p1_comps[0].designator == "R1"

    # Bind board1 (configure 4 layers + outline), switch to board2, then switch back
    api.bind_board(brd1.uuid)
    assert api.pcb_Layer is api.pcb_Document.layer_stack
    api.pcb_Layer.set_copper_layers(4)
    api.pcb_Document.set_board_outline([(0, 0), (30, 0), (30, 20), (0, 20)], auto_close=True)

    api.bind_board(brd2.uuid)
    assert api.pcb_Layer is api.pcb_Document.layer_stack
    assert api.pcb_Document.copper_layers == 2
    assert api.pcb_Document.get_board_outline() == []

    api.bind_board(brd1.uuid)
    assert api.pcb_Layer is api.pcb_Document.layer_stack
    assert api.pcb_Document.copper_layers == 4
    assert len(api.pcb_Document.get_board_outline()) == 5

    # Register custom device, sync active to project, save .epro, and load into fresh EdaAPI
    custom_sym = LIB_Symbol(
        uuid="cust-sym-1",
        name="CUST_SYM",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(
                pin_number="1",
                pin_name="IN",
                electrical_type=PinElectricalType.PASSIVE,
                x=0.0,
                y=0.0,
            )
        ],
    )
    custom_fp = LIB_Footprint(
        uuid="cust-fp-1",
        name="CUST_FP",
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=0.0,
                y=0.0,
                width=1.0,
                height=1.0,
                layer=1,
            )
        ],
    )
    custom_dev = LIB_Device(
        uuid="cust-dev-1",
        name="CUST_DEV",
        classification=LIB_Classification.IC,
        symbol_uuid=custom_sym.uuid,
        footprint_uuid=custom_fp.uuid,
        pin_map={"1": "1"},
    )
    api.lib_LibrariesList.register_symbol(custom_sym)
    api.lib_LibrariesList.register_footprint(custom_fp)
    api.lib_LibrariesList.register_device(custom_dev)

    api.sync_active_to_project()
    epro_path = api.dmt_Project.save_project("roundtrip.epro")

    api2 = EdaAPI(workspace_root=tmp_path)
    loaded = api2.load_project(epro_path)
    assert loaded.name == "FacadeProj"
    assert api2.lib_LibrariesList.get_device("CUST_DEV").uuid == "cust-dev-1"
    assert api2.sch_Document.doc_uuid == page1.uuid
    assert len(api2.sch_Document.list_primitives("component")) == 1
    assert api2.pcb_Document.doc_uuid == brd1.uuid
    assert api2.pcb_Document.copper_layers == 4
    assert api2.pcb_Layer is api2.pcb_Document.layer_stack


def test_sync_schematic_to_pcb_and_bridge_rpcs(tmp_path: Path) -> None:
    api = EdaAPI(workspace_root=tmp_path)
    dev_r = api.lib_LibrariesList.get_device("R_0603")
    sym_r = api.lib_LibrariesList.get_symbol(dev_r.symbol_uuid)
    r1 = api.sch_Document.place_device(dev_r, sym_r, "R1", x=0.0, y=0.0, value="1k")
    r2 = api.sch_Document.place_device(dev_r, sym_r, "R2", x=20.0, y=0.0, value="2k")
    api.sch_Document.create_wire([r1.world_pin_position("2"), r2.world_pin_position("1")], net_name="SIG")
    api.sch_Document.create_net_flag("VCC", *r1.world_pin_position("1").to_tuple(), flag_type="POWER")
    api.sch_Document.create_net_flag("GND", *r2.world_pin_position("2").to_tuple(), flag_type="GND")

    # Standalone sync without DMT project open
    eco = api.sync_schematic_to_pcb(auto_place_missing=True)
    assert set(eco["added"]) == {"R1", "R2"}
    assert eco["nets"] == 3
    assert len(api.pcb_Document.list_primitives("component")) == 2

    # Default SYS_Bridge RPC methods
    methods = api.sys_Bridge.list_methods()
    assert "sys.get_version" in methods
    assert "eda.catalog" in methods
    assert "sch.erc" in methods
    assert "pcb.drc" in methods

    resp = json.loads(
        api.sys_Bridge.dispatch_json(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "lib.search", "params": {"query": "R_0603"}})
        )
    )
    assert resp["id"] == 1
    assert any(item["name"] == "R_0603" for item in resp["result"])

    erc_resp = api.sys_Bridge.dispatch({"jsonrpc": "2.0", "id": 2, "method": "sch.erc"})
    assert erc_resp is not None
    assert erc_resp["result"]["passed"] is True


def test_facade_error_boundaries(tmp_path: Path) -> None:
    api = EdaAPI(workspace_root=tmp_path)
    with pytest.raises(StateError):
        api.bind_schematic("some-uuid")
    with pytest.raises(StateError):
        api.bind_board("some-uuid")
    with pytest.raises(StateError):
        api.sync_active_to_project()

    api.dmt_Project.create_project("ErrProj")
    with pytest.raises(NotFoundError):
        api.bind_schematic("non-existent-page")
    with pytest.raises(NotFoundError):
        api.bind_board("non-existent-board")
    with pytest.raises(ValidationError):
        api.bind_schematic("   ")
