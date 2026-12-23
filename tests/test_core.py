"""Unit and boundary tests for jlceda.core."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from pydantic import ValidationError as PydanticValidationError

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


class _SampleModel(JlcBaseModel):
    name: str
    count: int = 1


def test_error_hierarchy_and_serialization() -> None:
    err = ValidationError("bad value", details={"field": "width"})
    assert isinstance(err, JlcEdaError)
    assert err.code == "VALIDATION_ERROR"
    assert err.to_dict() == {
        "code": "VALIDATION_ERROR",
        "message": "bad value",
        "details": {"field": "width"},
    }
    assert NotFoundError("missing").code == "NOT_FOUND"
    assert ConflictError("dup").code == "CONFLICT"
    assert SecurityError("escape").code == "SECURITY_ERROR"
    assert StateError("closed").code == "STATE_ERROR"
    assert BridgeError("rpc").code == "BRIDGE_ERROR"
    assert RuleCheckError("erc").code == "RULE_CHECK_ERROR"
    assert ExportError("mfg").code == "EXPORT_ERROR"


def test_jlc_base_model_forbids_extra_and_validates_assignment() -> None:
    with pytest.raises(PydanticValidationError):
        _SampleModel(name="R1", unknown=123)  # type: ignore[call-arg]

    obj = _SampleModel(name="R1")
    with pytest.raises(PydanticValidationError):
        obj.count = "not-an-int"  # type: ignore[assignment]


def test_unit_conversions_and_invalid_units() -> None:
    assert to_mm(10.0, Unit.MM) == pytest.approx(10.0)
    assert to_mm(100.0, Unit.MIL) == pytest.approx(2.54)
    assert to_mm(1.0, Unit.INCH) == pytest.approx(25.4)
    assert to_mm(250.0, Unit.COORD) == pytest.approx(2.5)
    assert to_mm(100.0, "MIL") == pytest.approx(2.54)

    assert from_mm(2.54, Unit.MIL) == pytest.approx(100.0)
    assert from_mm(25.4, Unit.INCH) == pytest.approx(1.0)
    assert from_mm(2.5, Unit.COORD) == pytest.approx(250.0)

    with pytest.raises(ValidationError):
        to_mm(1.0, "cm")
    with pytest.raises(ValidationError):
        from_mm(float("nan"), Unit.MM)
    with pytest.raises(ValidationError):
        to_mm(True, Unit.MM)  # type: ignore[arg-type]


def test_validation_invariants_and_safe_paths(tmp_path: Path) -> None:
    assert require_finite(0) == 0.0
    assert require_positive(1.5, "w") == 1.5
    assert require_non_negative(0.0, "d") == 0.0
    assert require_non_empty_str("R1", "des") == "R1"
    generated = require_uuid()
    assert len(generated) == 32
    assert require_uuid("abc_123-XYZ") == "abc_123-XYZ"

    for bad_num in [float("nan"), float("inf"), float("-inf"), True, False, "1.0"]:
        with pytest.raises(ValidationError):
            require_finite(bad_num, "x")  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        require_positive(0.0, "width")
    with pytest.raises(ValidationError):
        require_positive(-1.0, "width")
    with pytest.raises(ValidationError):
        require_non_negative(-0.001, "drill")
    with pytest.raises(ValidationError):
        require_non_empty_str("   ", "name")
    with pytest.raises(ValidationError):
        require_uuid("bad id with spaces")

    safe = resolve_safe_path(tmp_path, "sub/file.txt")
    assert safe == (tmp_path / "sub/file.txt").resolve()

    with pytest.raises(SecurityError):
        resolve_safe_path(tmp_path, "../outside.txt")
    with pytest.raises(SecurityError):
        resolve_safe_path(tmp_path, "sub/../../outside.txt")
    with pytest.raises(SecurityError):
        resolve_safe_path(tmp_path, "bad\x00file.txt")


def test_point_bbox_and_validation() -> None:
    p = Point2D(x=1.0, y=2.0)
    assert p.to_tuple() == (1.0, 2.0)

    with pytest.raises(ValidationError):
        Point2D(x=math.nan, y=0.0)
    with pytest.raises(ValidationError):
        Point2D(x=True, y=0.0)  # type: ignore[arg-type]

    box = BBox(min_x=0.0, min_y=0.0, max_x=10.0, max_y=5.0)
    assert box.width == pytest.approx(10.0)
    assert box.height == pytest.approx(5.0)
    assert box.center == Point2D(x=5.0, y=2.5)
    assert box.contains(Point2D(x=10.0, y=5.0))
    assert not box.contains(Point2D(x=10.5, y=5.0))
    assert box.intersects(BBox(min_x=9.0, min_y=4.0, max_x=12.0, max_y=6.0))
    assert not box.intersects(BBox(min_x=11.0, min_y=0.0, max_x=12.0, max_y=5.0))
    assert box.expand(1.0) == BBox(min_x=-1.0, min_y=-1.0, max_x=11.0, max_y=6.0)

    with pytest.raises(ValidationError):
        BBox(min_x=10.0, min_y=0.0, max_x=5.0, max_y=5.0)


def test_geometry_distances_intersections_and_polygons() -> None:
    a = Point2D(x=0.0, y=0.0)
    b = Point2D(x=10.0, y=0.0)
    assert distance_point_to_point(a, b) == pytest.approx(10.0)
    assert distance_point_to_segment(Point2D(x=5.0, y=3.0), a, b) == pytest.approx(3.0)
    assert distance_point_to_segment(Point2D(x=13.0, y=4.0), a, b) == pytest.approx(5.0)
    assert distance_point_to_segment(Point2D(x=3.0, y=4.0), a, a) == pytest.approx(5.0)
    assert point_on_segment(Point2D(x=4.0, y=0.0), a, b)
    assert not point_on_segment(Point2D(x=4.0, y=0.1), a, b)

    assert segments_intersect(
        Point2D(x=0.0, y=0.0),
        Point2D(x=10.0, y=10.0),
        Point2D(x=0.0, y=10.0),
        Point2D(x=10.0, y=0.0),
    )
    assert not segments_intersect(
        Point2D(x=0.0, y=0.0),
        Point2D(x=10.0, y=0.0),
        Point2D(x=0.0, y=2.0),
        Point2D(x=10.0, y=2.0),
    )
    assert distance_segment_to_segment(
        Point2D(x=0.0, y=0.0),
        Point2D(x=10.0, y=0.0),
        Point2D(x=0.0, y=2.5),
        Point2D(x=10.0, y=2.5),
    ) == pytest.approx(2.5)

    rect = [
        Point2D(x=0.0, y=0.0),
        Point2D(x=10.0, y=0.0),
        Point2D(x=10.0, y=5.0),
        Point2D(x=0.0, y=5.0),
    ]
    assert point_in_polygon(Point2D(x=5.0, y=2.5), rect)
    assert point_in_polygon(Point2D(x=0.0, y=2.5), rect)
    assert not point_in_polygon(Point2D(x=12.0, y=2.5), rect)
    assert distance_point_to_polygon(Point2D(x=5.0, y=2.5), rect) == pytest.approx(0.0)
    assert distance_point_to_polygon(Point2D(x=13.0, y=4.0), rect) == pytest.approx(3.0)
    assert polygon_area(rect) == pytest.approx(50.0)
    assert polygon_is_simple(rect)
    assert not is_closed_polygon(rect)

    closed_rect = [*rect, Point2D(x=0.0, y=0.0)]
    assert is_closed_polygon(closed_rect)
    assert polygon_is_simple(closed_rect)

    bowtie = [
        Point2D(x=0.0, y=0.0),
        Point2D(x=10.0, y=10.0),
        Point2D(x=10.0, y=0.0),
        Point2D(x=0.0, y=10.0),
    ]
    assert not polygon_is_simple(bowtie)

    collinear = [
        Point2D(x=0.0, y=0.0),
        Point2D(x=5.0, y=0.0),
        Point2D(x=10.0, y=0.0),
    ]
    assert not polygon_is_simple(collinear)


def test_rotate_and_arc_to_polyline() -> None:
    origin = Point2D(x=0.0, y=0.0)
    p = Point2D(x=2.0, y=1.0)
    r90 = rotate_point(p, origin, 90.0, mirrored=False)
    assert r90.x == pytest.approx(-1.0)
    assert r90.y == pytest.approx(2.0)

    mirrored_r90 = rotate_point(p, origin, 90.0, mirrored=True)
    # Mirrored across vertical axis -> (-2, 1), then rotated 90 CCW -> (-1, -2)
    assert mirrored_r90.x == pytest.approx(-1.0)
    assert mirrored_r90.y == pytest.approx(-2.0)

    arc = arc_to_polyline(Point2D(x=0.0, y=0.0), radius=5.0, start_deg=0.0, end_deg=90.0, segments=4)
    assert len(arc) == 5
    assert arc[0].x == pytest.approx(5.0)
    assert arc[0].y == pytest.approx(0.0)
    assert arc[-1].x == pytest.approx(0.0)
    assert arc[-1].y == pytest.approx(5.0)

    with pytest.raises(ValidationError):
        arc_to_polyline(origin, radius=0.0, start_deg=0.0, end_deg=90.0)
    with pytest.raises(ValidationError):
        arc_to_polyline(origin, radius=5.0, start_deg=0.0, end_deg=90.0, segments=1)
