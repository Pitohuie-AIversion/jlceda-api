"""Shared models, unit conversions, and geometry utilities for native EasyEDA Pro archives."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Sequence
from enum import Enum
from typing import Any

from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.errors import ValidationError
from jlceda.core.geometry import (
    Point2D,
    arc_to_polyline,
    distance_point_to_point,
    point_on_segment,
    polygon_area,
    polygon_is_simple,
    rotate_point,
)
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import (
    require_finite,
    require_non_empty_str,
    require_non_negative,
    require_uuid,
)

SCH_NATIVE_TO_MM: float = 0.254
PCB_NATIVE_TO_MM: float = 0.0254
NATIVE_HOLE_LAYER_ID: int = 47

_UUID_FULL_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_NON_UUID_CHARS_RE = re.compile(r"[^A-Za-z0-9_-]+")


class ArchiveFormat(str, Enum):
    """Detected EasyEDA Pro or jlceda project container format."""

    JLCEDA_EPRO = "jlceda_epro"
    NATIVE_EPRO_V2 = "native_epro_v2"
    NATIVE_EPRO2 = "native_epro2"
    NATIVE_EPRJ2 = "native_eprj2"
    NATIVE_EPRJ3 = "native_eprj3"


class NativeConversionWarning(JlcBaseModel):
    """Structured diagnostic warning emitted during native import or export."""

    code: str
    message: str
    source: str = ""
    record_tag: str = ""
    record_id: str = ""

    @field_validator("code", "message")
    @classmethod
    def _validate_required_text(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value")


class NativeImportReport(JlcBaseModel):
    """Summary report produced when importing a native EasyEDA Pro project."""

    source_path: str
    source_format: ArchiveFormat
    project_name: str
    schematic_count: int = 0
    sheet_count: int = 0
    board_count: int = 0
    device_count: int = 0
    symbol_count: int = 0
    footprint_count: int = 0
    warnings: list[NativeConversionWarning] = Field(default_factory=list)

    @field_validator(
        "schematic_count",
        "sheet_count",
        "board_count",
        "device_count",
        "symbol_count",
        "footprint_count",
        mode="before",
    )
    @classmethod
    def _validate_non_negative_int(cls, value: Any, info: ValidationInfo) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValidationError(
                f"{info.field_name} must be an integer >= 0, got {value!r}",
                details={"field": info.field_name, "value": repr(value)},
            )
        return value


class NativeExportReport(JlcBaseModel):
    """Summary report produced when exporting a project to a native EasyEDA Pro archive."""

    output_path: str
    target_format: ArchiveFormat
    project_name: str
    entries_written: list[str] = Field(default_factory=list)
    warnings: list[NativeConversionWarning] = Field(default_factory=list)


def _normalize_zero(value: float) -> float:
    return 0.0 if value == 0.0 else value


def sch_to_mm(val: float) -> float:
    """Convert native EasyEDA Pro schematic units (10 mil) to millimeters."""
    return _normalize_zero(require_finite(val, "val") * SCH_NATIVE_TO_MM)


def mm_to_sch(val_mm: float) -> float:
    """Convert millimeters to native EasyEDA Pro schematic units (10 mil)."""
    return _normalize_zero(require_finite(val_mm, "val_mm") / SCH_NATIVE_TO_MM)


def sch_y_to_mm(val: float, *, y_down: bool = False) -> float:
    """Convert native schematic Y coordinate (10 mil) to canonical Y-up mm."""
    numeric = require_finite(val, "val")
    if y_down:
        return _normalize_zero(-numeric * SCH_NATIVE_TO_MM)
    return _normalize_zero(numeric * SCH_NATIVE_TO_MM)


def mm_to_sch_y(val_mm: float, *, y_down: bool = False) -> float:
    """Convert canonical Y-up mm to native schematic Y coordinate (10 mil)."""
    numeric = require_finite(val_mm, "val_mm")
    if y_down:
        return _normalize_zero(-numeric / SCH_NATIVE_TO_MM)
    return _normalize_zero(numeric / SCH_NATIVE_TO_MM)


def pcb_to_mm(val: float) -> float:
    """Convert native EasyEDA Pro PCB units (1 mil) to millimeters."""
    return _normalize_zero(require_finite(val, "val") * PCB_NATIVE_TO_MM)


def mm_to_pcb(val_mm: float) -> float:
    """Convert millimeters to native EasyEDA Pro PCB units (1 mil)."""
    return _normalize_zero(require_finite(val_mm, "val_mm") / PCB_NATIVE_TO_MM)


def sanitize_uuid(raw_id: str, prefix: str = "nat") -> str:
    """Return a deterministic jlceda-valid identifier matching [A-Za-z0-9_-]{1,128}."""
    if not isinstance(raw_id, str):
        raw_id = str(raw_id)
    if _UUID_FULL_RE.fullmatch(raw_id):
        return raw_id

    clean_prefix = _NON_UUID_CHARS_RE.sub("_", str(prefix)).strip("_") or "nat"
    clean_prefix = clean_prefix[:16]
    digest = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]
    slug = _NON_UUID_CHARS_RE.sub("_", raw_id).strip("_")
    max_slug_len = max(0, 128 - len(clean_prefix) - len(digest) - 2)
    if slug and max_slug_len > 0:
        candidate = f"{clean_prefix}_{slug[:max_slug_len]}_{digest}"
    else:
        candidate = f"{clean_prefix}_{digest}"
    return require_uuid(candidate[:128])


def clean_simple_polygon(
    points: Sequence[Point2D],
    tol: float = 1e-6,
) -> list[Point2D] | None:
    """Deduplicate consecutive/closing points, strip collinear vertices, and verify simplicity."""
    tolerance = require_non_negative(tol, "tol")
    eff_tol = max(tolerance, 1e-9)
    if len(points) < 3:
        return None

    ring: list[Point2D] = []
    for pt in points:
        p = pt if isinstance(pt, Point2D) else Point2D(x=float(pt.x), y=float(pt.y))
        if not ring or distance_point_to_point(ring[-1], p) > eff_tol:
            ring.append(p)
    while len(ring) >= 2 and distance_point_to_point(ring[0], ring[-1]) <= eff_tol:
        ring.pop()

    if len(ring) < 3:
        return None

    changed = True
    while changed and len(ring) >= 3:
        changed = False
        # Deduplicate adjacent vertices that may have collapsed after removals.
        deduped: list[Point2D] = []
        for pt in ring:
            if not deduped or distance_point_to_point(deduped[-1], pt) > eff_tol:
                deduped.append(pt)
        while len(deduped) >= 2 and distance_point_to_point(deduped[0], deduped[-1]) <= eff_tol:
            deduped.pop()
        if len(deduped) != len(ring):
            ring = deduped
            changed = True
            if len(ring) < 3:
                return None

        n = len(ring)
        for i in range(n):
            prev_pt = ring[(i - 1) % n]
            curr_pt = ring[i]
            next_pt = ring[(i + 1) % n]
            if (
                distance_point_to_point(prev_pt, next_pt) <= eff_tol
                or point_on_segment(curr_pt, prev_pt, next_pt, tol=eff_tol)
                or point_on_segment(next_pt, prev_pt, curr_pt, tol=eff_tol)
                or point_on_segment(prev_pt, curr_pt, next_pt, tol=eff_tol)
            ):
                ring.pop(i)
                changed = True
                break

    if len(ring) < 3:
        return None
    if polygon_area(ring) <= 1e-9:
        return None
    if not polygon_is_simple(ring):
        return None
    return ring


def arc_from_endpoints_and_sweep(
    p1: Point2D,
    p2: Point2D,
    sweep_deg: float,
) -> tuple[Point2D, float, float, float] | None:
    """Compute (center, radius, start_deg, end_deg) from endpoints and CCW sweep angle."""
    if isinstance(sweep_deg, bool) or not isinstance(sweep_deg, (int, float)):
        return None
    sweep = float(sweep_deg)
    if not math.isfinite(sweep):
        return None
    if abs(sweep) <= 1e-9 or abs(sweep) >= 360.0 - 1e-9:
        return None

    dx = p2.x - p1.x
    dy = p2.y - p1.y
    chord = math.hypot(dx, dy)
    if chord <= 1e-12:
        return None

    half_rad = math.radians(sweep) * 0.5
    sin_half = math.sin(half_rad)
    if abs(sin_half) <= 1e-12:
        return None

    radius = chord / (2.0 * abs(sin_half))
    if not math.isfinite(radius) or radius <= 1e-12:
        return None

    mid_x = 0.5 * (p1.x + p2.x)
    mid_y = 0.5 * (p1.y + p2.y)
    # Unit left-normal to p1 -> p2
    nx = -dy / chord
    ny = dx / chord
    signed_offset = 0.5 * chord * (math.cos(half_rad) / sin_half)
    cx = mid_x + signed_offset * nx
    cy = mid_y + signed_offset * ny
    if not (math.isfinite(cx) and math.isfinite(cy)):
        return None

    center = Point2D(x=_normalize_zero(cx), y=_normalize_zero(cy))
    start_deg = math.degrees(math.atan2(p1.y - center.y, p1.x - center.x))
    end_deg = start_deg + sweep
    return (center, radius, start_deg, end_deg)


def arc_from_three_points(
    p1: Point2D,
    p_mid: Point2D,
    p2: Point2D,
) -> tuple[Point2D, float, float, float] | None:
    """Compute (center, radius, start_deg, end_deg) passing from p1 through p_mid to p2."""
    ax, ay = p1.x, p1.y
    bx, by = p_mid.x, p_mid.y
    cx, cy = p2.x, p2.y
    denom = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if not math.isfinite(denom) or abs(denom) <= 1e-12:
        return None

    a_sq = ax * ax + ay * ay
    b_sq = bx * bx + by * by
    c_sq = cx * cx + cy * cy
    ux = (a_sq * (by - cy) + b_sq * (cy - ay) + c_sq * (ay - by)) / denom
    uy = (a_sq * (cx - bx) + b_sq * (ax - cx) + c_sq * (bx - ax)) / denom
    if not (math.isfinite(ux) and math.isfinite(uy)):
        return None

    radius = math.hypot(ax - ux, ay - uy)
    if not math.isfinite(radius) or radius <= 1e-12:
        return None

    center = Point2D(x=_normalize_zero(ux), y=_normalize_zero(uy))
    a1 = math.degrees(math.atan2(ay - uy, ax - ux))
    am = math.degrees(math.atan2(by - uy, bx - ux))
    a2 = math.degrees(math.atan2(cy - uy, cx - ux))

    ccw_m = (am - a1) % 360.0
    ccw_2 = (a2 - a1) % 360.0
    if ccw_2 <= 1e-9 or abs(ccw_m - ccw_2) <= 1e-9:
        return None

    sweep = ccw_2 if ccw_m < ccw_2 else ccw_2 - 360.0
    return (center, radius, a1, a1 + sweep)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _decode_rect_path(
    path: Sequence[Any],
    *,
    to_mm_fn: Callable[[float], float],
    arc_segments: int,
) -> tuple[list[Point2D], bool]:
    if len(path) < 5 or not all(_is_number(path[i]) for i in range(1, 5)):
        raise ValidationError(f"Malformed rectangle path: {path!r}")
    x = float(path[1])
    y = float(path[2])
    w = float(path[3])
    h = float(path[4])
    if abs(w) <= 1e-12 or abs(h) <= 1e-12:
        return ([], False)

    rot_deg = 0.0
    corner_r = 0.0
    if len(path) in (6, 7):
        if _is_number(path[5]):
            rot_deg = float(path[5])
        if len(path) == 7 and _is_number(path[6]):
            corner_r = abs(float(path[6]))
    elif len(path) >= 8:
        if _is_number(path[7]):
            rot_deg = float(path[7])
        if len(path) >= 9 and _is_number(path[8]):
            corner_r = abs(float(path[8]))

    # Native "R" has top-left (x, y) spanning [x, x+w] x [y-h, y].
    x0 = min(x, x + w)
    x1 = max(x, x + w)
    y0 = min(y, y - h)
    y1 = max(y, y - h)
    max_r = 0.5 * min(x1 - x0, y1 - y0)
    r = min(corner_r, max_r) if corner_r > 1e-9 else 0.0

    raw_pts: list[Point2D]
    if r > 1e-9:
        corner_steps = max(2, arc_segments // 4)
        corners = [
            (Point2D(x=x1 - r, y=y0 + r), 270.0, 360.0),
            (Point2D(x=x1 - r, y=y1 - r), 0.0, 90.0),
            (Point2D(x=x0 + r, y=y1 - r), 90.0, 180.0),
            (Point2D(x=x0 + r, y=y0 + r), 180.0, 270.0),
        ]
        raw_pts = []
        for center, s_deg, e_deg in corners:
            sampled = arc_to_polyline(center, r, s_deg, e_deg, segments=corner_steps)
            for pt in sampled:
                if not raw_pts or distance_point_to_point(raw_pts[-1], pt) > 1e-9:
                    raw_pts.append(pt)
    else:
        raw_pts = [
            Point2D(x=x, y=y),
            Point2D(x=x + w, y=y),
            Point2D(x=x + w, y=y - h),
            Point2D(x=x, y=y - h),
        ]

    if abs(rot_deg) > 1e-9:
        origin = Point2D(x=x, y=y)
        raw_pts = [rotate_point(pt, origin, rot_deg) for pt in raw_pts]

    pts_mm = [Point2D(x=to_mm_fn(pt.x), y=to_mm_fn(pt.y)) for pt in raw_pts]
    return (pts_mm, True)


def decode_v2_single_path(
    path: Any,
    *,
    to_mm_fn: Callable[[float], float] = pcb_to_mm,
    arc_segments: int = 16,
) -> tuple[list[Point2D], bool]:
    """Decode an EasyEDA Pro V2/V3 singlePath into (points_mm, is_closed)."""
    if isinstance(arc_segments, bool) or not isinstance(arc_segments, int) or arc_segments < 2:
        raise ValidationError(f"arc_segments must be an integer >= 2, got {arc_segments!r}")
    if not isinstance(path, (list, tuple)) or len(path) == 0:
        return ([], False)

    head = path[0]
    if head == "R":
        return _decode_rect_path(path, to_mm_fn=to_mm_fn, arc_segments=arc_segments)

    if head == "CIRCLE":
        if len(path) < 4 or not all(_is_number(path[i]) for i in range(1, 4)):
            raise ValidationError(f"Malformed CIRCLE path: {path!r}")
        cx = to_mm_fn(float(path[1]))
        cy = to_mm_fn(float(path[2]))
        r = abs(to_mm_fn(float(path[3])))
        if r <= 1e-12:
            return ([], False)
        steps = max(arc_segments, 4)
        pts = [
            Point2D(
                x=_normalize_zero(cx + r * math.cos(2.0 * math.pi * i / steps)),
                y=_normalize_zero(cy + r * math.sin(2.0 * math.pi * i / steps)),
            )
            for i in range(steps)
        ]
        return (pts, True)

    # Flat numeric vertex list [x0, y0, x1, y1, ...]
    if all(_is_number(item) for item in path):
        if len(path) < 2:
            return ([], False)
        pts = [
            Point2D(x=to_mm_fn(float(path[i])), y=to_mm_fn(float(path[i + 1])))
            for i in range(0, len(path) - 1, 2)
        ]
        is_closed = len(pts) >= 4 and distance_point_to_point(pts[0], pts[-1]) <= 1e-4
        return (pts, is_closed)

    # Command-driven path: [x0, y0, "L", x1, y1, ..., "ARC", sweep_deg, x2, y2, ...]
    if len(path) < 2 or not (_is_number(path[0]) and _is_number(path[1])):
        raise ValidationError(f"Unsupported or malformed singlePath header: {path!r}")

    pts: list[Point2D] = [Point2D(x=to_mm_fn(float(path[0])), y=to_mm_fn(float(path[1])))]
    explicit_closed = False
    idx = 2
    length = len(path)

    while idx < length:
        token = path[idx]
        if isinstance(token, str):
            cmd = token.upper()
            idx += 1
            if cmd == "L":
                while idx + 1 < length and _is_number(path[idx]) and _is_number(path[idx + 1]):
                    pts.append(Point2D(x=to_mm_fn(float(path[idx])), y=to_mm_fn(float(path[idx + 1]))))
                    idx += 2
            elif cmd in ("ARC", "CARC"):
                while (
                    idx + 2 < length
                    and _is_number(path[idx])
                    and _is_number(path[idx + 1])
                    and _is_number(path[idx + 2])
                ):
                    sweep_deg = float(path[idx])
                    end_pt = Point2D(x=to_mm_fn(float(path[idx + 1])), y=to_mm_fn(float(path[idx + 2])))
                    idx += 3
                    prev_pt = pts[-1]
                    arc_geom = arc_from_endpoints_and_sweep(prev_pt, end_pt, sweep_deg)
                    if arc_geom is None:
                        pts.append(end_pt)
                    else:
                        center, radius, start_deg, end_deg = arc_geom
                        sampled = arc_to_polyline(
                            center,
                            radius,
                            start_deg,
                            end_deg,
                            segments=arc_segments,
                        )
                        if len(sampled) >= 2:
                            sampled[-1] = end_pt
                            pts.extend(sampled[1:])
                        else:
                            pts.append(end_pt)
            elif cmd == "C":
                while (
                    idx + 5 < length
                    and all(_is_number(path[idx + k]) for k in range(6))
                ):
                    p0 = pts[-1]
                    c1 = Point2D(x=to_mm_fn(float(path[idx])), y=to_mm_fn(float(path[idx + 1])))
                    c2 = Point2D(x=to_mm_fn(float(path[idx + 2])), y=to_mm_fn(float(path[idx + 3])))
                    p3 = Point2D(x=to_mm_fn(float(path[idx + 4])), y=to_mm_fn(float(path[idx + 5])))
                    idx += 6
                    for step in range(1, arc_segments + 1):
                        t = step / arc_segments
                        u = 1.0 - t
                        bx = (
                            (u ** 3) * p0.x
                            + 3.0 * (u ** 2) * t * c1.x
                            + 3.0 * u * (t ** 2) * c2.x
                            + (t ** 3) * p3.x
                        )
                        by = (
                            (u ** 3) * p0.y
                            + 3.0 * (u ** 2) * t * c1.y
                            + 3.0 * u * (t ** 2) * c2.y
                            + (t ** 3) * p3.y
                        )
                        pts.append(Point2D(x=bx, y=by) if step < arc_segments else p3)
            elif cmd == "Z":
                explicit_closed = True
            else:
                raise ValidationError(f"Unsupported singlePath command token: {token!r}")
        elif _is_number(token) and idx + 1 < length and _is_number(path[idx + 1]):
            pts.append(Point2D(x=to_mm_fn(float(token)), y=to_mm_fn(float(path[idx + 1]))))
            idx += 2
        else:
            raise ValidationError(f"Malformed singlePath element at index {idx}: {token!r}")

    is_closed = explicit_closed or (
        len(pts) >= 4 and distance_point_to_point(pts[0], pts[-1]) <= 1e-4
    )
    return (pts, is_closed)


def encode_v2_polyline_path(
    points: Sequence[Point2D],
    *,
    from_mm_fn: Callable[[float], float] = mm_to_pcb,
    closed: bool = True,
) -> list[Any]:
    """Encode a sequence of Point2D (mm) into an EasyEDA Pro V2 polyline singlePath."""
    if not points:
        return []
    coords = [
        (
            _normalize_zero(round(from_mm_fn(pt.x), 6)),
            _normalize_zero(round(from_mm_fn(pt.y), 6)),
        )
        for pt in points
    ]
    if len(coords) == 1:
        return [coords[0][0], coords[0][1]]

    encoded: list[Any] = [coords[0][0], coords[0][1], "L"]
    for x_val, y_val in coords[1:]:
        encoded.extend((x_val, y_val))
    if closed and (
        abs(coords[-1][0] - coords[0][0]) > 1e-6
        or abs(coords[-1][1] - coords[0][1]) > 1e-6
    ):
        encoded.extend((coords[0][0], coords[0][1]))
    return encoded
