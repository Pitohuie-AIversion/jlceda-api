"""Unit, roundtrip, and security tests for jlceda.dmt."""

from __future__ import annotations

import json
import stat
import zipfile
from pathlib import Path

import pytest

from jlceda.core import ConflictError, NotFoundError, SecurityError, StateError, Unit, ValidationError
from jlceda.dmt import DMT_EditorControl, DMT_Project, DMT_SelectControl
from jlceda.sys import SYS_Environment, SYS_FileManager, SYS_MessageBus


def test_project_lifecycle_documents_and_epro_roundtrip(tmp_path: Path) -> None:
    bus = SYS_MessageBus()
    env = SYS_Environment(tmp_path)
    fm = SYS_FileManager(env)
    project = DMT_Project(file_manager=fm, bus=bus)

    assert project.is_open() is False
    with pytest.raises(StateError):
        project.get_project_info()

    info = project.create_project("传感器控制板", description="演示工程", unit=Unit.MM)
    assert project.is_open() is True
    assert info.name == "传感器控制板"

    root_folder = project.create_folder("Hardware")
    sub_folder = project.create_folder("Analog", parent_uuid=root_folder.uuid)
    with pytest.raises(ConflictError):
        project.create_folder("Analog", parent_uuid=root_folder.uuid)
    with pytest.raises(NotFoundError):
        project.create_folder("Orphan", parent_uuid="missing-uuid")

    sch = project.create_schematic("MainSch", folder_uuid=sub_folder.uuid)
    assert len(sch.pages) == 1
    assert sch.pages[0].name == "Page1"
    assert sch.pages[0].sheet_number == 1

    page2 = project.create_schematic_page(sch.uuid, "PowerStage")
    assert page2.sheet_number == 2
    with pytest.raises(ConflictError):
        project.create_schematic("MainSch")
    with pytest.raises(ConflictError):
        project.create_schematic_page(sch.uuid, "PowerStage")

    board = project.create_board("MainPCB", schematic_uuid=sch.uuid, folder_uuid=root_folder.uuid)
    with pytest.raises(ConflictError):
        project.create_board("MainPCB")
    with pytest.raises(NotFoundError):
        project.create_board("BadPCB", schematic_uuid="missing-sch")

    project.update_page_data(sch.pages[0].uuid, {"wires": [{"id": "w1"}], "label": "中文"})
    project.update_board_data(board.uuid, {"layers": 2, "outline": [[0, 0], [50, 0], [50, 40], [0, 40]]})
    project.get_project_info().libraries = {"devices": {"R1": {"name": "R_0603"}}}

    assert project.get_schematic("MainSch").uuid == sch.uuid
    assert project.get_board("MainPCB").uuid == board.uuid
    assert project.get_schematic_page(page2.uuid).name == "PowerStage"
    assert len(project.list_documents()) == 6

    epro_file = project.save_project("demo.epro")
    assert epro_file.exists()
    with pytest.raises(ConflictError):
        project.save_project("demo.epro", overwrite=False)

    project.close_project()
    assert project.is_open() is False

    reopened = project.open_project("demo.epro")
    assert reopened.name == "传感器控制板"
    assert reopened.description == "演示工程"
    assert len(reopened.folders) == 2
    assert len(reopened.schematics) == 1
    assert len(reopened.schematics[0].pages) == 2
    assert reopened.schematics[0].pages[0].document_data["label"] == "中文"
    assert reopened.boards[0].document_data["layers"] == 2
    assert reopened.libraries["devices"]["R1"]["name"] == "R_0603"

    assert project.delete_document(page2.uuid) is True
    assert len(project.get_schematic("MainSch").pages) == 1
    assert project.delete_document("unknown-uuid") is False
    assert project.delete_document(root_folder.uuid) is True
    assert project.get_board("MainPCB").folder_uuid is None


def test_open_project_security_and_validation(tmp_path: Path) -> None:
    project = DMT_Project()

    for evil_name in ["../escape.json", "/abs/escape.json", "win\\path.json", "C:drive.json"]:
        bad_zip = tmp_path / "zip_slip.epro"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zi = zipfile.ZipInfo("placeholder.json")
            zi.filename = evil_name
            zf.writestr(zi, "{}")
        with pytest.raises(SecurityError):
            project.open_project(bad_zip)

    symlink_zip = tmp_path / "symlink.epro"
    with zipfile.ZipFile(symlink_zip, "w") as zf:
        zi = zipfile.ZipInfo("project.json")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")
    with pytest.raises(SecurityError):
        project.open_project(symlink_zip)

    missing_page_zip = tmp_path / "missing_page.epro"
    with zipfile.ZipFile(missing_page_zip, "w") as zf:
        zf.writestr(
            "project.json",
            json.dumps(
                {
                    "uuid": "proj1",
                    "name": "Demo",
                    "schematics": [
                        {
                            "uuid": "sch1",
                            "name": "S1",
                            "pages": [{"uuid": "p1", "name": "Page1", "sheet_number": 1}],
                        }
                    ],
                    "boards": [],
                }
            ),
        )
        zf.writestr("libraries/library.json", "{}")
    with pytest.raises(ValidationError):
        project.open_project(missing_page_zip)

    with pytest.raises(NotFoundError):
        project.open_project(tmp_path / "does_not_exist.epro")


def test_select_and_editor_controls() -> None:
    bus = SYS_MessageBus()
    select_ctrl = DMT_SelectControl(bus=bus)
    assert select_ctrl.get_active_document_uuid() is None
    assert select_ctrl.get_selected() == []

    select_ctrl.set_active_document("doc1")
    assert select_ctrl.get_active_document_uuid() == "doc1"
    assert select_ctrl.select("doc1", ["p1", "p2", "p1"]) == ["p1", "p2"]
    assert select_ctrl.select("doc1", ["p3"], append=True) == ["p1", "p2", "p3"]
    assert select_ctrl.get_selected() == ["p1", "p2", "p3"]
    assert select_ctrl.deselect("doc1", ["p2"]) == ["p1", "p3"]
    assert select_ctrl.deselect("doc1") == []
    select_ctrl.select("doc2", ["x1"])
    select_ctrl.clear_all()
    assert select_ctrl.get_selected("doc2") == []

    editor = DMT_EditorControl(bus=bus, max_undo=2)
    with pytest.raises(StateError):
        editor.set_viewport("doc1", zoom=2.0)
    with pytest.raises(StateError):
        editor.undo("doc1")

    editor.open_document("doc1")
    assert editor.get_open_documents() == ["doc1"]
    vp = editor.set_viewport("doc1", zoom=1.5, pan_x=10.0, pan_y=-5.0)
    assert vp["zoom"] == 1.5
    assert editor.get_viewport("doc1")["pan_y"] == -5.0

    with pytest.raises(ValidationError):
        editor.set_viewport("doc1", zoom=0.0)
    with pytest.raises(ValidationError):
        editor.set_viewport("doc1", zoom=1.0, pan_x=float("inf"))

    editor.push_undo_snapshot("doc1", {"step": 1}, label="first")
    editor.push_undo_snapshot("doc1", {"step": 2}, label="second")
    editor.push_undo_snapshot("doc1", {"step": 3}, label="third")

    undone1 = editor.undo("doc1")
    assert undone1 is not None and undone1["state"] == {"step": 3} and undone1["label"] == "third"
    undone2 = editor.undo("doc1")
    assert undone2 is not None and undone2["state"] == {"step": 2}
    # max_undo=2 evicted step 1
    assert editor.undo("doc1") is None
    with pytest.raises(StateError):
        editor.undo("doc1", strict=True)

    redone = editor.redo("doc1")
    assert redone is not None and redone["state"] == {"step": 2}
    editor.push_undo_snapshot("doc1", {"step": 4}, label="branch")
    assert editor.redo("doc1") is None
    with pytest.raises(StateError):
        editor.redo("doc1", strict=True)

    assert editor.close_document("doc1") is True
    assert editor.close_document("doc1") is False
