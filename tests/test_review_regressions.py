"""Regression tests for findings identified during independent Gate 2 review."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from jlceda.catalog import _scan_ast_stubs
from jlceda.core.errors import NotFoundError, ValidationError
from jlceda.eda import EdaAPI
from jlceda.lib.models import LIB_Device
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.drc import PCB_DRC
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.pcb.primitives import distance_between_shapes
from jlceda.sch.controls import SCH_SelectControl
from jlceda.sch.document import SCH_Document
from jlceda.sch.netlist import SCH_Netlist
from jlceda.sys.bridge import SYS_Bridge
from jlceda.pcb.controls import PCB_SelectControl


def test_register_device_overwrite_failure_preserves_existing_device() -> None:
    lib = LIB_LibrariesList(include_standard_parts=True)
    original = lib.get_device("R_0603")
    bad_replacement = LIB_Device(
        uuid="new-bad-device-uuid",
        name="R_0603",
        symbol_uuid="nonexistent-symbol-uuid",
        footprint_uuid=original.footprint_uuid,
        pin_map={"1": "1", "2": "2"},
    )
    with pytest.raises(NotFoundError):
        lib.register_device(bad_replacement, overwrite=True)

    still_there = lib.get_device("R_0603")
    assert still_there.uuid == original.uuid


def test_sch_netlist_does_not_swallow_unexpected_registry_errors() -> None:
    class BrokenRegistry(LIB_LibrariesList):
        def get_device(self, uuid_or_name: str) -> LIB_Device:
            raise RuntimeError("boom-from-registry")

    lib = LIB_LibrariesList(include_standard_parts=True)
    doc = SCH_Document(name="Sheet1")
    dev = lib.get_device("R_0603")
    sym = lib.get_symbol(dev.symbol_uuid)
    doc.place_device(dev, sym, "R1", 10.0, 10.0)

    with pytest.raises(RuntimeError, match="boom-from-registry"):
        SCH_Netlist().extract(doc, lib_registry=BrokenRegistry(include_standard_parts=False))


def test_select_controls_only_ignore_not_found_errors() -> None:
    class BrokenSchDoc(SCH_Document):
        def get_primitive(self, primitive_uuid: str):
            raise RuntimeError("sch-boom")

    class BrokenPcbDoc(PCB_Document):
        def get_primitive(self, primitive_uuid: str):
            raise RuntimeError("pcb-boom")

    sch_sel = SCH_SelectControl()
    sch_doc = BrokenSchDoc()
    sch_sel.bind_document(sch_doc)
    sch_sel._dmt_select.select(sch_doc.doc_uuid, ["uid-1"])
    with pytest.raises(RuntimeError, match="sch-boom"):
        sch_sel.get_selected_primitives()

    pcb_sel = PCB_SelectControl()
    pcb_doc = BrokenPcbDoc()
    pcb_sel.bind_document(pcb_doc)
    pcb_sel._dmt_select.select(pcb_doc.doc_uuid, ["uid-2"])
    with pytest.raises(RuntimeError, match="pcb-boom"):
        pcb_sel.get_selected_primitives()


def test_eda_load_project_failure_preserves_bound_uuids(tmp_path: Path) -> None:
    api = EdaAPI(workspace_root=tmp_path, storage_path=tmp_path / "storage.json")
    api.dmt_Project.create_project("KeepMe")
    sch = api.dmt_Project.create_schematic("Main")
    board = api.dmt_Project.create_board("Board1", schematic_uuid=sch.uuid)
    page_uuid = sch.pages[0].uuid

    api.bind_schematic(page_uuid)
    api.bind_board(board.uuid)

    with pytest.raises(NotFoundError):
        api.load_project(tmp_path / "does_not_exist.epro")

    assert api._bound_schematic_page_uuid == page_uuid
    assert api._bound_board_uuid == board.uuid


def test_pcb_drc006_catches_pour_intersecting_keepout() -> None:
    board = PCB_Document(name="KeepoutPourBoard")
    board.set_board_outline([(0, 0), (40, 0), (40, 40), (0, 40)], auto_close=True)
    board.create_region([(10, 10), (20, 10), (20, 20), (10, 20)], region_type="KEEPOUT", layer=PCB_LayerId.KEEPOUT)
    board.create_pour([(5, 5), (30, 5), (30, 30), (5, 30)], net_name="GND", layer=PCB_LayerId.TOP_LAYER)

    report = PCB_DRC().check(board)
    assert any(v.rule_id == "DRC006" for v in report.violations)


def test_sys_bridge_rejects_nan_and_infinity_as_parse_error() -> None:
    bridge = SYS_Bridge()
    bridge.register_method("echo", lambda x: x)

    for token in ("NaN", "Infinity", "-Infinity"):
        raw = f'{{"jsonrpc":"2.0","method":"echo","params":{{"x":{token}}},"id":1}}'
        resp = json.loads(bridge.dispatch_json(raw))
        assert resp["error"]["code"] == -32700


def test_gerber_sanitizes_asterisks_in_g04_comments() -> None:
    board = PCB_Document(name="Board*Test")
    board.set_board_outline([(0, 0), (20, 0), (20, 20), (0, 20)], auto_close=True)
    board.create_text("A*B", 5.0, 5.0, layer=PCB_LayerId.TOP_SILK)

    gerber = PCB_ManufactureData().export_gerber_layer(board, PCB_LayerId.TOP_SILK)
    g04_lines = [line for line in gerber.splitlines() if line.startswith("G04 ")]
    assert g04_lines
    for line in g04_lines:
        assert line.endswith("*")
        assert "*" not in line[:-1]


def test_distance_between_shapes_rejects_unsupported_kinds() -> None:
    with pytest.raises(ValidationError, match="Unsupported shape kinds"):
        distance_between_shapes(("unknown_a",), ("unknown_b",))


def test_ast_stub_scanner_catches_multi_statement_not_implemented(tmp_path: Path) -> None:
    pkg = tmp_path / "fakepkg"
    pkg.mkdir()
    (pkg / "mod.py").write_text(
        textwrap.dedent(
            """
            def sneaky_not_impl():
                x = 1
                raise NotImplementedError("later")

            def real_fn(x: int) -> int:
                return x + 1
            """
        ),
        encoding="utf-8",
    )
    stubs = _scan_ast_stubs(pkg)
    assert [s["function"] for s in stubs] == ["sneaky_not_impl"]
