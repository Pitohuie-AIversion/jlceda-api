"""Unit and boundary tests for jlceda.sys."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jlceda.core import ConflictError, NotFoundError, SecurityError, ValidationError
from jlceda.sys import (
    SYS_Bridge,
    SYS_Dialog,
    SYS_Environment,
    SYS_Event,
    SYS_FileManager,
    SYS_MessageBus,
    SYS_Storage,
    SYS_ToastMessage,
)


def test_environment_and_file_manager(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    env = SYS_Environment(workspace_root=ws, mode="headless")
    assert env.is_headless()
    assert env.get_workspace_root() == ws.resolve()
    assert env.get_version() == "0.1.5"
    assert env.get_api_level() == "2.2"
    assert env.get_platform()["mode"] == "headless"

    file_target = tmp_path / "existing.txt"
    file_target.write_text("hi", encoding="utf-8")
    with pytest.raises(ValidationError):
        env.set_workspace_root(file_target)

    fm = SYS_FileManager(env)
    fm.mkdir("docs")
    fm.write_text("docs/hello.txt", "你好嘉立创EDA", overwrite=False)
    assert fm.exists("docs/hello.txt")
    assert fm.read_text("docs/hello.txt") == "你好嘉立创EDA"
    assert fm.list_dir("docs") == ["hello.txt"]

    with pytest.raises(ConflictError):
        fm.write_text("docs/hello.txt", "overwrite", overwrite=False)

    fm.write_bytes("bin/data.bin", b"\x00\x01\x02")
    assert fm.read_bytes("bin/data.bin") == b"\x00\x01\x02"

    assert fm.delete("docs/hello.txt") is True
    assert fm.delete("docs/hello.txt") is False
    assert fm.delete("bin") is True

    with pytest.raises(NotFoundError):
        fm.read_text("missing.txt")
    with pytest.raises(SecurityError):
        fm.read_text("../existing.txt")
    with pytest.raises(SecurityError):
        fm.delete("")
    with pytest.raises(SecurityError):
        fm.delete(".")


def test_storage_atomic_persistence_and_validation(tmp_path: Path) -> None:
    store_path = tmp_path / "prefs" / "settings.json"
    storage = SYS_Storage(store_path)
    storage.set_item("theme.name", "dark")
    storage.set_item("grid.mm", 0.25)
    storage.set_item("nested", {"a": [1, 2]})

    assert storage.has_key("theme.name")
    assert storage.keys("grid") == ["grid.mm"]
    nested_copy = storage.get_item("nested")
    nested_copy["a"].append(99)
    assert storage.get_item("nested") == {"a": [1, 2]}

    reloaded = SYS_Storage(store_path)
    assert reloaded.get_item("theme.name") == "dark"
    assert reloaded.get_item("grid.mm") == 0.25

    assert reloaded.remove_item("theme.name") is True
    assert reloaded.remove_item("theme.name") is False
    reloaded.clear()
    assert reloaded.keys() == []

    with pytest.raises(ValidationError):
        storage.set_item("   ", 1)
    with pytest.raises(ValidationError):
        storage.set_item("bad", float("nan"))

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValidationError):
        SYS_Storage(bad_json)


def test_message_bus_toast_and_dialog() -> None:
    bus = SYS_MessageBus(max_history=3)
    seen_dmt: list[SYS_Event] = []
    seen_all: list[SYS_Event] = []
    sub1 = bus.subscribe("dmt.*", seen_dmt.append)
    bus.subscribe("*", seen_all.append)

    bus.publish("dmt.project.created", {"name": "demo"})
    bus.publish("sch.wire.added", {"id": "w1"})
    bus.publish("dmt.board.saved", {"name": "pcb1"})
    bus.publish("pcb.track.added", {"id": "t1"})

    assert [e.topic for e in seen_dmt] == ["dmt.project.created", "dmt.board.saved"]
    assert len(seen_all) == 4
    assert len(bus.get_history(limit=10)) == 3
    assert [e.topic for e in bus.get_history(topic="dmt.*")] == ["dmt.board.saved"]

    assert bus.unsubscribe(sub1) is True
    assert bus.unsubscribe(sub1) is False
    bus.clear_history()
    assert bus.get_history() == []

    toast = SYS_ToastMessage(bus=bus)
    toast.show_info("Ready")
    toast.show_warning("Check clearance")
    toast.show_error("Failed")
    assert len(toast.get_messages()) == 3
    assert len(toast.get_messages("error")) == 1
    toast.clear()
    assert toast.get_messages() == []

    dialog = SYS_Dialog(bus=bus)
    assert dialog.confirm("Save", "Proceed?", default=True) is True
    assert dialog.prompt("Name", "Enter name", default="Board1") == "Board1"
    dialog.alert("Done", "Completed")

    captured_calls: list[str] = []

    def custom_handler(kind: str, ctx: dict[str, object]) -> object:
        captured_calls.append(kind)
        if kind == "confirm":
            return False
        if kind == "prompt":
            return "CustomName"
        return None

    dialog.set_handler(custom_handler)
    assert dialog.confirm("Save", "Proceed?", default=True) is False
    assert dialog.prompt("Name", "Enter name", default="Board1") == "CustomName"
    dialog.alert("Notice", "Saved")
    assert captured_calls == ["confirm", "prompt", "alert"]


def test_bridge_json_rpc_dispatch() -> None:
    bridge = SYS_Bridge()

    def add(a: int, b: int = 10) -> int:
        if a < 0:
            raise ValidationError("a must be >= 0")
        return a + b

    notifications: list[str] = []

    def log_msg(text: str) -> None:
        notifications.append(text)

    bridge.register_method("math.add", add)
    bridge.register_method("sys.log", log_msg)
    assert bridge.list_methods() == ["math.add", "sys.log"]

    req_pos = bridge.build_request("math.add", [2, 3], request_id=1)
    assert bridge.dispatch(req_pos) == {"jsonrpc": "2.0", "id": 1, "result": 5}

    req_kw = bridge.build_request("math.add", {"a": 5}, request_id="r2")
    assert bridge.dispatch(req_kw) == {"jsonrpc": "2.0", "id": "r2", "result": 15}

    notif = bridge.build_request("sys.log", {"text": "hello"}, request_id=None)
    assert "id" not in notif
    assert bridge.dispatch(notif) is None
    assert notifications == ["hello"]
    assert bridge.dispatch_json(json.dumps(notif)) == ""

    # Error responses
    parse_err = json.loads(bridge.dispatch_json("{bad json"))
    assert parse_err["error"]["code"] == -32700

    bad_req = bridge.dispatch({"jsonrpc": "1.0", "method": "math.add", "id": 1})
    assert bad_req is not None and bad_req["error"]["code"] == -32600

    missing_method = bridge.dispatch({"jsonrpc": "2.0", "method": "unknown.fn", "id": 2})
    assert missing_method is not None and missing_method["error"]["code"] == -32601

    bad_params = bridge.dispatch({"jsonrpc": "2.0", "method": "math.add", "params": {"c": 1}, "id": 3})
    assert bad_params is not None and bad_params["error"]["code"] == -32602

    domain_val_err = bridge.dispatch({"jsonrpc": "2.0", "method": "math.add", "params": [-1], "id": 4})
    assert domain_val_err is not None and domain_val_err["error"]["code"] == -32602

    def crash() -> None:
        raise RuntimeError("boom")

    bridge.register_method("sys.crash", crash)
    internal_err = bridge.dispatch({"jsonrpc": "2.0", "method": "sys.crash", "id": 5})
    assert internal_err is not None and internal_err["error"]["code"] == -32603

    assert bridge.unregister_method("sys.crash") is True
    assert bridge.unregister_method("sys.crash") is False
