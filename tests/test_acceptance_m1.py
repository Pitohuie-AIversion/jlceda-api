"""Independent black-box acceptance tests for Milestone M1 (core, sys, dmt).

Verified against SPEC.md §4 and §5.1 observable contracts.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import zipfile
from pathlib import Path

import pydantic
import pytest

from jlceda.core import (
    BBox,
    BridgeError,
    ConflictError,
    ExportError,
    JlcBaseModel,
    JlcEdaError,
    NotFoundError,
    Point2D,
    RuleCheckError,
    SecurityError,
    StateError,
    Unit,
    ValidationError,
    arc_to_polyline,
    distance_point_to_point,
    distance_point_to_polygon,
    distance_point_to_segment,
    distance_segment_to_segment,
    from_mm,
    is_closed_polygon,
    point_in_polygon,
    point_on_segment,
    polygon_area,
    polygon_is_simple,
    require_finite,
    require_non_empty_str,
    require_non_negative,
    require_positive,
    require_uuid,
    resolve_safe_path,
    rotate_point,
    segments_intersect,
    to_mm,
)
from jlceda.dmt import (
    DMT_EditorControl,
    DMT_Project,
    DMT_SelectControl,
)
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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_dir_escape_link(target: Path, link_path: Path) -> None:
    """Create a directory symlink, falling back to an NTFS junction on WinError 1314."""
    try:
        os.symlink(target, link_path, target_is_directory=True)
        return
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return
    pytest.skip("Directory symlink/junction creation not permitted in this terminal")


# ---------------------------------------------------------------------------
# 1. Core: Errors, Models, Units, Validation, Geometry
# ---------------------------------------------------------------------------


def test_error_hierarchy_codes_and_details() -> None:
    err_classes = [
        (ValidationError, "VALIDATION_ERROR"),
        (NotFoundError, "NOT_FOUND"),
        (ConflictError, "CONFLICT"),
        (SecurityError, "SECURITY_ERROR"),
        (StateError, "STATE_ERROR"),
        (BridgeError, "BRIDGE_ERROR"),
        (RuleCheckError, "RULE_CHECK_ERROR"),
        (ExportError, "EXPORT_ERROR"),
    ]
    for cls, expected_code in err_classes:
        err = cls("problem", details={"field": "x"})
        assert isinstance(err, JlcEdaError)
        assert err.code == expected_code
        assert err.details == {"field": "x"}
        assert "problem" in str(err)


def test_jlc_base_model_strict_extra_and_assignment() -> None:
    class SampleModel(JlcBaseModel):
        name: str
        count: int

    m = SampleModel(name="demo", count=3)
    assert m.name == "demo"

    with pytest.raises(pydantic.ValidationError):
        SampleModel(name="demo", count=3, unexpected=True)  # type: ignore[call-arg]

    with pytest.raises(pydantic.ValidationError):
        m.count = "not_an_int"  # type: ignore[assignment]


@pytest.mark.parametrize(
    ("value", "unit", "expected_mm"),
    [
        (0.0, Unit.MM, 0.0),
        (12.5, "mm", 12.5),
        (100.0, Unit.MIL, 2.54),
        (-40.0, "mil", -1.016),
        (1.0, Unit.INCH, 25.4),
        (0.5, "inch", 12.7),
        (254.0, Unit.COORD, 2.54),
        (-100.0, "coord", -1.0),
    ],
)
def test_unit_conversions_exact_and_roundtrip(
    value: float, unit: Unit | str, expected_mm: float
) -> None:
    mm_val = to_mm(value, unit)
    assert mm_val == pytest.approx(expected_mm, rel=1e-12, abs=1e-12)
    back = from_mm(mm_val, unit)
    assert back == pytest.approx(value, rel=1e-12, abs=1e-12)


@pytest.mark.parametrize("bad_unit", ["cm", "um", "px", "", "MM_BAD"])
def test_unit_conversions_reject_invalid_unit(bad_unit: str) -> None:
    with pytest.raises(ValidationError):
        to_mm(10.0, bad_unit)
    with pytest.raises(ValidationError):
        from_mm(10.0, bad_unit)


@pytest.mark.parametrize(
    "bad_value",
    [float("nan"), float("inf"), float("-inf"), True, False],
)
def test_unit_conversions_reject_non_finite_and_bool(bad_value: float | bool) -> None:
    with pytest.raises(ValidationError):
        to_mm(bad_value, Unit.MM)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        from_mm(bad_value, Unit.MIL)  # type: ignore[arg-type]


def test_validation_invariants_and_safe_path(tmp_path: Path) -> None:
    assert require_finite(-3.5, "v") == -3.5
    assert require_positive(0.001, "v") == 0.001
    assert require_non_negative(0.0, "v") == 0.0
    assert require_non_empty_str("  ok  ", "s") == "  ok  "

    generated = require_uuid()
    assert len(generated) == 32
    assert require_uuid("abc_123-XYZ") == "abc_123-XYZ"

    for bad_num in (float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValidationError):
            require_finite(bad_num, "x")  # type: ignore[arg-type]

    for bad_pos in (0.0, -1.0, True, float("nan")):
        with pytest.raises(ValidationError):
            require_positive(bad_pos, "x")  # type: ignore[arg-type]

    for bad_nonneg in (-1e-9, False, float("-inf")):
        with pytest.raises(ValidationError):
            require_non_negative(bad_nonneg, "x")  # type: ignore[arg-type]

    for bad_str in ("", "   ", "\t\n", 123):
        with pytest.raises(ValidationError):
            require_non_empty_str(bad_str, "s")  # type: ignore[arg-type]

    for bad_uuid in ("", "has space", "bad/slash", "bad\nctrl", "a" * 129):
        with pytest.raises(ValidationError):
            require_uuid(bad_uuid)

    root = tmp_path / "workspace"
    root.mkdir()
    safe_file = resolve_safe_path(root, "sub/dir/file.json")
    assert safe_file == root.resolve() / "sub" / "dir" / "file.json"

    outside = tmp_path / "outside_secret"
    outside.mkdir()
    for bad_rel in ("../outside_secret", "a/../../outside_secret", str(outside), "bad\x00name"):
        with pytest.raises(SecurityError):
            resolve_safe_path(root, bad_rel)

    symlink_path = root / "escape_link"
    _make_dir_escape_link(outside, symlink_path)
    with pytest.raises(SecurityError):
        resolve_safe_path(root, "escape_link/secret.txt")


@pytest.mark.parametrize(
    ("p", "origin", "angle", "mirrored", "expected"),
    [
        # Unmirrored CCW rotations around origin
        (Point2D(x=2.0, y=0.0), Point2D(x=0.0, y=0.0), 90.0, False, (0.0, 2.0)),
        (Point2D(x=3.0, y=1.0), Point2D(x=1.0, y=1.0), 90.0, False, (1.0, 3.0)),
        # Mirror across vertical axis BEFORE CCW rotation:
        # (1, 2) around (0, 0) -> mirror dx=-1, dy=2 -> CCW 90 -> (-2, -1)
        (Point2D(x=1.0, y=2.0), Point2D(x=0.0, y=0.0), 90.0, True, (-2.0, -1.0)),
        # Non-zero origin (10, 5), point (13, 7): dx=3, dy=2 -> mirror dx=-3 -> 180 CCW -> (3, -2) -> (13, 3)
        (Point2D(x=13.0, y=7.0), Point2D(x=10.0, y=5.0), 180.0, True, (13.0, 3.0)),
        # 45 deg mirrored: dx=1, dy=0 -> mirror dx=-1, dy=0 -> CCW 45 -> (-sqrt(2)/2, -sqrt(2)/2)
        (
            Point2D(x=1.0, y=0.0),
            Point2D(x=0.0, y=0.0),
            45.0,
            True,
            (-math.sqrt(2) / 2, -math.sqrt(2) / 2),
        ),
    ],
)
def test_rotate_point_mirror_before_ccw_rotation(
    p: Point2D,
    origin: Point2D,
    angle: float,
    mirrored: bool,
    expected: tuple[float, float],
) -> None:
    res = rotate_point(p, origin, angle, mirrored=mirrored)
    assert res.x == pytest.approx(expected[0], abs=1e-9)
    assert res.y == pytest.approx(expected[1], abs=1e-9)


def test_arc_to_polyline_sweep_clamping_and_validation() -> None:
    pts_pos = arc_to_polyline(Point2D(x=1.0, y=2.0), 5.0, 0.0, 450.0, segments=4)
    assert len(pts_pos) == 5
    # Clamped to +360 -> end angle equals 360 deg (same as 0 deg)
    assert pts_pos[0].x == pytest.approx(6.0, abs=1e-9)
    assert pts_pos[0].y == pytest.approx(2.0, abs=1e-9)
    assert pts_pos[2].x == pytest.approx(-4.0, abs=1e-9)
    assert pts_pos[2].y == pytest.approx(2.0, abs=1e-9)
    assert pts_pos[-1].x == pytest.approx(6.0, abs=1e-9)
    assert pts_pos[-1].y == pytest.approx(2.0, abs=1e-9)

    pts_neg = arc_to_polyline(Point2D(x=0.0, y=0.0), 2.0, 90.0, -450.0, segments=4)
    assert len(pts_neg) == 5
    # Clamped to -360 -> start 90, mid -90 (0, -2), end -270 (0, 2)
    assert pts_neg[0].x == pytest.approx(0.0, abs=1e-9)
    assert pts_neg[0].y == pytest.approx(2.0, abs=1e-9)
    assert pts_neg[2].x == pytest.approx(0.0, abs=1e-9)
    assert pts_neg[2].y == pytest.approx(-2.0, abs=1e-9)
    assert pts_neg[-1].x == pytest.approx(0.0, abs=1e-9)
    assert pts_neg[-1].y == pytest.approx(2.0, abs=1e-9)

    with pytest.raises(ValidationError):
        arc_to_polyline(Point2D(x=0.0, y=0.0), 0.0, 0.0, 90.0, segments=8)
    with pytest.raises(ValidationError):
        arc_to_polyline(Point2D(x=0.0, y=0.0), -1.0, 0.0, 90.0, segments=8)
    with pytest.raises(ValidationError):
        arc_to_polyline(Point2D(x=0.0, y=0.0), 1.0, 0.0, 90.0, segments=1)


def test_polygon_is_simple_and_geometry_queries() -> None:
    square = [
        Point2D(x=0.0, y=0.0),
        Point2D(x=10.0, y=0.0),
        Point2D(x=10.0, y=10.0),
        Point2D(x=0.0, y=10.0),
    ]
    concave = [
        Point2D(x=0.0, y=0.0),
        Point2D(x=10.0, y=0.0),
        Point2D(x=10.0, y=4.0),
        Point2D(x=4.0, y=4.0),
        Point2D(x=4.0, y=10.0),
        Point2D(x=0.0, y=10.0),
    ]
    bowtie = [
        Point2D(x=0.0, y=0.0),
        Point2D(x=10.0, y=10.0),
        Point2D(x=10.0, y=0.0),
        Point2D(x=0.0, y=10.0),
    ]
    collinear = [
        Point2D(x=0.0, y=0.0),
        Point2D(x=5.0, y=0.0),
        Point2D(x=10.0, y=0.0),
    ]

    assert polygon_is_simple(square) is True
    assert polygon_is_simple(concave) is True
    assert polygon_is_simple(bowtie) is False
    assert polygon_is_simple(collinear) is False
    assert polygon_is_simple(square[:2]) is False

    assert polygon_area(square) == pytest.approx(100.0)
    assert is_closed_polygon(square + [Point2D(x=0.0, y=0.0)]) is True
    assert is_closed_polygon(square) is False

    assert point_in_polygon(Point2D(x=5.0, y=5.0), square) is True
    assert point_in_polygon(Point2D(x=15.0, y=5.0), square) is False
    assert distance_point_to_polygon(Point2D(x=5.0, y=5.0), square) == pytest.approx(0.0)
    assert distance_point_to_polygon(Point2D(x=13.0, y=4.0), square) == pytest.approx(3.0)

    assert distance_point_to_point(Point2D(x=0.0, y=0.0), Point2D(x=3.0, y=4.0)) == pytest.approx(5.0)
    assert distance_point_to_segment(
        Point2D(x=5.0, y=3.0), Point2D(x=0.0, y=0.0), Point2D(x=10.0, y=0.0)
    ) == pytest.approx(3.0)
    assert distance_segment_to_segment(
        Point2D(x=0.0, y=0.0),
        Point2D(x=5.0, y=0.0),
        Point2D(x=2.0, y=2.0),
        Point2D(x=8.0, y=2.0),
    ) == pytest.approx(2.0)
    assert segments_intersect(
        Point2D(x=0.0, y=0.0),
        Point2D(x=4.0, y=4.0),
        Point2D(x=0.0, y=4.0),
        Point2D(x=4.0, y=0.0),
    ) is True
    assert point_on_segment(
        Point2D(x=2.0, y=2.0), Point2D(x=0.0, y=0.0), Point2D(x=4.0, y=4.0)
    ) is True

    b1 = BBox(min_x=0.0, min_y=0.0, max_x=10.0, max_y=10.0)
    b2 = BBox(min_x=9.0, min_y=9.0, max_x=12.0, max_y=12.0)
    assert b1.contains(Point2D(x=10.0, y=10.0)) is True
    assert b1.intersects(b2) is True
    assert b1.expand(1.0).max_x == pytest.approx(11.0)


# ---------------------------------------------------------------------------
# 2. Sys: Environment, FileManager, Storage, MessageBus, Dialog/Toast, Bridge
# ---------------------------------------------------------------------------


def test_sys_environment_and_file_manager_utf8_security_and_conflicts(tmp_path: Path) -> None:
    ws = tmp_path / "工程目录_UTF8_测试"
    env = SYS_Environment(workspace_root=ws, mode="headless")
    assert env.is_headless() is True
    assert isinstance(env.get_version(), str) and env.get_version()
    assert isinstance(env.get_api_level(), str) and env.get_api_level()
    platform_info = env.get_platform()
    assert "system" in platform_info
    assert env.get_workspace_root() == ws.resolve()

    blocking_file = tmp_path / "not_a_dir.txt"
    blocking_file.write_text("hi", encoding="utf-8")
    with pytest.raises(ValidationError):
        env.set_workspace_root(blocking_file)

    fm = SYS_FileManager(env)
    fm.mkdir("原理图/子目录")
    written = fm.write_text("原理图/子目录/说明_αβ.txt", "嘉立创EDA测试内容 🚀", overwrite=False)
    assert written.exists()
    assert fm.exists("原理图/子目录/说明_αβ.txt") is True
    assert fm.read_text("原理图/子目录/说明_αβ.txt") == "嘉立创EDA测试内容 🚀"
    assert "说明_αβ.txt" in fm.list_dir("原理图/子目录")

    with pytest.raises(ConflictError):
        fm.write_text("原理图/子目录/说明_αβ.txt", "new", overwrite=False)

    fm.write_bytes("bin/data.bin", b"\x00\x01\xff", overwrite=False)
    assert fm.read_bytes("bin/data.bin") == b"\x00\x01\xff"
    with pytest.raises(ConflictError):
        fm.write_bytes("bin/data.bin", b"\x02", overwrite=False)

    # Traversal & delete-root security checks
    with pytest.raises(SecurityError):
        fm.write_text("../escape.txt", "bad")
    with pytest.raises(SecurityError):
        fm.read_text("../../escape.txt")
    with pytest.raises(SecurityError):
        fm.read_bytes(str(blocking_file))

    outside_dir = tmp_path / "outside_target"
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("secret", encoding="utf-8")
    _make_dir_escape_link(outside_dir, ws / "sym_escape")
    with pytest.raises(SecurityError):
        fm.read_text("sym_escape/secret.txt")

    for root_expr in ("", ".", "原理图/.."):
        with pytest.raises(SecurityError):
            fm.delete(root_expr)

    assert fm.delete("bin/data.bin") is True
    assert fm.exists("bin/data.bin") is False
    assert fm.delete("bin/nonexistent.bin") is False


def test_sys_storage_atomic_persistence_nan_rejection_and_prefixes(tmp_path: Path) -> None:
    store_file = tmp_path / "storage" / "配置.json"
    s1 = SYS_Storage(storage_path=store_file)
    s1.set_item("sch.grid", 2.54)
    s1.set_item("sch.snap", True)
    s1.set_item("pcb.名称", "双面板")
    s1.set_item("other.key", {"nested": [1, 2]})

    for bad_val in (float("nan"), float("inf"), float("-inf"), {"nested": float("nan")}):
        with pytest.raises(ValidationError):
            s1.set_item("bad.float", bad_val)

    with pytest.raises(ValidationError):
        s1.set_item("   ", 1)

    # Reload from disk in fresh instance
    s2 = SYS_Storage(storage_path=store_file)
    assert s2.has_key("sch.grid") is True
    assert s2.get_item("sch.grid") == 2.54
    assert s2.get_item("pcb.名称") == "双面板"
    assert s2.get_item("missing", default="fallback") == "fallback"
    assert sorted(s2.keys(prefix="sch.")) == ["sch.grid", "sch.snap"]

    assert s2.remove_item("sch.snap") is True
    assert s2.remove_item("sch.snap") is False
    assert s2.has_key("sch.snap") is False

    s2.clear()
    assert s2.keys() == []
    assert SYS_Storage(storage_path=store_file).keys() == []


def test_sys_message_bus_wildcards_history_toast_and_dialog() -> None:
    bus = SYS_MessageBus(max_history=3)
    exact_events: list[SYS_Event] = []
    prefix_events: list[SYS_Event] = []
    all_events: list[SYS_Event] = []

    sub_exact = bus.subscribe("dmt.project.saved", exact_events.append)
    sub_prefix = bus.subscribe("dmt.*", prefix_events.append)
    sub_all = bus.subscribe("*", all_events.append)

    bus.publish("dmt.project.opened", {"name": "P1"}, source="dmt")
    bus.publish("dmt.project.saved", {"name": "P1"}, source="dmt")
    bus.publish("sch.wire.added", {"id": "w1"}, source="sch")
    bus.publish("pcb.track.added", {"id": "t1"}, source="pcb")

    assert [e.topic for e in exact_events] == ["dmt.project.saved"]
    assert [e.topic for e in prefix_events] == ["dmt.project.opened", "dmt.project.saved"]
    assert len(all_events) == 4

    # History bounded by max_history=3
    hist_all = bus.get_history(limit=10)
    assert len(hist_all) == 3
    assert [e.topic for e in hist_all] == [
        "dmt.project.saved",
        "sch.wire.added",
        "pcb.track.added",
    ]
    assert len(bus.get_history(topic="dmt.*", limit=10)) == 1

    assert bus.unsubscribe(sub_exact) is True
    assert bus.unsubscribe(sub_exact) is False
    assert bus.unsubscribe(sub_prefix) is True
    assert bus.unsubscribe(sub_all) is True
    bus.clear_history()
    assert bus.get_history() == []

    # Toast & Dialog
    toast = SYS_ToastMessage(bus=bus)
    toast.show_info("Loaded")
    toast.show_warning("Check clearance")
    toast.show_error("Failed", title="Fatal")
    assert len(toast.get_messages()) == 3
    assert len(toast.get_messages(level="error")) == 1
    toast.clear()
    assert toast.get_messages() == []

    dialog = SYS_Dialog(bus=bus)
    assert dialog.confirm("Q", "Proceed?", default=True) is True
    assert dialog.prompt("Q", "Name?", default="U1") == "U1"
    assert dialog.alert("Notice", "Done") is None

    seen_dialogs: list[tuple[str, dict[str, object]]] = []

    def custom_handler(kind: str, payload: dict[str, object]) -> object:
        seen_dialogs.append((kind, payload))
        if kind == "confirm":
            return False
        if kind == "prompt":
            return "custom_val"
        return None

    dialog.set_handler(custom_handler)
    assert dialog.confirm("Q", "Proceed?", default=True) is False
    assert dialog.prompt("Q", "Name?", default="U1") == "custom_val"
    dialog.alert("Notice", "Done")
    assert [k for k, _ in seen_dialogs] == ["confirm", "prompt", "alert"]

    dialog.set_handler(None)
    assert dialog.prompt("Q", "Name?", default="fallback") == "fallback"


def test_sys_bridge_json_rpc_2_0_contract() -> None:
    bridge = SYS_Bridge()
    recorded: list[str] = []

    def add(a: int, b: int = 10) -> int:
        return a + b

    def notify_log(msg: str) -> str:
        recorded.append(msg)
        return "ok"

    def validate_positive(x: float) -> float:
        return require_positive(x, "x")

    def boom() -> None:
        raise RuntimeError("boom internal")

    bridge.register_method("math.add", add)
    bridge.register_method("log.note", notify_log)
    bridge.register_method("val.pos", validate_positive)
    bridge.register_method("sys.boom", boom)
    assert sorted(bridge.list_methods()) == ["log.note", "math.add", "sys.boom", "val.pos"]

    # Positional list args
    req_pos = bridge.build_request("math.add", [3, 4], request_id=1)
    resp_pos = bridge.dispatch(req_pos)
    assert resp_pos == {"jsonrpc": "2.0", "id": 1, "result": 7}

    # Keyword dict args (with default parameter)
    req_kw = bridge.build_request("math.add", {"a": 5}, request_id="r2")
    resp_kw = bridge.dispatch(req_kw)
    assert resp_kw == {"jsonrpc": "2.0", "id": "r2", "result": 15}

    # Notification (omitted "id" key): returns None on dispatch, "" on dispatch_json
    notif_dict = {"jsonrpc": "2.0", "method": "log.note", "params": ["hello"]}
    assert bridge.dispatch(notif_dict) is None
    assert bridge.dispatch_json(json.dumps({"jsonrpc": "2.0", "method": "log.note", "params": {"msg": "world"}})) == ""
    assert recorded == ["hello", "world"]

    # Invalid JSON -> -32700
    parse_err = json.loads(bridge.dispatch_json("{not valid json"))
    assert parse_err["error"]["code"] == -32700

    # Invalid request -> -32600
    bad_req = json.loads(bridge.dispatch_json(json.dumps({"jsonrpc": "1.0", "method": "math.add", "id": 2})))
    assert bad_req["error"]["code"] == -32600

    # Unknown method -> -32601
    unknown = json.loads(bridge.dispatch_json(json.dumps({"jsonrpc": "2.0", "method": "no.such", "id": 3})))
    assert unknown["error"]["code"] == -32601

    # Signature bind mismatch & ValidationError -> -32602
    for bad_params in ([1, 2, 3], {"wrong": 1}, []):
        mismatch = bridge.dispatch({"jsonrpc": "2.0", "method": "math.add", "params": bad_params, "id": 4})
        assert mismatch is not None
        assert mismatch["error"]["code"] == -32602

    val_err = bridge.dispatch({"jsonrpc": "2.0", "method": "val.pos", "params": [-5.0], "id": 5})
    assert val_err is not None
    assert val_err["error"]["code"] == -32602

    # Internal exception -> -32603
    internal_err = bridge.dispatch({"jsonrpc": "2.0", "method": "sys.boom", "id": 6})
    assert internal_err is not None
    assert internal_err["error"]["code"] == -32603

    assert bridge.unregister_method("sys.boom") is True
    assert bridge.unregister_method("sys.boom") is False


# ---------------------------------------------------------------------------
# 3. DMT: Project (.epro roundtrip, security, errors), SelectControl, EditorControl
# ---------------------------------------------------------------------------


def test_dmt_project_multisheet_epro_roundtrip_and_conflicts(tmp_path: Path) -> None:
    env = SYS_Environment(workspace_root=tmp_path / "ws")
    fm = SYS_FileManager(env)
    bus = SYS_MessageBus()
    proj = DMT_Project(file_manager=fm, bus=bus)

    assert proj.is_open() is False
    with pytest.raises(StateError):
        proj.get_project_info()

    info = proj.create_project("电源主板_V1", description="双路降压转换器", unit=Unit.MM)
    assert proj.is_open() is True
    assert info.name == "电源主板_V1"

    f_sch = proj.create_folder("原理图目录")
    f_sub1 = proj.create_folder("子模块", parent_uuid=f_sch.uuid)
    f_pcb = proj.create_folder("PCB目录")
    # Same folder name under a different parent must be allowed
    f_sub2 = proj.create_folder("子模块", parent_uuid=f_pcb.uuid)
    assert f_sub1.uuid != f_sub2.uuid

    # Duplicate folder under same parent -> ConflictError
    with pytest.raises(ConflictError):
        proj.create_folder("子模块", parent_uuid=f_sch.uuid)
    with pytest.raises(NotFoundError):
        proj.create_folder("孤立目录", parent_uuid="missing-uuid")

    sch1 = proj.create_schematic("主控原理图", folder_uuid=f_sub1.uuid)
    assert len(sch1.pages) == 1
    page1 = sch1.pages[0]
    page2 = proj.create_schematic_page(sch1.uuid, "电源页_Page2")
    sch2 = proj.create_schematic("接口原理图")
    # Same page name in a *different* schematic is allowed; in same schematic -> ConflictError
    proj.create_schematic_page(sch2.uuid, "电源页_Page2")
    with pytest.raises(ConflictError):
        proj.create_schematic_page(sch1.uuid, "电源页_Page2")
    with pytest.raises(ConflictError):
        proj.create_schematic("主控原理图")

    proj.update_page_data(page1.uuid, {"primitives": [{"type": "wire", "label": "VCC_3V3"}]})
    proj.update_page_data(page2.uuid, {"notes": "中文注释 αβγ"})

    board1 = proj.create_board("主板_PCB", schematic_uuid=sch1.uuid, folder_uuid=f_pcb.uuid)
    with pytest.raises(ConflictError):
        proj.create_board("主板_PCB")
    with pytest.raises(NotFoundError):
        proj.create_board("坏板", schematic_uuid="no-such-sch")
    proj.update_board_data(board1.uuid, {"layers": 4, "outline": [[0, 0], [50, 0], [50, 30], [0, 30]]})

    info_live = proj.get_project_info()
    info_live.libraries["custom_parts"] = [{"name": "R_0603", "value": "10k"}]

    epro_path = proj.save_project("exports/电源主板.epro", overwrite=False)
    assert epro_path.exists()
    with pytest.raises(ConflictError):
        proj.save_project("exports/电源主板.epro", overwrite=False)

    # Verify ZIP archive structure directly
    with zipfile.ZipFile(epro_path, "r") as zf:
        names = set(zf.namelist())
        assert "project.json" in names
        assert f"schematics/{page1.uuid}.json" in names
        assert f"schematics/{page2.uuid}.json" in names
        assert f"boards/{board1.uuid}.json" in names
        assert "libraries/library.json" in names

    # Close and verify StateError on closed project operations
    proj.close_project()
    assert proj.is_open() is False
    with pytest.raises(StateError):
        proj.list_documents()
    with pytest.raises(StateError):
        proj.save_project()

    # Re-open in a fresh DMT_Project instance and verify full roundtrip
    proj2 = DMT_Project(file_manager=fm, bus=bus)
    loaded = proj2.open_project("exports/电源主板.epro")
    assert loaded.name == "电源主板_V1"
    assert loaded.description == "双路降压转换器"
    assert len(loaded.folders) == 4
    assert len(loaded.schematics) == 2
    assert len(loaded.boards) == 1
    assert loaded.libraries == {"custom_parts": [{"name": "R_0603", "value": "10k"}]}
    assert proj2.get_schematic_page(page1.uuid).document_data == {
        "primitives": [{"type": "wire", "label": "VCC_3V3"}]
    }
    assert proj2.get_schematic_page(page2.uuid).document_data == {"notes": "中文注释 αβγ"}
    assert proj2.get_board("主板_PCB").document_data["layers"] == 4

    # Delete operations
    assert proj2.delete_document("unknown-uuid") is False
    assert proj2.delete_document(sch1.uuid) is True
    with pytest.raises(NotFoundError):
        proj2.get_schematic_page(page1.uuid)
    assert len(proj2.list_documents()) > 0


@pytest.mark.parametrize(
    ("bad_entry_name", "is_symlink"),
    [
        ("../evil.json", False),
        ("/abs.json", False),
        ("win\\evil.json", False),
        ("C:evil.json", False),
        ("bad\x00entry.json", False),
        ("schematics/symlink_page.json", True),
    ],
)
def test_dmt_open_project_rejects_zip_slip_and_symlinks(
    tmp_path: Path, bad_entry_name: str, is_symlink: bool
) -> None:
    malicious_zip = tmp_path / "malicious.epro"
    with zipfile.ZipFile(malicious_zip, "w") as zf:
        zf.writestr(
            "project.json",
            json.dumps(
                {
                    "uuid": "proj1",
                    "name": "Malicious",
                    "folders": [],
                    "schematics": [],
                    "boards": [],
                }
            ),
        )
        zf.writestr("libraries/library.json", "{}")
        if is_symlink:
            zi = zipfile.ZipInfo(bad_entry_name)
            zi.create_system = 3  # Unix
            zi.external_attr = (0o120777 << 16)
            zf.writestr(zi, "/etc/passwd")
        else:
            # Assign filename after ZipInfo construction so Python's ZipInfo.__init__
            # does not sanitize away backslashes or truncate null bytes.
            zi = zipfile.ZipInfo("placeholder")
            zi.filename = bad_entry_name
            zf.writestr(zi, "{}")

    proj = DMT_Project()
    with pytest.raises(SecurityError):
        proj.open_project(malicious_zip)


def test_dmt_open_project_rejects_malformed_json_or_missing_manifest(tmp_path: Path) -> None:
    broken_zip = tmp_path / "broken.epro"
    with zipfile.ZipFile(broken_zip, "w") as zf:
        zf.writestr("project.json", "{bad json")

    proj = DMT_Project()
    with pytest.raises(ValidationError):
        proj.open_project(broken_zip)

    missing_manifest = tmp_path / "empty.epro"
    with zipfile.ZipFile(missing_manifest, "w") as zf:
        zf.writestr("libraries/library.json", "{}")
    with pytest.raises(ValidationError):
        proj.open_project(missing_manifest)


def test_dmt_select_and_editor_controls() -> None:
    bus = SYS_MessageBus()
    sel = DMT_SelectControl(bus=bus)
    assert sel.get_active_document_uuid() is None

    sel.set_active_document("doc_1")
    assert sel.get_active_document_uuid() == "doc_1"
    assert sel.select("doc_1", ["p1", "p2"]) == ["p1", "p2"]
    assert sel.select("doc_1", ["p2", "p3"], append=True) == ["p1", "p2", "p3"]
    assert sel.select("doc_1", ["p4"], append=False) == ["p4"]
    sel.select("doc_2", ["q1", "q2"])
    assert sel.deselect("doc_2", ["q1"]) == ["q2"]
    assert sel.get_selected("doc_2") == ["q2"]
    assert sel.deselect("doc_2") == []
    sel.clear_all()
    assert sel.get_selected("doc_1") == []

    ed = DMT_EditorControl(bus=bus, max_undo=2)
    ed.open_document("doc_1")
    assert ed.get_open_documents() == ["doc_1"]

    vp = ed.set_viewport("doc_1", zoom=1.5, pan_x=10.0, pan_y=-5.0)
    assert vp["zoom"] == pytest.approx(1.5)
    assert ed.get_viewport("doc_1")["pan_y"] == pytest.approx(-5.0)

    for bad_zoom in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            ed.set_viewport("doc_1", zoom=bad_zoom)
    with pytest.raises(ValidationError):
        ed.set_viewport("doc_1", zoom=1.0, pan_x=float("nan"))

    assert ed.undo("doc_1", strict=False) is None
    assert ed.redo("doc_1", strict=False) is None
    with pytest.raises(StateError):
        ed.undo("doc_1", strict=True)
    with pytest.raises(StateError):
        ed.redo("doc_1", strict=True)

    ed.push_undo_snapshot("doc_1", {"step": 1}, label="s1")
    ed.push_undo_snapshot("doc_1", {"step": 2}, label="s2")
    ed.push_undo_snapshot("doc_1", {"step": 3}, label="s3")  # max_undo=2 evicts step 1

    u1 = ed.undo("doc_1", strict=True)
    assert u1 is not None
    assert u1["state"] == {"step": 3}
    assert u1["label"] == "s3"
    u2 = ed.undo("doc_1", strict=True)
    assert u2 is not None
    assert u2["state"] == {"step": 2}
    with pytest.raises(StateError):
        ed.undo("doc_1", strict=True)

    r1 = ed.redo("doc_1", strict=True)
    assert r1 is not None
    assert r1["state"] == {"step": 2}
    # Pushing new snapshot clears redo stack
    ed.push_undo_snapshot("doc_1", {"step": 4}, label="s4")
    with pytest.raises(StateError):
        ed.redo("doc_1", strict=True)

    assert ed.close_document("doc_1") is True
    assert ed.close_document("doc_1") is False
