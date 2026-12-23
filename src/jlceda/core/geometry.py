"""2D computational geometry primitives and algorithms (canonical mm coordinates)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationInfo, field_validator, model_validator

from jlceda.core.errors import ValidationError
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import require_finite, require_non_negative, require_positive


def _reject_bool_and_non_finite_before(value: Any, info: ValidationInfo) -> Any:
    if isinstance(value, bool):
        raise ValidationError(
            f"{info.field_name} must be a finite numeric value, got bool",
            details={"field": info.field_name},
        )
    if isinstance(value, (int, float)) and not math.isfinite(float(value)):
        raise ValidationError(
            f"{info.field_name} must be finite, got {value!r}",
            details={"field": info.field_name},
        )
    return value


def _check_finite_after(value: float, info: ValidationInfo) -> float:
    if not math.isfinite(value):
        raise ValidationError(
            f"{info.field_name} must be finite, got {value!r}",
            details={"field": info.field_name},
        )
    return float(value)


class Point2D(JlcBaseModel):
    """2D Cartesian point in millimeters."""

    x: float
    y: float

    @field_validator("x", "y", mode="before")
    @classmethod
    def _validate_numeric_before(cls, value: Any, info: ValidationInfo) -> Any:
        return _reject_bool_and_non_finite_before(value, info)

    @field_validator("x", "y", mode="after")
    @classmethod
    def _validate_finite_after(cls, value: float, info: ValidationInfo) -> float:
        return _check_finite_after(value, info)

    def to_tuple(self) -> tuple[float, float]:
        """Return coordinates as an (x, y) tuple."""
        return (self.x, self.y)


class BBox(JlcBaseModel):
    """Axis-aligned 2D bounding box in millimeters."""

    min_x: float
    min_y: float
    max_x: float
    max_y: float

    @field_validator("min_x", "min_y", "max_x", "max_y", mode="before")
    @classmethod
    def _validate_numeric_before(cls, value: Any, info: ValidationInfo) -> Any:
        return _reject_bool_and_non_finite_before(value, info)

    @field_validator("min_x", "min_y", "max_x", "max_y", mode="after")
    @classmethod
    def _validate_finite_after(cls, value: float, info: ValidationInfo) -> float:
        return _check_finite_after(value, info)

    @model_validator(mode="after")
    def _validate_bounds(self) -> BBox:
        if self.min_x > self.max_x or self.min_y > self.max_y:
            raise ValidationError(
                f"Invalid bounding box: ({self.min_x}, {self.min_y}) to ({self.max_x}, {self.max_y})",
                details={
                    "min_x": self.min_x,
                    "min_y": self.min_y,
                    "max_x": self.max_x,
                    "max_y": self.max_y,
                },
            )
        return self

    @property
    def width(self) -> float:
        """Width along X axis in mm."""
        return self.max_x - self.min_x

    @property
    def height(self) -> float:
        """Height along Y axis in mm."""
        return self.max_y - self.min_y

    @property
    def center(self) -> Point2D:
        """Center point of the bounding box."""
        return Point2D(
            x=(self.min_x + self.max_x) * 0.5,
            y=(self.min_y + self.max_y) * 0.5,
        )

    def contains(self, point: Point2D, tol: float = 0.0) -> bool:
        """Check whether a point falls inside or on the bounding box."""
        tolerance = require_non_negative(tol, "tol")
        return (
            self.min_x - tolerance <= point.x <= self.max_x + tolerance
            and self.min_y - tolerance <= point.y <= self.max_y + tolerance
        )

    def intersects(self, other: BBox, tol: float = 0.0) -> bool:
        """Check whether two bounding boxes overlap within tolerance."""
        tolerance = require_non_negative(tol, "tol")
        return not (
            self.max_x + tolerance < other.min_x
            or other.max_x + tolerance < self.min_x
            or self.max_y + tolerance < other.min_y
            or other.max_y + tolerance < self.min_y
        )

    def expand(self, margin: float) -> BBox:
        """Return a new BBox expanded outward by margin on all sides."""
        m = require_non_negative(margin, "margin")
        return BBox(
            min_x=self.min_x - m,
            min_y=self.min_y - m,
            max_x=self.max_x + m,
            max_y=self.max_y + m,
        )


def distance_point_to_point(p1: Point2D, p2: Point2D) -> float:
    """Euclidean distance between two points."""
    return math.hypot(p2.x - p1.x, p2.y - p1.y)


def distance_point_to_segment(p: Point2D, a: Point2D, b: Point2D) -> float:
    """Shortest Euclidean distance from point p to segment ab."""
    dx = b.x - a.x
    dy = b.y - a.y
    len_sq = dx * dx + dy * dy
    if len_sq == 0.0:
        return math.hypot(p.x - a.x, p.y - a.y)
    t = ((p.x - a.x) * dx + (p.y - a.y) * dy) / len_sq
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    proj_x = a.x + t * dx
    proj_y = a.y + t * dy
    return math.hypot(p.x - proj_x, p.y - proj_y)


def point_on_segment(p: Point2D, a: Point2D, b: Point2D, tol: float = 1e-6) -> bool:
    """Check whether point p lies on segment ab within tolerance."""
    tolerance = require_non_negative(tol, "tol")
    return distance_point_to_segment(p, a, b) <= tolerance


def _cross(o: Point2D, a: Point2D, b: Point2D) -> float:
    return (a.x - o.x) * (b.y - o.y) - (a.y - o.y) * (b.x - o.x)


def segments_intersect(
    a1: Point2D,
    a2: Point2D,
    b1: Point2D,
    b2: Point2D,
    tol: float = 1e-9,
) -> bool:
    """Check whether closed segments a1-a2 and b1-b2 intersect within tolerance."""
    tolerance = require_non_negative(tol, "tol")
    if (
        max(a1.x, a2.x) + tolerance < min(b1.x, b2.x)
        or max(b1.x, b2.x) + tolerance < min(a1.x, a2.x)
        or max(a1.y, a2.y) + tolerance < min(b1.y, b2.y)
        or max(b1.y, b2.y) + tolerance < min(a1.y, a2.y)
    ):
        return False

    if (
        distance_point_to_segment(a1, b1, b2) <= tolerance
        or distance_point_to_segment(a2, b1, b2) <= tolerance
        or distance_point_to_segment(b1, a1, a2) <= tolerance
        or distance_point_to_segment(b2, a1, a2) <= tolerance
    ):
        return True

    c1 = _cross(a1, a2, b1)
    c2 = _cross(a1, a2, b2)
    c3 = _cross(b1, b2, a1)
    c4 = _cross(b1, b2, a2)
    return (c1 * c2 < 0.0) and (c3 * c4 < 0.0)


def distance_segment_to_segment(
    a1: Point2D,
    a2: Point2D,
    b1: Point2D,
    b2: Point2D,
) -> float:
    """Shortest Euclidean distance between two line segments."""
    if segments_intersect(a1, a2, b1, b2):
        return 0.0
    return min(
        distance_point_to_segment(a1, b1, b2),
        distance_point_to_segment(a2, b1, b2),
        distance_point_to_segment(b1, a1, a2),
        distance_point_to_segment(b2, a1, a2),
    )


def point_in_polygon(
    p: Point2D,
    vertices: Sequence[Point2D],
    tol: float = 1e-6,
) -> bool:
    """Determine if point p is inside or on the boundary of a polygon."""
    tolerance = require_non_negative(tol, "tol")
    n = len(vertices)
    if n < 3:
        return False

    for i in range(n):
        a = vertices[i]
        b = vertices[(i + 1) % n]
        if distance_point_to_segment(p, a, b) <= tolerance:
            return True

    inside = False
    for i in range(n):
        a = vertices[i]
        b = vertices[(i + 1) % n]
        if (a.y > p.y) != (b.y > p.y):
            x_intersect = a.x + (p.y - a.y) * (b.x - a.x) / (b.y - a.y)
            if p.x < x_intersect:
                inside = not inside
    return inside


def distance_point_to_polygon(p: Point2D, vertices: Sequence[Point2D]) -> float:
    """Shortest distance from point p to a polygon (0.0 if inside or on boundary)."""
    n = len(vertices)
    if n == 0:
        raise ValidationError("Polygon must contain at least one vertex")
    if n == 1:
        return distance_point_to_point(p, vertices[0])
    if n == 2:
        return distance_point_to_segment(p, vertices[0], vertices[1])
    if point_in_polygon(p, vertices):
        return 0.0
    return min(
        distance_point_to_segment(p, vertices[i], vertices[(i + 1) % n])
        for i in range(n)
    )


def polygon_area(vertices: Sequence[Point2D]) -> float:
    """Unsigned area of a polygon via the shoelace formula."""
    n = len(vertices)
    if n < 3:
        return 0.0
    signed_twice = 0.0
    for i in range(n):
        a = vertices[i]
        b = vertices[(i + 1) % n]
        signed_twice += a.x * b.y - b.x * a.y
    return 0.5 * abs(signed_twice)


def is_closed_polygon(points: Sequence[Point2D], tol: float = 1e-4) -> bool:
    """Check whether a point sequence forms a closed ring (first == last within tol, >= 4 pts)."""
    tolerance = require_non_negative(tol, "tol")
    if len(points) < 4:
        return False
    return distance_point_to_point(points[0], points[-1]) <= tolerance


def polygon_is_simple(vertices: Sequence[Point2D]) -> bool:
    """Verify polygon has >= 3 distinct vertices, non-zero area, and no self-intersections."""
    if len(vertices) < 3:
        return False

    ring: list[Point2D] = []
    for pt in vertices:
        if not ring or distance_point_to_point(ring[-1], pt) > 1e-9:
            ring.append(pt)
    if len(ring) >= 2 and distance_point_to_point(ring[0], ring[-1]) <= 1e-9:
        ring.pop()

    n = len(ring)
    if n < 3:
        return False

    for i in range(n):
        for j in range(i + 1, n):
            if distance_point_to_point(ring[i], ring[j]) <= 1e-9:
                return False

    if polygon_area(ring) <= 1e-9:
        return False

    for i in range(n):
        a1 = ring[i]
        a2 = ring[(i + 1) % n]
        a3 = ring[(i + 2) % n]
        if point_on_segment(a3, a1, a2, tol=1e-9) or point_on_segment(a1, a2, a3, tol=1e-9):
            return False

    for i in range(n):
        a1 = ring[i]
        a2 = ring[(i + 1) % n]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            b1 = ring[j]
            b2 = ring[(j + 1) % n]
            if segments_intersect(a1, a2, b1, b2, tol=1e-9):
                return False
    return True


def rotate_point(
    p: Point2D,
    origin: Point2D,
    angle_deg: float,
    mirrored: bool = False,
) -> Point2D:
    """Mirror across vertical axis through origin (if mirrored) then rotate CCW by angle_deg."""
    angle = require_finite(angle_deg, "angle_deg")
    dx = p.x - origin.x
    dy = p.y - origin.y
    if mirrored:
        dx = -dx
    theta = math.radians(angle)
    cos_t = math.cos(theta)
    sin_t = math.sin(theta)
    rx = dx * cos_t - dy * sin_t
    ry = dx * sin_t + dy * cos_t
    return Point2D(x=origin.x + rx, y=origin.y + ry)


def arc_to_polyline(
    center: Point2D,
    radius: float,
    start_deg: float,
    end_deg: float,
    segments: int = 32,
) -> list[Point2D]:
    """Sample a circular arc into (segments + 1) polyline points."""
    r = require_positive(radius, "radius")
    s_deg = require_finite(start_deg, "start_deg")
    e_deg = require_finite(end_deg, "end_deg")
    if isinstance(segments, bool) or not isinstance(segments, int) or segments < 2:
        raise ValidationError(
            f"segments must be an integer >= 2, got {segments!r}",
            details={"field": "segments"},
        )
    sweep = e_deg - s_deg
    if abs(sweep) > 360.0:
        sweep = math.copysign(360.0, sweep)
    points: list[Point2D] = []
    for i in range(segments + 1):
        angle = math.radians(s_deg + sweep * (i / segments))
        points.append(
            Point2D(
                x=center.x + r * math.cos(angle),
                y=center.y + r * math.sin(angle),
            )
        )
    return points
