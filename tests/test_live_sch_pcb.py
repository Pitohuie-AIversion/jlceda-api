"""End-to-end tests for LiveSchClient and LivePcbClient against LiveDesktopStub."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from jlceda.core.errors import BridgeError, NotFoundError, RuleCheckError, ValidationError
from jlceda.live.pcb import LivePcbClient
from jlceda.live.sch import LiveSchClient
from jlceda.live.transport import HttpCanvasTransport, RpcServerCanvasTransport
from jlceda.pcb.layers import PCB_LayerId
from tests.live_stub import LiveDesktopStub


def test_live_sch_crud_units_wiring_and_moves(tmp_path: Path) -> None:
    with LiveDesktopStub() as stub:
        stub.stale_modify_returns = True
        tr = RpcServerCanvasTransport(stub.server)
        sch = LiveSchClient(tr, coord_unit="mm")

        # place_component injects missing libraryUuid and converts mm <-> 0.01 inch (0.254 mm)
        comp = sch.place_component(
            {"uuid": "dev-r-0603", "name": "R_0603"},
            25.4,
            12.7,
            designator="R1",
            value="10k",
            rotation=90.0,
        )
        assert comp.designator == "R1"
        assert comp.value == "10k"
        assert comp.x == pytest.approx(25.4, abs=1e-6)
        assert comp.y == pytest.approx(12.7, abs=1e-6)
        raw_comp = stub.active_sch_page.components[comp.primitive_id]
        assert raw_comp["component"]["libraryUuid"] == stub.system_library_uuid
        assert raw_comp["x"] == pytest.approx(100.0, abs=1e-6)
        assert raw_comp["y"] == pytest.approx(50.0, abs=1e-6)

        # Net flags, net label, and net ports
        pwr = sch.create_net_flag("Power", "VCC_3V3", 0.0, 2.54)
        gnd = sch.create_net_flag("Ground", "GND", 0.0, -2.54)
        port = sch.create_net_port("IN", "SIG_IN", -2.54, 0.0)
        lbl = sch.create_net_label("SIG_A", 5.08, 2.54)
        assert pwr.component_type == "netflag"
        assert gnd.net == "GND"
        assert port.component_type == "netport"
        assert lbl["key"] == "NAME"
        assert lbl["value"] == "SIG_A"
        assert "net" not in lbl
        assert lbl["x"] == pytest.approx(5.08, abs=1e-6)

        with pytest.raises(ValidationError):
            sch.create_net_flag("BadFlag", "VCC", 0.0, 0.0)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            sch.create_net_port("BAD", "SIG", 0.0, 0.0)  # type: ignore[arg-type]

        # "Component" maps to "part"
        parts = sch.get_components(component_type="Component")
        assert [p.designator for p in parts] == ["R1"]
        assert len(sch.get_components(component_type="netflag")) == 2
        assert len(sch.get_components(component_type="netport")) == 1
        assert len(sch.get_components(all_pages=True)) == 4

        # Diagonal wire auto-routed to Manhattan L-bend; raw diagonal rejected when orthogonalize=False
        wire = sch.create_wire([(0.0, 0.0), (2.54, 5.08)], net="SIG_A", line_width=2)
        assert len(wire.points) == 3
        assert wire.points[1].x == pytest.approx(2.54, abs=1e-6)
        assert wire.points[1].y == pytest.approx(0.0, abs=1e-6)
        assert wire.line_width == 2  # unscaled stroke index
        assert len(sch.get_wires(net="SIG_A")) == 1

        with pytest.raises(BridgeError, match="WIRE_GEOMETRY_INVALID"):
            sch.create_wire([(0.0, 0.0), (2.54, 2.54)], orthogonalize=False)
        with pytest.raises(ValidationError):
            sch.create_wire([(0.0, 0.0), (2.54, 0.0)], line_width=11)

        # Bus, text (font_size scaled, line_width unscaled), rectangle, circle, arc, polygon
        bus = sch.create_bus("DATA[0..3]", [(0.0, 0.0), (2.54, 2.54)], line_width=3)
        assert bus.kind == "bus"
        txt = sch.create_text("Note", 2.54, 5.08, font_size=2.54)
        assert txt.font_size == pytest.approx(2.54, abs=1e-6)
        assert stub.active_sch_page.texts[txt.primitive_id]["fontSize"] == pytest.approx(10.0, abs=1e-6)

        rect = sch.create_rectangle(0.0, 0.0, 5.08, 2.54, line_width=1)
        circ = sch.create_circle(2.54, 2.54, 1.27, line_width=2)
        arc = sch.create_arc((0.0, 0.0), (1.27, 1.27), (2.54, 0.0), line_width=2)
        poly = sch.create_polygon([(0.0, 0.0), (2.54, 0.0), (2.54, 2.54)], line_width=2)
        assert {s.kind for s in sch.get_shapes()} == {"rectangle", "circle", "arc", "polygon", "bus"}
        assert rect.primitive_id and circ.primitive_id and arc.primitive_id and poly.primitive_id

        grouped = sch.get_primitives()
        assert len(grouped["components"]) == 4
        assert len(grouped["wires"]) == 1
        assert len(grouped["texts"]) == 1
        assert len(grouped["shapes"]) == 5
        assert "R1" in sch.get_netlist()

        # Moves re-read fresh state despite stub.stale_modify_returns=True
        moved_comp = sch.move_component(comp.primitive_id, dx=2.54, dy=-2.54, rotation=180.0)
        assert moved_comp.x == pytest.approx(27.94, abs=1e-6)
        assert moved_comp.y == pytest.approx(10.16, abs=1e-6)
        assert moved_comp.rotation == pytest.approx(180.0, abs=1e-6)

        moved_txt = sch.move_text(txt.primitive_id, x=10.16, y=10.16)
        assert moved_txt.x == pytest.approx(10.16, abs=1e-6)

        moved_wire = sch.move_wire(wire.primitive_id, dx=2.54, dy=0.0)
        assert moved_wire.points[0].x == pytest.approx(2.54, abs=1e-6)

        # Generic move_primitive resolves type automatically via sch_Primitive.getPrimitiveTypeByPrimitiveId
        moved_rect = sch.move_primitive(rect.primitive_id, dx=2.54)
        assert moved_rect["topLeftX"] == pytest.approx(2.54, abs=1e-6)
        with pytest.raises(NotFoundError):
            sch.move_primitive("missing-sch-id", dx=1.0)

        # Native coord_unit passes values through unscaled
        sch_native = LiveSchClient(tr, coord_unit="native")
        txt_native = sch_native.create_text("Raw", 50.0, 60.0, font_size=12.0)
        assert stub.active_sch_page.texts[txt_native.primitive_id]["fontSize"] == pytest.approx(12.0, abs=1e-6)

        # Selection & cross-probe
        assert sch.select([comp.primitive_id, wire.primitive_id]) is True
        assert sch.get_selected_ids() == [comp.primitive_id, wire.primitive_id]
        assert len(sch.get_selected()) == 2
        assert sch.clear_selection() is True
        assert sch.get_selected_ids() == []
        assert sch.cross_probe(components=["R1"], nets=["SIG_A"], highlight=True, select=True) is True
        assert comp.primitive_id in sch.get_selected_ids()

        # Delete
        assert sch.delete_primitives([wire.primitive_id], primitive_type="wire") is True
        assert sch.get_wires() == []

        # DRC pass / warn / error
        stub.set_sch_drc_mode("pass")
        rep_pass = sch.check_drc()
        assert rep_pass.passed is True and rep_pass.strict_passed is True

        stub.set_sch_drc_mode("warn")
        rep_warn = sch.check_drc(raise_on_error=True)
        assert rep_warn.passed is True
        assert rep_warn.strict_passed is False
        assert rep_warn.warning_count == 1

        stub.set_sch_drc_mode("error")
        rep_err = sch.check_drc()
        assert rep_err.passed is False and rep_err.error_count == 1
        with pytest.raises(RuleCheckError):
            sch.check_drc(raise_on_error=True)

        # Exports (real files on disk) & unsupported PDF graceful error
        bom = sch.export_bom(tmp_path / "sch_bom.csv", file_type="csv")
        net = sch.export_netlist(tmp_path / "sch.net")
        png = sch.export_png(tmp_path / "sch.png", width=800, height=600)
        svg = sch.export_svg(tmp_path / "sch.svg")
        pdf = sch.export_pdf(tmp_path / "sch.pdf")
        for exp in (bom, net, png, svg, pdf):
            assert exp.size > 0 and exp.saved_path is not None
            assert Path(exp.saved_path).read_bytes() == exp.data
        assert png.data.startswith(b"\x89PNG")
        assert pdf.data.startswith(b"%PDF-1.4")

        stub.sch_pdf_unsupported = True
        with pytest.raises(BridgeError, match="getExportDocumentFile"):
            sch.export_pdf()

        # Viewport & save
        assert sch.navigate_to(25.4, 12.7) is True
        assert stub.active_sch_page.last_navigation == pytest.approx((100.0, 50.0), abs=1e-6)
        assert sch.save() is True
        assert stub.active_sch_page.save_count == 1


def test_live_pcb_crud_layers_selection_drc_and_exports(tmp_path: Path) -> None:
    with LiveDesktopStub(copper_layers=2) as stub:
        stub.stale_modify_returns = True
        tr = HttpCanvasTransport(stub.url)
        pcb = LivePcbClient(tr, coord_unit="mm")

        # place_component injects libraryUuid and converts mm <-> mil (0.0254 mm)
        comp = pcb.place_component(
            {"uuid": "dev-ams1117", "name": "AMS1117-3.3", "footprintName": "SOT-223"},
            25.4,
            12.7,
            layer=PCB_LayerId.TOP_LAYER,
            rotation=90.0,
            designator="U1",
            value="3.3V",
        )
        assert comp.designator == "U1"
        assert comp.value == "3.3V"
        assert comp.x == pytest.approx(25.4, abs=1e-6)
        assert comp.y == pytest.approx(12.7, abs=1e-6)
        raw_comp = stub.active_pcb_doc.components[comp.primitive_id]
        assert raw_comp["component"]["libraryUuid"] == stub.system_library_uuid
        assert raw_comp["x"] == pytest.approx(1000.0, abs=1e-6)
        assert raw_comp["y"] == pytest.approx(500.0, abs=1e-6)

        with pytest.raises(ValidationError):
            pcb.place_component({"uuid": "dev-ams1117"}, 0.0, 0.0, layer=PCB_LayerId.TOP_SILK)

        # Tracks & arcs (0 < |arc_angle| < 360)
        trk = pcb.create_track((0.0, 0.0), (2.54, 0.0), width=0.254, layer=PCB_LayerId.TOP_LAYER, net="VCC_3V3")
        assert trk.end.x == pytest.approx(2.54, abs=1e-6)
        assert trk.width == pytest.approx(0.254, abs=1e-6)

        arc = pcb.create_arc((0.0, 0.0), (2.54, 2.54), 90.0, width=0.254, net="VCC_3V3")
        assert arc.arc_angle == pytest.approx(90.0, abs=1e-6)
        for bad_angle in (0.0, 360.0, -360.0, 450.0):
            with pytest.raises(ValidationError):
                pcb.create_arc((0.0, 0.0), (2.54, 0.0), bad_angle)

        # Pads: 4-tuple RECT, 3-tuple ELLIPSE/OVAL, drilled pad coerced to layer 12
        pad_smd = pcb.create_pad(
            "1",
            2.54,
            5.08,
            layer=PCB_LayerId.TOP_LAYER,
            shape="RECT",
            width=1.27,
            height=0.635,
            net="VCC_3V3",
        )
        assert pad_smd.layer == 1
        assert pad_smd.shape[0] == "RECT" and len(pad_smd.shape) == 4
        assert stub.active_pcb_doc.pads[pad_smd.primitive_id]["pad"] == pytest.approx(
            ["RECT", 50.0, 25.0, 0], abs=1e-6
        )

        pad_oval = pcb.create_pad("2", 5.08, 5.08, shape="OVAL", width=1.27, height=0.635, net="GND")
        assert pad_oval.shape[0] == "OVAL" and len(pad_oval.shape) == 3

        pad_tht = pcb.create_pad(
            "3",
            7.62,
            5.08,
            layer=PCB_LayerId.TOP_LAYER,  # coerced to MULTI_LAYER (12) because drill_diameter > 0
            shape="ELLIPSE",
            width=1.524,
            height=1.524,
            drill_diameter=0.762,
            net="GND",
        )
        assert pad_tht.layer == int(PCB_LayerId.MULTI_LAYER)
        assert pad_tht.hole[0] == "ROUND"
        assert pad_tht.hole[1] == pytest.approx(0.762, abs=1e-6)

        # Vias
        via = pcb.create_via(2.54, 2.54, diameter=0.6, hole_diameter=0.3, net="GND")
        assert via.diameter == pytest.approx(0.6, abs=1e-6)
        with pytest.raises(ValidationError):
            pcb.create_via(0.0, 0.0, diameter=0.3, hole_diameter=0.3)

        # Board outline (layer 11), polylines, pours, regions (layer 12 default; rejects 47), texts
        outline = pcb.set_board_outline([(0, 0), (50, 0), (50, 30), (0, 30)])
        assert outline.layer == int(PCB_LayerId.BOARD_OUTLINE)
        assert len(pcb.get_board_outline()) == 1
        outline2 = pcb.set_board_outline([(0, 0), (60, 0), (60, 40), (0, 40)], replace=True)
        assert len(pcb.get_board_outline()) == 1
        assert pcb.get_board_outline()[0].primitive_id == outline2.primitive_id

        pour = pcb.create_pour([(1, 1), (40, 1), (40, 20), (1, 20)], "GND", layer=PCB_LayerId.BOTTOM_LAYER)
        assert pour.net == "GND" and pour.layer == 2

        with pytest.raises(ValidationError, match="47"):
            pcb.create_region([(5, 5), (10, 5), (10, 10), (5, 10)], layer=PCB_LayerId.KEEPOUT)
        region = pcb.create_region([(5, 5), (10, 5), (10, 10), (5, 10)], region_name="KO1")
        assert region.layer == int(PCB_LayerId.MULTI_LAYER)

        text = pcb.create_text("REV1", 5.0, 5.0, layer=PCB_LayerId.TOP_SILK, font_size=1.27)
        assert text.text == "REV1"

        nets = pcb.get_nets()
        assert {n.net for n in nets} >= {"VCC_3V3", "GND"}
        assert len(pcb.get_primitives()["components"]) == 1

        # Moves re-read fresh state with stale_modify_returns=True
        moved_comp = pcb.move_component(comp.primitive_id, dx=2.54, layer=PCB_LayerId.BOTTOM_LAYER)
        assert moved_comp.x == pytest.approx(27.94, abs=1e-6)
        assert moved_comp.layer == int(PCB_LayerId.BOTTOM_LAYER)

        moved_via = pcb.move_via(via.primitive_id, x=5.08, y=5.08)
        assert moved_via.x == pytest.approx(5.08, abs=1e-6)

        moved_pad = pcb.move_pad(pad_smd.primitive_id, dy=2.54)
        assert moved_pad.y == pytest.approx(7.62, abs=1e-6)

        moved_txt = pcb.move_text(text.primitive_id, dx=1.27)
        assert moved_txt.x == pytest.approx(6.27, abs=1e-6)

        moved_trk = pcb.move_track(trk.primitive_id, dx=2.54, dy=2.54)
        assert moved_trk.start.x == pytest.approx(2.54, abs=1e-6)
        assert moved_trk.end.x == pytest.approx(5.08, abs=1e-6)

        moved_reg = pcb.move_primitive(region.primitive_id, dx=2.54)
        assert moved_reg["source"][0] == pytest.approx(7.54, abs=1e-6)

        # Native unit mode
        pcb_native = LivePcbClient(tr, coord_unit="native")
        trk_native = pcb_native.create_track((0.0, 0.0), (100.0, 0.0), width=10.0)
        assert stub.active_pcb_doc.lines[trk_native.primitive_id]["endX"] == pytest.approx(100.0, abs=1e-6)

        # Layer switching & stackup
        copper_2 = pcb.get_layers(copper_only=True, enabled_only=True)
        assert [l.id for l in copper_2] == [1, 2]
        assert pcb.set_copper_layers(4) is True
        copper_4 = pcb.get_layers(copper_only=True, enabled_only=True)
        assert [l.id for l in copper_4] == [1, 2, 15, 16]
        with pytest.raises(ValidationError):
            pcb.set_copper_layers(3)

        assert pcb.select_layer(PCB_LayerId.BOTTOM_LAYER) is True
        cur_layer = pcb.get_current_layer()
        assert cur_layer is not None and cur_layer.id == 2
        assert pcb.set_layer_visible(PCB_LayerId.TOP_LAYER, visible=True, solo=True) is True
        assert stub.active_pcb_doc.layers[2]["layerStatus"] == 2
        enabled_after_solo = pcb.get_layers(enabled_only=True)
        assert any(l.id == 2 and l.layer_status == 2 for l in enabled_after_solo)

        # Selection, net selection, net highlight, cross-probe
        assert pcb.select([comp.primitive_id, trk.primitive_id]) is True
        assert pcb.get_selected_ids() == [comp.primitive_id, trk.primitive_id]
        assert len(pcb.get_selected()) == 2
        assert pcb.clear_selection() is True
        assert pcb.get_selected_ids() == []

        assert pcb.select_net("VCC_3V3") is True
        assert "VCC_3V3" in stub.active_pcb_doc.selected_nets
        assert pcb.unselect_net("VCC_3V3") is True
        assert pcb.select_net("GND") is True
        assert pcb.unselect_all_nets() is True
        assert stub.active_pcb_doc.selected_nets == set()

        assert pcb.highlight_net("VCC_3V3") is True
        assert "VCC_3V3" in stub.active_pcb_doc.highlighted_nets
        assert pcb.unhighlight_net("VCC_3V3") is True
        assert pcb.highlight_net("GND") is True
        assert pcb.unhighlight_all_nets() is True
        assert stub.active_pcb_doc.highlighted_nets == set()

        assert pcb.cross_probe(components=["U1"], nets=["VCC_3V3"], highlight=True, select=True) is True
        assert "VCC_3V3" in stub.active_pcb_doc.highlighted_nets
        assert comp.primitive_id in pcb.get_selected_ids()

        # Delete
        assert pcb.delete_primitives([trk_native.primitive_id], primitive_type="track") is True

        # DRC pass / warn / error
        stub.set_pcb_drc_mode("pass")
        drc_pass = pcb.check_drc()
        assert drc_pass.passed is True and drc_pass.strict_passed is True

        stub.set_pcb_drc_mode("warn")
        drc_warn = pcb.check_drc(raise_on_error=True)
        assert drc_warn.passed is True and drc_warn.strict_passed is False
        assert drc_warn.warning_count == 1
        assert len(drc_warn.raw_groups) == 1

        stub.set_pcb_drc_mode("error")
        drc_err = pcb.check_drc()
        assert drc_err.passed is False and drc_err.error_count == 1 and drc_err.warning_count == 1
        assert len(drc_err.raw_groups) == 2
        with pytest.raises(RuleCheckError):
            pcb.check_drc(raise_on_error=True)

        # All manufacturing exports written to disk
        gerber = pcb.export_gerber(tmp_path / "Gerber.zip")
        with zipfile.ZipFile(io.BytesIO(gerber.data)) as zf:
            assert "Gerber_TopLayer.GTL" in zf.namelist()
        bom = pcb.export_bom(tmp_path / "bom.csv", file_type="csv")
        cpl = pcb.export_pick_and_place(tmp_path / "cpl.csv", file_type="csv", unit="mm")
        pdf_paged = pcb.export_pdf(tmp_path / "board.pdf", output_method="paged")
        pdf_sep = pcb.export_pdf(tmp_path / "board_sep.zip", output_method="separated")
        ipc = pcb.export_ipc_netlist(tmp_path / "net.ipc")
        dxf = pcb.export_dxf(tmp_path / "board.dxf")
        step = pcb.export_step(tmp_path / "board.step")

        for exp in (gerber, bom, cpl, pdf_paged, pdf_sep, ipc, dxf, step):
            assert exp.size > 0 and exp.saved_path is not None
            assert Path(exp.saved_path).read_bytes() == exp.data
        assert pdf_paged.data.startswith(b"%PDF-1.4")
        assert pdf_sep.mime_type == "application/zip"
        assert step.data.startswith(b"ISO-10303-21;")
        assert dxf.data.startswith(b"0\nSECTION")

        # Viewport & save
        assert pcb.navigate_to(25.4, 12.7) is True
        assert stub.active_pcb_doc.last_navigation == pytest.approx((1000.0, 500.0), abs=1e-6)
        assert pcb.save() is True
        assert stub.active_pcb_doc.save_count == 1
        tr.close()


def test_live_gate2_regressions_trailing_filters_complex_poly_v011_and_polygon_pad() -> None:
    with LiveDesktopStub() as stub:
        tr = RpcServerCanvasTransport(stub.server)
        sch = LiveSchClient(tr, coord_unit="mm")
        pcb = LivePcbClient(tr, coord_unit="mm")

        # 1. Trailing-only filters under strict null getAll matching
        sch.place_component({"uuid": "dev-r-0603", "name": "R_0603"}, 2.54, 2.54, designator="R1")
        sch.create_net_flag("Ground", "GND", 0.0, 0.0)
        sch.create_net_port("IN", "SIG", 5.08, 0.0)
        all_sch = sch.get_components(all_pages=True)
        assert {c.component_type for c in all_sch} == {"part", "netflag", "netport"}

        pcb.create_track((0.0, 0.0), (10.0, 0.0), layer=PCB_LayerId.TOP_LAYER, net="VCC")
        pcb.create_track((0.0, 5.0), (10.0, 5.0), layer=PCB_LayerId.BOTTOM_LAYER, net="GND")
        assert len(pcb.get_tracks(layer=PCB_LayerId.TOP_LAYER)) == 1
        assert pcb.get_tracks(layer=PCB_LayerId.TOP_LAYER)[0].net == "VCC"

        pcb.create_arc((0.0, 0.0), (5.0, 5.0), 90.0, layer=PCB_LayerId.TOP_LAYER, net="VCC")
        pcb.create_arc((0.0, 0.0), (5.0, 5.0), -90.0, layer=PCB_LayerId.BOTTOM_LAYER, net="GND")
        assert len(pcb.get_arcs(layer=PCB_LayerId.TOP_LAYER)) == 1

        pcb.create_pad("1", 0.0, 0.0, layer=PCB_LayerId.TOP_LAYER, net="GND")
        pcb.create_pad("2", 2.0, 0.0, layer=PCB_LayerId.TOP_LAYER, net="VCC")
        assert [p.pad_number for p in pcb.get_pads(net="GND")] == ["1"]

        pcb.create_pour([(0, 0), (10, 0), (10, 10), (0, 10)], "GND", layer=PCB_LayerId.TOP_LAYER)
        pcb.create_pour([(0, 0), (10, 0), (10, 10), (0, 10)], "VCC", layer=PCB_LayerId.BOTTOM_LAYER)
        assert len(pcb.get_pours(layer=PCB_LayerId.TOP_LAYER)) == 1

        pcb.set_board_outline([(0, 0), (20, 0), (20, 20), (0, 20)])
        pcb.create_polyline([(1, 1), (5, 1)], layer=PCB_LayerId.TOP_LAYER, net="VCC")
        assert len(pcb.get_polylines(layer=PCB_LayerId.BOARD_OUTLINE)) == 1
        assert len(pcb.get_board_outline()) == 1

        # 2. Moving a 2D complex-polygon pour & region sends complex=True
        pour_2d_id = "pcb-pour-2d"
        stub.active_pcb_doc.pours[pour_2d_id] = {
            "primitiveId": pour_2d_id,
            "primitiveType": "Pour",
            "net": "GND",
            "layer": 1,
            "complexPolygon": {
                "__polygon__": True,
                "source": [[0.0, 0.0, "L", 100.0, 0.0, 100.0, 100.0, 0.0, 100.0, 0.0, 0.0]],
            },
            "source": [[0.0, 0.0, "L", 100.0, 0.0, 100.0, 100.0, 0.0, 100.0, 0.0, 0.0]],
            "lineWidth": 10.0,
        }
        reg_2d_id = "pcb-reg-2d"
        stub.active_pcb_doc.regions[reg_2d_id] = {
            "primitiveId": reg_2d_id,
            "primitiveType": "Region",
            "layer": 12,
            "complexPolygon": {
                "__polygon__": True,
                "source": [[0.0, 0.0, "L", 200.0, 0.0, 200.0, 200.0, 0.0, 200.0, 0.0, 0.0]],
            },
            "source": [[0.0, 0.0, "L", 200.0, 0.0, 200.0, 200.0, 0.0, 200.0, 0.0, 0.0]],
            "ruleType": [2, 5],
            "regionName": "KO2D",
            "lineWidth": 10.0,
        }
        stub.executed_actions.clear()
        moved_pour = pcb.move_primitive(pour_2d_id, dx=2.54, dy=2.54)
        moved_reg = pcb.move_primitive(reg_2d_id, dx=2.54, dy=0.0)
        assert moved_pour["source"][0][0] == pytest.approx(2.54, abs=1e-6)
        assert moved_reg["source"][0][0] == pytest.approx(2.54, abs=1e-6)
        mod_calls = [
            params
            for action, params in stub.executed_actions
            if action == "modify_polygon_primitive"
        ]
        assert len(mod_calls) == 2
        assert all(call.get("complex") is True for call in mod_calls)

        # 3. Reading v0.1.1-style nested {"polygon": {"polygon": [...]}} and {"complexPolygon": {"polygon": [...]}}
        stub.active_pcb_doc.polylines["pcb-v011-poly"] = {
            "primitiveId": "pcb-v011-poly",
            "primitiveType": "Polyline",
            "net": "",
            "layer": 11,
            "polygon": {"polygon": [0.0, 0.0, "L", 1000.0, 0.0, 1000.0, 500.0, 0.0, 500.0, 0.0, 0.0]},
            "lineWidth": 10.0,
        }
        stub.active_pcb_doc.pours["pcb-v011-pour"] = {
            "primitiveId": "pcb-v011-pour",
            "primitiveType": "Pour",
            "net": "GND",
            "layer": 1,
            "complexPolygon": {"polygon": [0.0, 0.0, "L", 400.0, 0.0, 400.0, 400.0, 0.0, 400.0, 0.0, 0.0]},
            "lineWidth": 10.0,
        }
        v011_outline = [pl for pl in pcb.get_board_outline() if pl.primitive_id == "pcb-v011-poly"][0]
        assert v011_outline.source[3] == pytest.approx(25.4, abs=1e-6)
        v011_pour = [p for p in pcb.get_pours(layer=1) if p.primitive_id == "pcb-v011-pour"][0]
        assert v011_pour.source[3] == pytest.approx(10.16, abs=1e-6)

        # 4. POLYGON pad centers "R" at (-cw * 0.5, +ch * 0.5)
        poly_pad = pcb.create_pad("P1", 0.0, 0.0, shape="POLYGON", width=2.54, height=1.27)
        raw_poly_pad = stub.active_pcb_doc.pads[poly_pad.primitive_id]["pad"]
        assert raw_poly_pad == ["POLYGON", [["R", pytest.approx(-50.0), pytest.approx(25.0), pytest.approx(100.0), pytest.approx(50.0), 0, 0]]]
        assert poly_pad.shape[0] == "POLYGON"
        assert poly_pad.shape[1][0][1] == pytest.approx(-1.27, abs=1e-6)
        assert poly_pad.shape[1][0][2] == pytest.approx(0.635, abs=1e-6)
