"""Acceptance tests for LiveEdaClient, LiveProjectSync, and `jlceda live` CLI."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jlceda import EdaAPI, LiveEdaClient
from jlceda.cli import app
from jlceda.core.errors import BridgeError, StateError, ValidationError
from jlceda.core.geometry import Point2D
from jlceda.lib.models import (
    LIB_Device,
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_Symbol,
    LIB_SymbolPin,
    PadShape,
    PadType,
    PinElectricalType,
)
from jlceda.live.transport import HttpCanvasTransport, RpcServerCanvasTransport
from jlceda.pcb.layers import PCB_LayerId
from tests.live_stub import LiveDesktopStub


def _build_sample_project(tmp_path: Path) -> tuple[EdaAPI, Path]:
    api = EdaAPI(workspace_root=tmp_path / "ws")
    api.dmt_Project.create_project("SyncDemo")
    sch = api.dmt_Project.create_schematic("Main")
    brd = api.dmt_Project.create_board("MainPCB", schematic_uuid=sch.uuid)

    # Register a custom unresolvable part (has both SMD and THT pads to exercise fallback + world_pad_position)
    custom_sym = LIB_Symbol(
        uuid="sym-custom-u9",
        name="CUSTOM_U9",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="IN", electrical_type=PinElectricalType.INPUT, x=-5.08, y=0.0),
            LIB_SymbolPin(pin_number="2", pin_name="GND", electrical_type=PinElectricalType.POWER_IN, x=5.08, y=0.0),
        ],
    )
    custom_fp = LIB_Footprint(
        uuid="fp-custom-u9",
        name="FP_CUSTOM_U9",
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=-2.54,
                y=0.0,
                width=1.27,
                height=0.635,
                layer=1,
            ),
            LIB_FootprintPad(
                pad_number="2",
                shape=PadShape.ROUND,
                pad_type=PadType.THT,
                x=2.54,
                y=0.0,
                width=1.6,
                height=1.6,
                drill_diameter=0.8,
                layer=12,
            ),
        ],
    )
    custom_dev = LIB_Device(
        uuid="dev-custom-u9",
        name="CUSTOM_UNRESOLVED_IC",
        symbol_uuid=custom_sym.uuid,
        footprint_uuid=custom_fp.uuid,
        pin_map={"1": "1", "2": "2"},
    )
    api.lib_LibrariesList.register_symbol(custom_sym)
    api.lib_LibrariesList.register_footprint(custom_fp)
    api.lib_LibrariesList.register_device(custom_dev)

    # Populate schematic
    api.bind_schematic(sch.pages[0].uuid)
    dev_r = api.lib_LibrariesList.get_device("R_0603")
    sym_r = api.lib_LibrariesList.get_symbol(dev_r.symbol_uuid)
    dev_vcc = api.lib_LibrariesList.get_device("PWR_VCC_3V3")
    sym_vcc = api.lib_LibrariesList.get_symbol(dev_vcc.symbol_uuid)
    dev_gnd = api.lib_LibrariesList.get_device("PWR_GND")
    sym_gnd = api.lib_LibrariesList.get_symbol(dev_gnd.symbol_uuid)

    r1 = api.sch_Document.place_device(dev_r, sym_r, "R1", x=25.4, y=12.7, value="1k")
    u9 = api.sch_Document.place_device(custom_dev, custom_sym, "U9", x=50.8, y=12.7, value="CUSTOM")
    api.sch_Document.place_device(dev_vcc, sym_vcc, "PWR1", x=25.4, y=25.4)
    api.sch_Document.place_device(dev_gnd, sym_gnd, "GND1", x=50.8, y=0.0)

    # Diagonal wire (auto-orthogonalized during sync), net label, net port, shapes
    p_r2 = r1.world_pin_position("2")
    p_u1 = u9.world_pin_position("1")
    api.sch_Document.create_wire([p_r2, (p_u1.x, p_u1.y + 2.54)], net_name="SIG_A")
    api.sch_Document.create_net_flag("SIG_A", p_r2.x, p_r2.y, flag_type="NET_LABEL")
    api.sch_Document.create_net_port("OUT_SIG", 76.2, 12.7, direction="OUTPUT")
    api.sch_Document.create_bus([(0.0, 0.0), (5.08, 5.08)], "BUS0", members=["BUS0_0"])
    api.sch_Document.create_text("Title", 10.16, 30.48, font_size=2.54)
    api.sch_Document.create_rectangle(0.0, 0.0, 10.16, 5.08)
    api.sch_Document.create_circle((2.54, 2.54), 1.27)
    api.sch_Document.create_arc((5.08, 5.08), 2.54, 0.0, 90.0)
    api.sch_Document.create_arc((12.7, 5.08), 1.27, 0.0, 360.0)  # full circle arc
    api.sch_Document.create_polygon([(0.0, 10.16), (2.54, 10.16), (2.54, 12.7)])
    api.sch_Document.create_line((0.0, 15.24), (5.08, 15.24))

    # Populate PCB (4-layer)
    api.bind_board(brd.uuid)
    api.pcb_Document.layer_stack.set_copper_layers(4)
    api.pcb_Document.set_board_outline([(0, 0), (50, 0), (50, 30), (0, 30)], auto_close=True)

    r1_pcb = api.pcb_Document.place_component(
        "R1",
        api.lib_LibrariesList.get_footprint(dev_r.footprint_uuid or ""),
        25.4,
        12.7,
        value="1k",
        lcsc_part=dev_r.lcsc_part,
    )
    r1_pcb.name = dev_r.name
    u9_pcb = api.pcb_Document.place_component(
        "U9",
        custom_fp,
        38.1,
        15.24,
        rotation=90.0,
        layer=PCB_LayerId.BOTTOM_LAYER,
        value="CUSTOM",
    )
    u9_pcb.name = custom_dev.name

    api.pcb_Document.create_track((10.0, 10.0), (20.0, 10.0), width=0.254, layer=1, net_name="SIG_A")
    api.pcb_Document.create_arc((15.0, 15.0), 2.54, 0.0, 90.0, width=0.254, layer=1, net_name="SIG_A")
    api.pcb_Document.create_arc((20.0, 20.0), 2.54, 0.0, 360.0, width=0.254, layer=1, net_name="GND")
    api.pcb_Document.create_via(12.7, 12.7, diameter=0.6, drill_diameter=0.3, net_name="GND")
    api.pcb_Document.create_pour([(1, 1), (49, 1), (49, 29), (1, 29)], "GND", layer=PCB_LayerId.BOTTOM_LAYER)
    api.pcb_Document.create_region([(5, 5), (9, 5), (9, 9), (5, 9)], region_type="KEEPOUT", layer=PCB_LayerId.KEEPOUT)
    api.pcb_Document.create_text("REV_A", 5.0, 25.0, layer=PCB_LayerId.TOP_SILK, height=1.27)
    api.pcb_Document.create_hole(3.0, 3.0, diameter=3.2, plated=False)

    api.sync_active_to_project()
    epro_path = api.dmt_Project.save_project("sync_demo.epro")
    return api, epro_path


def test_live_eda_client_lifecycle_precedence_and_library_search() -> None:
    with LiveDesktopStub() as stub:
        stub.omit_library_uuid_in_search = True

        # Transport precedence: transport > server > base_url
        custom_tr = RpcServerCanvasTransport(stub.server)
        c1 = LiveEdaClient(transport=custom_tr, server=stub.server, base_url="http://127.0.0.1:1")
        assert c1.transport is custom_tr

        c2 = LiveEdaClient(server=stub.server, base_url="http://127.0.0.1:1")
        assert isinstance(c2.transport, RpcServerCanvasTransport)

        with LiveEdaClient(base_url=stub.url, timeout=5.0) as client:
            assert isinstance(client.transport, HttpCanvasTransport)
            assert client.coord_unit == "mm"
            health = client.wait_for_connected(timeout=2.0, poll_interval=0.05)
            assert health.ok is True and health.canvas_connected is True

            ping = client.ping()
            assert ping.ok is True and ping.has_eda is True

            toast_res = client.toast("Hello bridge")
            assert toast_res["ok"] is True
            assert "Hello bridge" in stub.toasts

            proj = client.get_project_info()
            assert proj is not None and proj.name == "DemoProject"

            doc = client.get_current_document()
            assert doc is not None and doc.document_type == 3

            sch_page_uuid = stub.active_sch_page.uuid
            tab_id = client.open_document(sch_page_uuid, wait_ready=True)
            assert client.get_current_document() is not None
            assert client.get_current_document().uuid == sch_page_uuid
            assert client.activate_document(stub.active_pcb_doc.tab_id) is True
            assert client.get_current_document().tab_id == stub.active_pcb_doc.tab_id
            assert tab_id == stub.active_sch_page.tab_id

            # Batch execution & nested batch rejection
            bat = client.batch(
                [
                    {"action": "ping"},
                    {"action": "invoke_api", "params": {"api_path": "pcb_Layer.selectLayer", "args": [2]}},
                ]
            )
            assert len(bat) == 2 and all(item["ok"] for item in bat)
            with pytest.raises(ValidationError):
                client.batch([{"action": "batch", "params": {}}])

            # Library lookup injects system libraryUuid when omitted
            by_lcsc = client.search_device_by_lcsc("C25804")
            assert by_lcsc is not None
            assert by_lcsc["libraryUuid"] == stub.system_library_uuid

            found = client.search_devices("0603", limit=5)
            assert len(found) >= 2
            assert all(item["libraryUuid"] == stub.system_library_uuid for item in found)


def test_live_project_sync_replace_upsert_fallback_and_sources(tmp_path: Path) -> None:
    api, epro_path = _build_sample_project(tmp_path)

    with LiveDesktopStub() as stub:
        with LiveEdaClient(server=stub.server) as client:
            # No live project open -> StateError
            stub.set_project_open(False)
            with pytest.raises(StateError):
                client.sync_project(api)
            stub.set_project_open(True)

            # Seed pre-existing PCB component + pad to verify strict delete order in replace mode
            stub.execute_canvas_command(
                "invoke_api",
                {
                    "api_path": "pcb_PrimitiveComponent.create",
                    "args": [{"uuid": "dev-r-0603", "libraryUuid": stub.system_library_uuid}, 1, 0, 0],
                },
            )
            stub.execute_canvas_command(
                "invoke_api",
                {
                    "api_path": "pcb_PrimitivePad.create",
                    "args": [1, "1", 0, 0, 0, ["RECT", 40, 40, 0]],
                },
            )
            stub.executed_actions.clear()

            # 1) Sync from EdaAPI with mode="replace", save_after_sync=True
            res1 = client.sync_project(api, mode="replace", save_after_sync=True)
            assert res1.project_name == "SyncDemo"
            assert res1.mode == "replace"
            assert res1.schematic_pages_synced == 1
            assert res1.boards_synced == 1
            assert "U9" in res1.fallback_components
            assert any("layer 47" in w for w in res1.warnings)
            assert stub.active_sch_page.save_count >= 1
            assert stub.active_pcb_doc.save_count >= 1

            # Verify strict PCB replace delete order: component.delete before pad.delete
            delete_apis = [
                params.get("api_path")
                for action, params in stub.executed_actions
                if action == "invoke_api" and str(params.get("api_path", "")).endswith(".delete")
            ]
            assert "pcb_PrimitiveComponent.delete" in delete_apis
            assert "pcb_PrimitivePad.delete" in delete_apis
            assert delete_apis.index("pcb_PrimitiveComponent.delete") < delete_apis.index(
                "pcb_PrimitivePad.delete"
            )

            # Verify SCH units (mm -> 0.01 inch / 10 mil): R1 at (25.4mm, 12.7mm) => (100, 50)
            sch_parts = client.sch.get_components("part")
            assert [p.designator for p in sch_parts] == ["R1"]
            assert sch_parts[0].x == pytest.approx(25.4, abs=1e-4)
            raw_sch_r1 = next(
                c for c in stub.active_sch_page.components.values() if c.get("designator") == "R1"
            )
            assert raw_sch_r1["x"] == pytest.approx(100.0, abs=1e-3)
            assert raw_sch_r1["y"] == pytest.approx(50.0, abs=1e-3)

            # Verify PCB units (mm -> mil): R1 at (25.4mm, 12.7mm) => (1000, 500)
            raw_pcb_r1 = next(
                c for c in stub.active_pcb_doc.components.values() if c.get("designator") == "R1"
            )
            assert raw_pcb_r1["x"] == pytest.approx(1000.0, abs=1e-3)
            assert raw_pcb_r1["y"] == pytest.approx(500.0, abs=1e-3)

            # Full-360° PCB arc split into >= 2 valid arcs, KEEPOUT(47) remapped to layer 12,
            # copper layers set to 4, fallback U9 created THT pad on layer 12 + silk text on bottom
            assert len(stub.active_pcb_doc.arcs) == 3  # 1 partial + 2 halves of 360°
            assert all(r["layer"] == 12 for r in stub.active_pcb_doc.regions.values())
            assert stub.active_pcb_doc.copper_layers == 4
            assert any(p["layer"] == 12 and p["padNumber"] == "2" for p in stub.active_pcb_doc.pads.values())
            assert any(p["padNumber"] == "MH" and p["layer"] == 12 for p in stub.active_pcb_doc.pads.values())

            counts_after_first_replace = (
                len(stub.active_sch_page.components),
                len(stub.active_sch_page.wires),
                len(stub.active_sch_page.texts),
                len(stub.active_pcb_doc.components),
                len(stub.active_pcb_doc.lines),
                len(stub.active_pcb_doc.arcs),
                len(stub.active_pcb_doc.pads),
                len(stub.active_pcb_doc.vias),
                len(stub.active_pcb_doc.regions),
            )

            # 2) Repeat mode="replace" from .epro Path -> idempotent counts
            res2 = client.sync_project(epro_path, mode="replace")
            assert res2.schematic_pages_synced == 1 and res2.boards_synced == 1
            counts_after_second_replace = (
                len(stub.active_sch_page.components),
                len(stub.active_sch_page.wires),
                len(stub.active_sch_page.texts),
                len(stub.active_pcb_doc.components),
                len(stub.active_pcb_doc.lines),
                len(stub.active_pcb_doc.arcs),
                len(stub.active_pcb_doc.pads),
                len(stub.active_pcb_doc.vias),
                len(stub.active_pcb_doc.regions),
            )
            assert counts_after_second_replace == counts_after_first_replace

            # 3) mode="upsert" updates existing component in-place without duplicating
            proj_info = api.dmt_Project.get_project_info()
            r1_sch = next(
                p for p in api.sch_Document.list_primitives("component") if p.designator == "R1"
            )
            r1_sch.x = 30.48
            r1_pcb = next(
                p for p in api.pcb_Document.list_primitives("component") if p.designator == "R1"
            )
            r1_pcb.x = 30.48
            api.sync_active_to_project()

            res_upsert1 = client.sync_project(api, mode="upsert")
            assert res_upsert1.updated_counts.get("sch_components") == 1
            assert res_upsert1.updated_counts.get("pcb_components") == 1
            assert client.sch.get_components("part")[0].x == pytest.approx(30.48, abs=1e-4)

            res_upsert2 = client.sync_project(api, mode="upsert")
            assert res_upsert2.updated_counts.get("sch_components") == 1
            assert len(client.sch.get_components("part")) == 1
            assert len(client.pcb.get_components()) == 1
            assert client.sch.get_components("part")[0].x == pytest.approx(30.48, abs=1e-4)

            res_upsert_epro = client.sync_project(str(epro_path), mode="upsert")
            assert res_upsert_epro.updated_counts.get("sch_components") == 1
            assert client.sch.get_components("part")[0].x == pytest.approx(25.4, abs=1e-4)

            # 4) Sync from DMT_ProjectInfo under offline library mode -> graceful fallback
            stub.set_offline_library(True, raises=True)
            res_offline = client.sync_project(proj_info, mode="replace")
            assert set(res_offline.fallback_components) >= {"R1", "U9"}
            assert len(client.pcb.get_components()) == 0
            assert len(stub.active_pcb_doc.pads) >= 4  # R1 (2) + U9 (2) + MH (1)


def test_live_project_sync_create_missing_documents(tmp_path: Path) -> None:
    api, _ = _build_sample_project(tmp_path)

    with LiveDesktopStub() as stub:
        # Clear all schematics, pages, boards, and PCBs on stub
        stub.schematics.clear()
        stub.sch_pages.clear()
        stub.boards.clear()
        stub.pcbs.clear()
        stub.tabs.clear()
        stub.active_tab_id = None

        with LiveEdaClient(server=stub.server) as client:
            with pytest.raises(StateError):
                client.sync_project(api, create_missing_documents=False)

            res = client.sync_project(api, create_missing_documents=True)
            assert res.schematic_pages_synced == 1
            assert res.boards_synced == 1
            assert len(stub.schematics) == 1
            assert len(stub.pcbs) == 1
            assert len(stub.boards) == 1


def test_cli_live_subcommands_against_stub(tmp_path: Path) -> None:
    _, epro_path = _build_sample_project(tmp_path)
    runner = CliRunner()

    with LiveDesktopStub() as stub:
        r_ping = runner.invoke(app, ["live", "ping", "--url", stub.url, "--json"])
        assert r_ping.exit_code == 0, r_ping.output
        ping_data = json.loads(r_ping.stdout)
        assert ping_data["ping"]["ok"] is True
        assert ping_data["health"]["canvas_connected"] is True

        r_sync = runner.invoke(
            app,
            ["live", "sync", str(epro_path), "--url", stub.url, "--mode", "replace", "--save", "--json"],
        )
        assert r_sync.exit_code == 0, r_sync.output
        sync_data = json.loads(r_sync.stdout)
        assert sync_data["project_name"] == "SyncDemo"
        assert sync_data["schematic_pages_synced"] == 1
        assert sync_data["boards_synced"] == 1

        stub.set_sch_drc_mode("pass")
        stub.set_pcb_drc_mode("pass")
        r_drc_pass = runner.invoke(
            app, ["live", "drc", "--domain", "all", "--url", stub.url, "--json"]
        )
        assert r_drc_pass.exit_code == 0, r_drc_pass.output
        assert json.loads(r_drc_pass.stdout)["passed"] is True

        stub.set_pcb_drc_mode("warn")
        r_drc_warn = runner.invoke(
            app, ["live", "drc", "--domain", "pcb", "--url", stub.url, "--strict", "--json"]
        )
        assert r_drc_warn.exit_code == 1

        stub.set_pcb_drc_mode("error")
        r_drc_err = runner.invoke(
            app, ["live", "drc", "--domain", "pcb", "--url", stub.url, "--json"]
        )
        assert r_drc_err.exit_code == 1

        gerber_out = tmp_path / "cli_gerber.zip"
        r_exp = runner.invoke(
            app, ["live", "export", "gerber", "--url", stub.url, "--out", str(gerber_out), "--json"]
        )
        assert r_exp.exit_code == 0, r_exp.output
        exp_meta = json.loads(r_exp.stdout)
        assert exp_meta["size"] > 0 and gerber_out.exists()
        with zipfile.ZipFile(gerber_out) as zf:
            assert "Gerber_TopLayer.GTL" in zf.namelist()

        r_bad_exp = runner.invoke(
            app, ["live", "export", "bogus", "--url", stub.url, "--out", str(tmp_path / "bad.bin")]
        )
        assert r_bad_exp.exit_code == 1


def test_live_sync_sch_primitive_attributes_upsert_and_replace(tmp_path: Path) -> None:
    api = EdaAPI(workspace_root=tmp_path / "ws_attr")
    api.dmt_Project.create_project("AttrSync")
    sch = api.dmt_Project.create_schematic("Main")
    api.bind_schematic(sch.pages[0].uuid)
    api.sch_Document.create_net_flag("VCC", 2.54, 5.08, flag_type="NET_LABEL")

    with LiveDesktopStub() as stub:
        comp_attr = stub.seed_sch_attribute(
            key="Designator",
            value="R1",
            x=10.0,
            y=20.0,
            parent_primitive_id="comp_1",
        )
        lbl_attr = stub.seed_sch_attribute(
            key="NAME",
            value="VCC",
            x=10.0,
            y=20.0,
            parent_primitive_id="",
        )
        # Also test a standalone net label matching (2.54mm, 5.08mm) => (10, 20) in 0.01 inch:
        assert lbl_attr["value"] == "VCC"

        with LiveEdaClient(server=stub.server) as client:
            # 1) mode="upsert": deduplicates standalone "VCC" net label and ignores component attr "R1"
            res_upsert = client.sync_project(api, mode="upsert", sync_pcb=False)
            assert res_upsert.created_counts.get("sch_net_labels", 0) == 0
            assert len(stub.active_sch_page.attributes) == 2

            # 2) mode="replace" with removeNetLabel enabled: deletes ONLY standalone net label, preserves comp_attr
            stub.allow_source_net_label_remove = True
            stub.executed_actions.clear()
            res_replace_ok = client.sync_project(api, mode="replace", sync_pcb=False)
            assert res_replace_ok.deleted_counts.get("sch_net_labels") == 1
            assert res_replace_ok.created_counts.get("sch_net_labels") == 1
            assert comp_attr["primitiveId"] in stub.active_sch_page.attributes
            assert lbl_attr["primitiveId"] not in stub.active_sch_page.attributes
            assert any(
                action == "invoke_api"
                and params.get("api_path") == "sch_Document.waitForAllDocsConsistent"
                for action, params in stub.executed_actions
            )

            # 3) mode="replace" with removeNetLabel unavailable: sch_PrimitiveAttribute.delete returns False -> warning & 0 deleted
            stub.allow_source_net_label_remove = False
            res_replace_fallback = client.sync_project(api, mode="replace", sync_pcb=False)
            assert res_replace_fallback.deleted_counts.get("sch_net_labels", 0) == 0
            assert comp_attr["primitiveId"] in stub.active_sch_page.attributes
            assert any(
                "sch_PrimitiveAttribute.delete()" in w and "removeNetLabel()" in w
                for w in res_replace_fallback.warnings
            )
