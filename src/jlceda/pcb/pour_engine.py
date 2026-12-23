"""True 2D polygon boolean copper pour clipping, island removal, and thermal relief engine.

Pure-Python planar arrangement / half-edge face extraction engine supporting:
- Exact 2D polygon difference (subject \\ union(clips)) and intersection (subject & clip)
  for convex and concave polygons, producing CCW outer contours and CW interior holes.
- Primitive expansion for pads (round/rect/oval/rotated), tracks, arcs, vias, holes,
  NPTH pads, and KEEPOUT/CUTOUT regions.
- Dead-copper / isolated island detection and removal anchored to same-net copper on
  the pour's active layer (including MULTI_LAYER THT pads and spanning vias).
- Collision-aware thermal relief spoke generation checking foreign copper, holes,
  keepouts, and target kept-face containment.
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Sequence
from typing import Any

from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.errors import ValidationError
from jlceda.core.geometry import (
    Point2D,
    arc_to_polyline,
    distance_point_to_point,
    distance_point_to_segment,
    distance_segment_to_segment,
    is_closed_polygon,
    polygon_area,
    rotate_point,
    segments_intersect,
)
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import (
    require_finite,
    require_non_empty_str,
    require_non_negative,
    require_positive,
)
from jlceda.lib.models import PadShape, PadType
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.primitives import (
    PCB_PrimitiveArc,
    PCB_PrimitiveComponent,
    PCB_PrimitiveHole,
    PCB_PrimitiveLine,
    PCB_PrimitivePad,
    PCB_PrimitivePour,
    PCB_PrimitiveRegion,
    PCB_PrimitiveVia,
    _rot_rect_vertices,
    distance_between_shapes,
    pad_to_shape,
)

__all__ = [
    "CopperFace",
    "ThermalSpoke",
    "PourClipResult",
    "polygon_difference",
    "polygon_intersection",
    "expand_primitive_to_polygon",
    "clip_pour",
]

_Pt = tuple[float, float]
_CONNECTIVITY_TOL_MM = 1e-3
_SPOKE_CLEARANCE_TOL_MM = 1e-4
_SPOKE_OVERSHOOT_MM = 0.05


# ---------------------------------------------------------------------------
# Strict DTO Models
# ---------------------------------------------------------------------------


class CopperFace(JlcBaseModel):
    """Single clipped copper pour face with CCW outer contour and CW interior holes."""

    outer: list[Point2D]
    holes: list[list[Point2D]] = Field(default_factory=list)
    area_mm2: float
    connected_to_net: bool
    anchor_uuids: list[str] = Field(default_factory=list)
    removed_as_island: bool = False

    @field_validator("area_mm2", mode="before")
    @classmethod
    def _validate_area(cls, value: Any) -> float:
        return require_non_negative(value, "area_mm2")


class ThermalSpoke(JlcBaseModel):
    """Single thermal relief spoke radiating from a same-net pad into pour copper."""

    pad_uuid: str
    start: Point2D
    end: Point2D
    width_mm: float
    angle_deg: float
    kept: bool
    blocked_reason: str = ""

    @field_validator("pad_uuid")
    @classmethod
    def _validate_pad_uuid(cls, value: str) -> str:
        return require_non_empty_str(value, "pad_uuid")

    @field_validator("width_mm", mode="before")
    @classmethod
    def _validate_width(cls, value: Any) -> float:
        return require_positive(value, "width_mm")

    @field_validator("angle_deg", mode="before")
    @classmethod
    def _validate_angle(cls, value: Any) -> float:
        return require_finite(value, "angle_deg")


class PourClipResult(JlcBaseModel):
    """Complete result of clipping a copper pour against outline, obstacles, and thermals."""

    pour_uuid: str
    net_name: str
    layer: int
    kept_faces: list[CopperFace] = Field(default_factory=list)
    removed_islands: list[CopperFace] = Field(default_factory=list)
    thermal_spokes: list[ThermalSpoke] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @field_validator("pour_uuid", "net_name")
    @classmethod
    def _validate_strings(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value")

    @field_validator("layer", mode="before")
    @classmethod
    def _validate_layer(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError(
                f"layer must be an integer, got {type(value).__name__}",
                details={"field": "layer"},
            )
        return int(value)


# ---------------------------------------------------------------------------
# Fast Tuple-Based 2D Geometry Utilities
# ---------------------------------------------------------------------------


def _pts_from_point2d(points: Sequence[Point2D]) -> list[_Pt]:
    return [(float(p.x), float(p.y)) for p in points]


def _pts_to_point2d(points: Sequence[_Pt]) -> list[Point2D]:
    return [Point2D(x=x, y=y) for x, y in points]


def _signed_area(ring: Sequence[_Pt]) -> float:
    n = len(ring)
    if n < 3:
        return 0.0
    total = 0.0
    x1, y1 = ring[-1]
    for x2, y2 in ring:
        total += x1 * y2 - x2 * y1
        x1, y1 = x2, y2
    return 0.5 * total


def _ring_bbox(ring: Sequence[_Pt]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    return (min(xs), min(ys), max(xs), max(ys))


def _bboxes_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    tol: float,
) -> bool:
    return not (
        a[2] + tol < b[0]
        or b[2] + tol < a[0]
        or a[3] + tol < b[1]
        or b[3] + tol < a[1]
    )


def _dist_pt_pt(a: _Pt, b: _Pt) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _dist_pt_seg_with_t(p: _Pt, a: _Pt, b: _Pt) -> tuple[float, float]:
    dx = b[0] - a[0]
    dy = b[1] - a[1]
    len_sq = dx * dx + dy * dy
    if len_sq <= 0.0:
        return math.hypot(p[0] - a[0], p[1] - a[1]), 0.0
    t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / len_sq
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    qx = a[0] + t * dx
    qy = a[1] + t * dy
    return math.hypot(p[0] - qx, p[1] - qy), t


def _point_in_ring_strict(px: float, py: float, ring: Sequence[_Pt]) -> bool:
    """Strict even-odd ray-casting containment test along +X ray."""
    n = len(ring)
    if n < 3:
        return False
    inside = False
    x1, y1 = ring[-1]
    for x2, y2 in ring:
        if (y1 > py) != (y2 > py):
            x_int = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px < x_int:
                inside = not inside
        x1, y1 = x2, y2
    return inside


def _point_on_ring_boundary(p: _Pt, ring: Sequence[_Pt], tol: float) -> bool:
    n = len(ring)
    if n < 2:
        return False
    a = ring[-1]
    for b in ring:
        d, _ = _dist_pt_seg_with_t(p, a, b)
        if d <= tol:
            return True
        a = b
    return False


def _clean_ring(ring: Sequence[_Pt], eps: float) -> list[_Pt]:
    """Remove duplicate consecutive vertices, zero-width spikes, and collinear mid-vertices."""
    pts: list[_Pt] = []
    for p in ring:
        if not pts or _dist_pt_pt(pts[-1], p) > eps:
            pts.append(p)
    while len(pts) >= 2 and _dist_pt_pt(pts[0], pts[-1]) <= eps:
        pts.pop()
    if len(pts) < 3:
        return []

    changed = True
    while changed and len(pts) >= 3:
        changed = False
        n = len(pts)
        next_pts: list[_Pt] = []
        i = 0
        while i < n:
            a = next_pts[-1] if next_pts else pts[n - 1]
            b = pts[i]
            c = next_pts[0] if (i == n - 1 and next_pts) else pts[(i + 1) % n]
            if _dist_pt_pt(a, b) <= eps:
                changed = True
                i += 1
                continue
            ac_len = _dist_pt_pt(a, c)
            if ac_len <= eps:
                # Zero-width spike a -> b -> c where c == a
                changed = True
                i += 1
                continue
            cross = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
            perp = abs(cross) / ac_len
            if perp <= eps:
                # Either collinear mid-edge vertex or collinear backtrack spike
                changed = True
                i += 1
                continue
            next_pts.append(b)
            i += 1
        pts = next_pts
        while len(pts) >= 2 and _dist_pt_pt(pts[0], pts[-1]) <= eps:
            pts.pop()
            changed = True

    if len(pts) < 3 or abs(_signed_area(pts)) <= eps * eps:
        return []
    return pts


def _canonicalize_ring(ring: list[_Pt], want_ccw: bool) -> list[_Pt]:
    """Orient ring CCW (want_ccw=True) or CW (want_ccw=False) with canonical start vertex."""
    area = _signed_area(ring)
    ordered = list(ring)
    if want_ccw and area < 0.0:
        ordered.reverse()
    elif (not want_ccw) and area > 0.0:
        ordered.reverse()
    best_idx = min(range(len(ordered)), key=lambda idx: (ordered[idx][0], ordered[idx][1]))
    return ordered[best_idx:] + ordered[:best_idx]


def _interior_point_of_polygon(
    outer: Sequence[_Pt],
    holes: Sequence[Sequence[_Pt]] = (),
    eps: float = 1e-6,
) -> _Pt | None:
    """Find a guaranteed strictly-interior point of (outer \\ union(holes)) via scanlines."""
    all_rings: list[Sequence[_Pt]] = [outer, *holes]
    ys_raw = sorted({p[1] for ring in all_rings for p in ring})
    if len(ys_raw) < 2:
        return None

    # Deduplicate Y levels closer than 1e-12
    ys: list[float] = [ys_raw[0]]
    for y in ys_raw[1:]:
        if y - ys[-1] > 1e-12:
            ys.append(y)
    if len(ys) < 2:
        return None

    # Sort horizontal slabs by descending height so wide interiors are tried first
    slabs = [(ys[i + 1] - ys[i], 0.5 * (ys[i] + ys[i + 1])) for i in range(len(ys) - 1)]
    slabs.sort(key=lambda item: item[0], reverse=True)

    best_pt: _Pt | None = None
    best_score = -1.0
    boundary_tol = min(eps * 0.25, 1e-9)

    for slab_h, y_mid in slabs:
        if best_pt is not None and slab_h <= best_score:
            break
        xs: list[float] = []
        for ring in all_rings:
            n = len(ring)
            if n < 2:
                continue
            x1, y1 = ring[-1]
            for x2, y2 in ring:
                if (y1 > y_mid) != (y2 > y_mid):
                    x_int = x1 + (y_mid - y1) * (x2 - x1) / (y2 - y1)
                    xs.append(x_int)
                x1, y1 = x2, y2
        if len(xs) < 2:
            continue
        xs.sort()
        for i in range(len(xs) - 1):
            dx = xs[i + 1] - xs[i]
            if dx <= 1e-12:
                continue
            score = min(slab_h, dx)
            if score <= best_score:
                continue
            cand = (0.5 * (xs[i] + xs[i + 1]), y_mid)
            if not _point_in_ring_strict(cand[0], cand[1], outer):
                continue
            if _point_on_ring_boundary(cand, outer, boundary_tol):
                continue
            in_hole = False
            for h in holes:
                if _point_in_ring_strict(cand[0], cand[1], h) or _point_on_ring_boundary(
                    cand, h, boundary_tol
                ):
                    in_hole = True
                    break
            if not in_hole:
                best_pt = cand
                best_score = score

    return best_pt


# ---------------------------------------------------------------------------
# Planar Arrangement & Half-Edge Boolean Engine
# ---------------------------------------------------------------------------


class _SpatialVertexPool:
    """Clusters 2D points within snap tolerance into canonical vertex indices."""

    def __init__(self, snap_tol: float) -> None:
        self._tol = max(snap_tol, 1e-12)
        self._inv_cell = 1.0 / self._tol
        self._grid: dict[tuple[int, int], list[int]] = {}
        self.coords: list[_Pt] = []

    def get_or_add(self, pt: _Pt) -> int:
        px, py = pt
        cx = math.floor(px * self._inv_cell)
        cy = math.floor(py * self._inv_cell)
        best_vid = -1
        best_d2 = self._tol * self._tol
        for gx in (cx - 1, cx, cx + 1):
            for gy in (cy - 1, cy, cy + 1):
                bucket = self._grid.get((gx, gy))
                if not bucket:
                    continue
                for vid in bucket:
                    vx, vy = self.coords[vid]
                    dx = px - vx
                    dy = py - vy
                    d2 = dx * dx + dy * dy
                    if d2 <= best_d2:
                        best_d2 = d2
                        best_vid = vid
        if best_vid >= 0:
            return best_vid
        vid = len(self.coords)
        self.coords.append((px, py))
        self._grid.setdefault((cx, cy), []).append(vid)
        return vid


def _collect_segment_splits(
    raw_segments: list[tuple[_Pt, _Pt]],
    snap_tol: float,
) -> list[tuple[_Pt, _Pt]]:
    """Split all raw segments at every intersection and near-intersection (<= snap_tol)."""
    n_seg = len(raw_segments)
    if n_seg == 0:
        return []

    # Prepare segment metadata sorted by min_x for sweep-and-prune
    meta: list[tuple[float, float, float, float, float, float, float, float, float, int]] = []
    for idx, (a, b) in enumerate(raw_segments):
        ax, ay = a
        bx, by = b
        length = math.hypot(bx - ax, by - ay)
        if length <= snap_tol * 0.25:
            continue
        meta.append(
            (
                min(ax, bx),
                max(ax, bx),
                min(ay, by),
                max(ay, by),
                ax,
                ay,
                bx,
                by,
                length,
                idx,
            )
        )
    meta.sort(key=lambda item: item[0])
    m = len(meta)
    splits: list[list[float]] = [[0.0, 1.0] for _ in range(m)]

    for i in range(m):
        min_xi, max_xi, min_yi, max_yi, ax1, ay1, bx1, by1, len1, _ = meta[i]
        ux = bx1 - ax1
        uy = by1 - ay1
        dt1 = snap_tol / len1
        p_a1 = (ax1, ay1)
        p_b1 = (bx1, by1)

        for j in range(i + 1, m):
            min_xj, max_xj, min_yj, max_yj, ax2, ay2, bx2, by2, len2, _ = meta[j]
            if min_xj > max_xi + snap_tol:
                break
            if max_yj + snap_tol < min_yi or min_yj > max_yi + snap_tol:
                continue

            vx = bx2 - ax2
            vy = by2 - ay2
            wx = ax2 - ax1
            wy = ay2 - ay1
            denom = ux * vy - uy * vx
            dt2 = snap_tol / len2

            if abs(denom) > 1e-12 * len1 * len2:
                t = (wx * vy - wy * vx) / denom
                s = (wx * uy - wy * ux) / denom
                if -dt1 <= t <= 1.0 + dt1 and -dt2 <= s <= 1.0 + dt2:
                    tc = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
                    sc = 0.0 if s < 0.0 else (1.0 if s > 1.0 else s)
                    splits[i].append(tc)
                    splits[j].append(sc)

            # Check endpoint-to-segment proximity (handles collinear overlaps and T-junctions)
            p_a2 = (ax2, ay2)
            p_b2 = (bx2, by2)
            d, t_proj = _dist_pt_seg_with_t(p_a2, p_a1, p_b1)
            if d <= snap_tol:
                splits[i].append(t_proj)
            d, t_proj = _dist_pt_seg_with_t(p_b2, p_a1, p_b1)
            if d <= snap_tol:
                splits[i].append(t_proj)
            d, s_proj = _dist_pt_seg_with_t(p_a1, p_a2, p_b2)
            if d <= snap_tol:
                splits[j].append(s_proj)
            d, s_proj = _dist_pt_seg_with_t(p_b1, p_a2, p_b2)
            if d <= snap_tol:
                splits[j].append(s_proj)

    sub_segments: list[tuple[_Pt, _Pt]] = []
    for i in range(m):
        _, _, _, _, ax, ay, bx, by, length, _ = meta[i]
        ux = bx - ax
        uy = by - ay
        ts = sorted(splits[i])
        min_dt = (snap_tol * 0.25) / length
        prev_t = ts[0]
        prev_pt = (ax + prev_t * ux, ay + prev_t * uy)
        for t in ts[1:]:
            if t - prev_t <= min_dt:
                continue
            cur_pt = (ax + t * ux, ay + t * uy)
            sub_segments.append((prev_pt, cur_pt))
            prev_t = t
            prev_pt = cur_pt
    return sub_segments


def _build_planar_graph(
    polygons: Sequence[Sequence[_Pt]],
    eps: float,
) -> tuple[list[_Pt], set[tuple[int, int]]]:
    """Build a topologically clean planar straight-line graph (vertices, undirected edges)."""
    raw_segments: list[tuple[_Pt, _Pt]] = []
    for poly in polygons:
        n = len(poly)
        if n < 3:
            continue
        for i in range(n):
            a = poly[i]
            b = poly[(i + 1) % n]
            if _dist_pt_pt(a, b) > eps * 0.25:
                raw_segments.append((a, b))

    if not raw_segments:
        return [], set()

    snap_tol = eps
    sub_segments = _collect_segment_splits(raw_segments, snap_tol)

    # Iteratively snap vertices and resolve any cascading T-junctions/crossings
    pool = _SpatialVertexPool(snap_tol)
    edge_set: set[tuple[int, int]] = set()
    for a, b in sub_segments:
        u = pool.get_or_add(a)
        v = pool.get_or_add(b)
        if u != v:
            edge_set.add((u, v) if u < v else (v, u))

    coords = pool.coords
    for _ in range(3):
        # 1) Check if any canonical vertex lands within snap_tol of another edge's interior
        sorted_edges = sorted(edge_set)
        edge_splits: dict[tuple[int, int], list[tuple[float, int]]] = {}
        verts_by_x = sorted(range(len(coords)), key=lambda vid: coords[vid][0])
        vx_list = [coords[vid][0] for vid in verts_by_x]

        for u, v in sorted_edges:
            pu = coords[u]
            pv = coords[v]
            min_x = min(pu[0], pv[0]) - snap_tol
            max_x = max(pu[0], pv[0]) + snap_tol
            min_y = min(pu[1], pv[1]) - snap_tol
            max_y = max(pu[1], pv[1]) + snap_tol
            lo = bisect.bisect_left(vx_list, min_x)
            hi = bisect.bisect_right(vx_list, max_x)
            for pos in range(lo, hi):
                vid = verts_by_x[pos]
                if vid == u or vid == v:
                    continue
                p = coords[vid]
                if p[1] < min_y or p[1] > max_y:
                    continue
                d, t = _dist_pt_seg_with_t(p, pu, pv)
                if d <= snap_tol and 0.0 < t < 1.0:
                    edge_splits.setdefault((u, v), []).append((t, vid))

        # 2) Verify no two snapped edges still properly cross at an interior point
        edge_meta = []
        for u, v in sorted_edges:
            ax, ay = coords[u]
            bx, by = coords[v]
            edge_meta.append(
                (min(ax, bx), max(ax, bx), min(ay, by), max(ay, by), u, v, ax, ay, bx, by)
            )
        edge_meta.sort(key=lambda item: item[0])
        n_em = len(edge_meta)
        for i in range(n_em):
            min_xi, max_xi, min_yi, max_yi, u1, v1, ax1, ay1, bx1, by1 = edge_meta[i]
            ux = bx1 - ax1
            uy = by1 - ay1
            len1 = math.hypot(ux, uy)
            if len1 <= 0.0:
                continue
            for j in range(i + 1, n_em):
                min_xj, max_xj, min_yj, max_yj, u2, v2, ax2, ay2, bx2, by2 = edge_meta[j]
                if min_xj > max_xi + snap_tol:
                    break
                if max_yj + snap_tol < min_yi or min_yj > max_yi + snap_tol:
                    continue
                if u1 == u2 or u1 == v2 or v1 == u2 or v1 == v2:
                    continue
                vx = bx2 - ax2
                vy = by2 - ay2
                len2 = math.hypot(vx, vy)
                if len2 <= 0.0:
                    continue
                denom = ux * vy - uy * vx
                if abs(denom) <= 1e-12 * len1 * len2:
                    continue
                wx = ax2 - ax1
                wy = ay2 - ay1
                t = (wx * vy - wy * vx) / denom
                s = (wx * uy - wy * ux) / denom
                if 1e-9 < t < 1.0 - 1e-9 and 1e-9 < s < 1.0 - 1e-9:
                    ix = ax1 + t * ux
                    iy = ay1 + t * uy
                    new_vid = pool.get_or_add((ix, iy))
                    edge_splits.setdefault((u1, v1), []).append((t, new_vid))
                    edge_splits.setdefault((u2, v2), []).append((s, new_vid))

        if not edge_splits:
            break

        for edge_key, inserts in edge_splits.items():
            edge_set.discard(edge_key)
            u, v = edge_key
            inserts.sort(key=lambda item: item[0])
            chain = [u] + [vid for _, vid in inserts] + [v]
            for idx in range(len(chain) - 1):
                a_id = chain[idx]
                b_id = chain[idx + 1]
                if a_id != b_id:
                    edge_set.add((a_id, b_id) if a_id < b_id else (b_id, a_id))

    # Iteratively prune degree-1 dangling edges (cannot enclose area)
    adj: dict[int, set[int]] = {}
    for u, v in edge_set:
        adj.setdefault(u, set()).add(v)
        adj.setdefault(v, set()).add(u)

    queue = [vid for vid, nbrs in adj.items() if len(nbrs) <= 1]
    while queue:
        vid = queue.pop()
        nbrs = adj.get(vid)
        if not nbrs:
            continue
        if len(nbrs) <= 1:
            for nb in list(nbrs):
                adj[nb].discard(vid)
                edge_set.discard((vid, nb) if vid < nb else (nb, vid))
                if len(adj[nb]) <= 1:
                    queue.append(nb)
            nbrs.clear()

    return coords, edge_set


def _extract_elementary_faces(
    coords: list[_Pt],
    edge_set: set[tuple[int, int]],
    eps: float,
) -> list[tuple[list[tuple[int, int]], list[list[tuple[int, int]]], list[_Pt], list[list[_Pt]]]]:
    """Extract elementary faces (outer_ccw_halfedges, hole_cw_halfedges_list, outer_pts, holes_pts)."""
    if not edge_set:
        return []

    # Build CCW-sorted adjacency list
    adj_ccw: dict[int, list[int]] = {}
    for u, v in edge_set:
        adj_ccw.setdefault(u, []).append(v)
        adj_ccw.setdefault(v, []).append(u)

    for v, nbrs in adj_ccw.items():
        vx, vy = coords[v]
        nbrs.sort(key=lambda w: math.atan2(coords[w][1] - vy, coords[w][0] - vx))

    # Build connected components of vertices
    comp_id: dict[int, int] = {}
    cur_comp = 0
    for start_v in adj_ccw:
        if start_v in comp_id:
            continue
        stack = [start_v]
        comp_id[start_v] = cur_comp
        while stack:
            node = stack.pop()
            for nb in adj_ccw[node]:
                if nb not in comp_id:
                    comp_id[nb] = cur_comp
                    stack.append(nb)
        cur_comp += 1

    # Precompute index lookup for O(1) next-halfedge traversal
    nbr_index: dict[int, dict[int, int]] = {
        v: {w: idx for idx, w in enumerate(nbrs)} for v, nbrs in adj_ccw.items()
    }

    # Trace all minimal directed face cycles (interior on LEFT of each half-edge)
    visited: set[tuple[int, int]] = set()
    ccw_cycles: list[dict[str, Any]] = []
    cw_cycles: list[dict[str, Any]] = []

    for u, v in edge_set:
        for start_he in ((u, v), (v, u)):
            if start_he in visited:
                continue
            cycle_hes: list[tuple[int, int]] = []
            cur = start_he
            while cur not in visited:
                visited.add(cur)
                cycle_hes.append(cur)
                a, b = cur
                nbrs_b = adj_ccw[b]
                idx_back = nbr_index[b][a]
                nxt_v = nbrs_b[(idx_back - 1) % len(nbrs_b)]
                cur = (b, nxt_v)

            ring_pts = [coords[a] for a, _ in cycle_hes]
            area = _signed_area(ring_pts)
            if abs(area) <= eps * eps:
                continue
            entry = {
                "hes": cycle_hes,
                "pts": ring_pts,
                "area": area,
                "abs_area": abs(area),
                "bbox": _ring_bbox(ring_pts),
                "comp": comp_id[cycle_hes[0][0]],
                "holes_hes": [],
                "holes_pts": [],
            }
            if area > 0.0:
                ccw_cycles.append(entry)
            else:
                cw_cycles.append(entry)

    if not ccw_cycles:
        return []

    # Assign each component's CW outer boundary as an immediate hole of its smallest enclosing CCW cycle
    for cw in cw_cycles:
        sample_pt = cw["pts"][0]
        cw_area = cw["abs_area"]
        cw_comp = cw["comp"]
        best_parent: dict[str, Any] | None = None
        for ccw in ccw_cycles:
            if ccw["comp"] == cw_comp:
                continue
            if ccw["area"] <= cw_area + eps * eps:
                continue
            bx0, by0, bx1, by1 = ccw["bbox"]
            if (
                sample_pt[0] < bx0 - eps
                or sample_pt[0] > bx1 + eps
                or sample_pt[1] < by0 - eps
                or sample_pt[1] > by1 + eps
            ):
                continue
            if _point_in_ring_strict(sample_pt[0], sample_pt[1], ccw["pts"]):
                if best_parent is None or ccw["area"] < best_parent["area"]:
                    best_parent = ccw
        if best_parent is not None:
            best_parent["holes_hes"].append(cw["hes"])
            best_parent["holes_pts"].append(cw["pts"])

    return [
        (c["hes"], c["holes_hes"], c["pts"], c["holes_pts"])
        for c in ccw_cycles
    ]


def _split_pinched_cycle(vert_ids: list[int]) -> list[list[int]]:
    """Decompose a closed vertex cycle visiting any vertex more than once into simple cycles."""
    if len(vert_ids) < 3:
        return []
    result: list[list[int]] = []
    stack_work = [vert_ids]
    while stack_work:
        cyc = stack_work.pop()
        if len(cyc) < 3:
            continue
        seen: dict[int, int] = {}
        split_pair: tuple[int, int] | None = None
        for idx, vid in enumerate(cyc):
            if vid in seen:
                split_pair = (seen[vid], idx)
                break
            seen[vid] = idx
        if split_pair is None:
            result.append(cyc)
        else:
            i, j = split_pair
            sub1 = cyc[i:j]
            sub2 = cyc[:i] + cyc[j:]
            if len(sub1) >= 3:
                stack_work.append(sub1)
            if len(sub2) >= 3:
                stack_work.append(sub2)
    return result


def _reconstruct_faces_from_halfedges(
    coords: list[_Pt],
    surviving_hes: set[tuple[int, int]],
    eps: float,
) -> list[tuple[list[Point2D], list[list[Point2D]]]]:
    """Chain surviving boundary half-edges into simple CCW outer rings and CW hole rings."""
    if not surviving_hes:
        return []

    # Build outgoing adjacency and incident rays at every boundary vertex
    # For each vertex v, collect all incident rays:
    #   ("OUT", angle, w) for (v -> w) in surviving_hes
    #   ("IN",  angle, u) for (u -> v) in surviving_hes (ray pointing back to u)
    rays_by_v: dict[int, list[tuple[float, str, int]]] = {}
    for u, v in surviving_hes:
        ux, uy = coords[u]
        vx, vy = coords[v]
        rays_by_v.setdefault(u, []).append((math.atan2(vy - uy, vx - ux), "OUT", v))
        rays_by_v.setdefault(v, []).append((math.atan2(uy - vy, ux - vx), "IN", u))

    # Pair each incoming half-edge (u -> v) with the first outgoing half-edge in CW order
    next_he_map: dict[tuple[int, int], tuple[int, int]] = {}
    for v, rays in rays_by_v.items():
        rays.sort(key=lambda item: item[0])
        deg = len(rays)
        used_out_indices: set[int] = set()
        for idx, (_, kind, u) in enumerate(rays):
            if kind != "IN":
                continue
            chosen_w: int | None = None
            for step in range(1, deg + 1):
                cand_idx = (idx - step) % deg
                if rays[cand_idx][1] == "OUT" and cand_idx not in used_out_indices:
                    used_out_indices.add(cand_idx)
                    chosen_w = rays[cand_idx][2]
                    break
            if chosen_w is not None:
                next_he_map[(u, v)] = (v, chosen_w)

    # Trace closed loops and split any vertex-pinched cycles into strictly simple rings
    visited: set[tuple[int, int]] = set()
    simple_ccw: list[dict[str, Any]] = []
    simple_cw: list[dict[str, Any]] = []

    for start_he in sorted(surviving_hes):
        if start_he in visited:
            continue
        loop_verts: list[int] = []
        cur: tuple[int, int] | None = start_he
        while cur is not None and cur not in visited:
            visited.add(cur)
            loop_verts.append(cur[0])
            cur = next_he_map.get(cur)

        for simple_vids in _split_pinched_cycle(loop_verts):
            raw_pts = [coords[vid] for vid in simple_vids]
            cleaned = _clean_ring(raw_pts, eps)
            if not cleaned:
                continue
            area = _signed_area(cleaned)
            if abs(area) <= eps * eps:
                continue
            if area > 0.0:
                canon = _canonicalize_ring(cleaned, want_ccw=True)
                simple_ccw.append(
                    {
                        "pts": canon,
                        "area": area,
                        "bbox": _ring_bbox(canon),
                        "holes": [],
                    }
                )
            else:
                canon = _canonicalize_ring(cleaned, want_ccw=False)
                simple_cw.append(
                    {
                        "pts": canon,
                        "abs_area": abs(area),
                        "bbox": _ring_bbox(canon),
                    }
                )

    if not simple_ccw:
        return []

    # Assign each CW hole to its smallest enclosing CCW outer ring
    for hole in simple_cw:
        h_pts = hole["pts"]
        h_area = hole["abs_area"]
        h_inner_pt = _interior_point_of_polygon(h_pts, (), eps=eps)
        if h_inner_pt is None:
            continue
        best_outer: dict[str, Any] | None = None
        for outer in simple_ccw:
            if outer["area"] <= h_area + eps * eps:
                continue
            ox0, oy0, ox1, oy1 = outer["bbox"]
            if (
                h_inner_pt[0] < ox0 - eps
                or h_inner_pt[0] > ox1 + eps
                or h_inner_pt[1] < oy0 - eps
                or h_inner_pt[1] > oy1 + eps
            ):
                continue
            if _point_in_ring_strict(h_inner_pt[0], h_inner_pt[1], outer["pts"]):
                if best_outer is None or outer["area"] < best_outer["area"]:
                    best_outer = outer
        if best_outer is not None:
            best_outer["holes"].append((h_area, h_pts))

    # Build deterministic sorted output
    faces_out: list[tuple[float, float, float, list[Point2D], list[list[Point2D]]]] = []
    for outer in simple_ccw:
        o_pts: list[_Pt] = outer["pts"]
        holes_sorted = sorted(
            outer["holes"],
            key=lambda item: (-item[0], item[1][0][0], item[1][0][1]),
        )
        net_area = outer["area"] - sum(item[0] for item in holes_sorted)
        if net_area <= eps * eps:
            continue
        faces_out.append(
            (
                -net_area,
                o_pts[0][0],
                o_pts[0][1],
                _pts_to_point2d(o_pts),
                [_pts_to_point2d(item[1]) for item in holes_sorted],
            )
        )

    faces_out.sort(key=lambda item: (item[0], item[1], item[2]))
    return [(item[3], item[4]) for item in faces_out]


def _run_boolean_arrangement(
    subject_ring: list[_Pt],
    clip_rings: list[list[_Pt]],
    mode: str,
    eps: float,
) -> list[tuple[list[Point2D], list[list[Point2D]]]]:
    """Execute planar arrangement boolean ('difference' or 'intersection')."""
    subj_bbox = _ring_bbox(subject_ring)
    active_clips: list[tuple[list[_Pt], tuple[float, float, float, float]]] = []
    for clip in clip_rings:
        cb = _ring_bbox(clip)
        if _bboxes_overlap(subj_bbox, cb, eps * 2.0):
            active_clips.append((clip, cb))

    if mode == "difference" and not active_clips:
        canon = _canonicalize_ring(subject_ring, want_ccw=True)
        return [(_pts_to_point2d(canon), [])]

    if mode == "intersection" and not active_clips:
        return []

    all_polys = [subject_ring] + [c for c, _ in active_clips]
    coords, edge_set = _build_planar_graph(all_polys, eps)
    elementary_faces = _extract_elementary_faces(coords, edge_set, eps)
    if not elementary_faces:
        return []

    surviving_hes: set[tuple[int, int]] = set()
    for outer_hes, holes_hes, outer_pts, holes_pts in elementary_faces:
        test_pt = _interior_point_of_polygon(outer_pts, holes_pts, eps=eps)
        if test_pt is None:
            continue
        tx, ty = test_pt
        if (
            tx < subj_bbox[0] - eps
            or tx > subj_bbox[2] + eps
            or ty < subj_bbox[1] - eps
            or ty > subj_bbox[3] + eps
        ):
            continue
        in_subject = _point_in_ring_strict(tx, ty, subject_ring)
        if not in_subject:
            continue

        if mode == "difference":
            in_any_clip = False
            for clip_pts, cb in active_clips:
                if (
                    tx < cb[0] - eps
                    or tx > cb[2] + eps
                    or ty < cb[1] - eps
                    or ty > cb[3] + eps
                ):
                    continue
                if _point_in_ring_strict(tx, ty, clip_pts):
                    in_any_clip = True
                    break
            keep_face = not in_any_clip
        else:
            # intersection with the single clip polygon
            clip_pts, cb = active_clips[0]
            if (
                tx < cb[0] - eps
                or tx > cb[2] + eps
                or ty < cb[1] - eps
                or ty > cb[3] + eps
            ):
                keep_face = False
            else:
                keep_face = _point_in_ring_strict(tx, ty, clip_pts)

        if not keep_face:
            continue

        # Add directed half-edges of this kept face, canceling opposite pairs
        for he in outer_hes:
            rev = (he[1], he[0])
            if rev in surviving_hes:
                surviving_hes.remove(rev)
            else:
                surviving_hes.add(he)
        for h_hes in holes_hes:
            for he in h_hes:
                rev = (he[1], he[0])
                if rev in surviving_hes:
                    surviving_hes.remove(rev)
                else:
                    surviving_hes.add(he)

    return _reconstruct_faces_from_halfedges(coords, surviving_hes, eps)


def polygon_difference(
    subject: Sequence[Point2D],
    clips: Sequence[Sequence[Point2D]],
    *,
    eps: float = 1e-6,
) -> list[tuple[list[Point2D], list[list[Point2D]]]]:
    """Compute exact 2D polygon difference `subject \\ union(clips)`.

    Returns a list of `(outer_ccw, holes_cw)` faces with clean collinear-merged vertices.
    """
    tol = require_positive(eps, "eps")
    subj_clean = _clean_ring(_pts_from_point2d(subject), tol)
    if not subj_clean:
        return []

    clean_clips: list[list[_Pt]] = []
    for clip in clips:
        c_clean = _clean_ring(_pts_from_point2d(clip), tol)
        if c_clean:
            clean_clips.append(c_clean)

    return _run_boolean_arrangement(subj_clean, clean_clips, mode="difference", eps=tol)


def polygon_intersection(
    subject: Sequence[Point2D],
    clip: Sequence[Point2D],
    *,
    eps: float = 1e-6,
) -> list[tuple[list[Point2D], list[list[Point2D]]]]:
    """Compute exact 2D polygon intersection `subject & clip`.

    Returns a list of `(outer_ccw, holes_cw)` faces with clean collinear-merged vertices.
    """
    tol = require_positive(eps, "eps")
    subj_clean = _clean_ring(_pts_from_point2d(subject), tol)
    clip_clean = _clean_ring(_pts_from_point2d(clip), tol)
    if not subj_clean or not clip_clean:
        return []

    return _run_boolean_arrangement(subj_clean, [clip_clean], mode="intersection", eps=tol)


# ---------------------------------------------------------------------------
# Primitive-to-Polygon Expansion
# ---------------------------------------------------------------------------


def _normalize_circle_segments(arc_segments: int) -> int:
    if isinstance(arc_segments, bool) or not isinstance(arc_segments, int) or arc_segments < 4:
        raise ValidationError(
            f"arc_segments must be an integer >= 4, got {arc_segments!r}",
            details={"field": "arc_segments"},
        )
    # Round up to a multiple of 4 (minimum 8) so orthogonal axes align with flat tangent edges
    n = max(8, arc_segments)
    rem = n % 4
    return n if rem == 0 else n + (4 - rem)


def _circumscribed_circle_polygon(
    cx: float,
    cy: float,
    radius: float,
    segments: int,
    rotation_deg: float = 0.0,
) -> list[Point2D]:
    """Generate a CCW circumscribed regular polygon tangent at 0/90/180/270 + rotation_deg."""
    n = _normalize_circle_segments(segments)
    dtheta = 2.0 * math.pi / n
    r_vert = radius / math.cos(0.5 * dtheta)
    rot_rad = math.radians(rotation_deg)
    pts: list[Point2D] = []
    for k in range(n):
        ang = rot_rad + (k + 0.5) * dtheta
        pts.append(Point2D(x=cx + r_vert * math.cos(ang), y=cy + r_vert * math.sin(ang)))
    return pts


def _circumscribed_capsule_polygon(
    a: Point2D,
    b: Point2D,
    radius: float,
    arc_segments: int,
) -> list[Point2D]:
    """Generate a CCW circumscribed capsule polygon around segment ab with radius."""
    dx = b.x - a.x
    dy = b.y - a.y
    seg_len = math.hypot(dx, dy)
    if seg_len <= 1e-9:
        return _circumscribed_circle_polygon(a.x, a.y, radius, arc_segments)

    cx = 0.5 * (a.x + b.x)
    cy = 0.5 * (a.y + b.y)
    half_span = 0.5 * seg_len
    rot_rad = math.atan2(dy, dx)
    cos_r = math.cos(rot_rad)
    sin_r = math.sin(rot_rad)

    n_full = _normalize_circle_segments(arc_segments)
    m = n_full // 2  # Guaranteed even >= 4 so 0 and 180 deg caps have exact flat tangents
    dtheta = math.pi / m
    r_vert = radius / math.cos(0.5 * dtheta)

    local_pts: list[_Pt] = []
    # Right semicircle around (+half_span, 0) from -pi/2 to +pi/2
    for k in range(m):
        ang = -0.5 * math.pi + (k + 0.5) * dtheta
        local_pts.append((half_span + r_vert * math.cos(ang), r_vert * math.sin(ang)))
    # Left semicircle around (-half_span, 0) from +pi/2 to +3*pi/2
    for k in range(m):
        ang = 0.5 * math.pi + (k + 0.5) * dtheta
        local_pts.append((-half_span + r_vert * math.cos(ang), r_vert * math.sin(ang)))

    return [
        Point2D(
            x=cx + lx * cos_r - ly * sin_r,
            y=cy + lx * sin_r + ly * cos_r,
        )
        for lx, ly in local_pts
    ]


def _arc_to_stadium_polygon(
    center: Point2D,
    radius: float,
    start_angle_deg: float,
    end_angle_deg: float,
    half_width: float,
    arc_segments: int,
) -> list[Point2D] | None:
    """Build a single simple CCW swept-arc polygon when end caps do not overlap."""
    sweep = end_angle_deg - start_angle_deg
    if abs(sweep) >= 360.0:
        return None
    if abs(sweep) <= 1e-9:
        ang = math.radians(start_angle_deg)
        pt = Point2D(x=center.x + radius * math.cos(ang), y=center.y + radius * math.sin(ang))
        return _circumscribed_circle_polygon(pt.x, pt.y, half_width, arc_segments)

    s_deg, e_deg = (start_angle_deg, end_angle_deg) if sweep > 0.0 else (end_angle_deg, start_angle_deg)
    sweep_pos = e_deg - s_deg
    if half_width >= radius - 1e-4:
        return None

    s_rad = math.radians(s_deg)
    e_rad = math.radians(e_deg)
    p_start = Point2D(x=center.x + radius * math.cos(s_rad), y=center.y + radius * math.sin(s_rad))
    p_end = Point2D(x=center.x + radius * math.cos(e_rad), y=center.y + radius * math.sin(e_rad))
    if sweep_pos > 180.0 and distance_point_to_point(p_start, p_end) <= 2.1 * half_width:
        return None

    n_arc = max(4, arc_segments)
    cap_segs = max(4, _normalize_circle_segments(arc_segments) // 2)
    step_arc = math.radians(sweep_pos) / n_arc
    r_outer = (radius + half_width) / math.cos(0.5 * step_arc)
    r_inner = max(1e-6, radius - half_width)
    r_cap = half_width / math.cos(0.5 * math.pi / cap_segs)

    pts: list[Point2D] = []
    # Outer arc from s_rad to e_rad (CCW)
    for i in range(n_arc + 1):
        ang = s_rad + i * step_arc
        pts.append(Point2D(x=center.x + r_outer * math.cos(ang), y=center.y + r_outer * math.sin(ang)))

    # End cap semicircle around p_end from e_rad to e_rad + pi (interior angles only)
    for k in range(1, cap_segs):
        ang = e_rad + math.pi * (k / cap_segs)
        pts.append(Point2D(x=p_end.x + r_cap * math.cos(ang), y=p_end.y + r_cap * math.sin(ang)))

    # Inner arc from e_rad back to s_rad (CW along inner concave edge)
    for i in range(n_arc, -1, -1):
        ang = s_rad + i * step_arc
        pts.append(Point2D(x=center.x + r_inner * math.cos(ang), y=center.y + r_inner * math.sin(ang)))

    # Start cap semicircle around p_start from s_rad + pi to s_rad + 2*pi
    for k in range(1, cap_segs):
        ang = s_rad + math.pi + math.pi * (k / cap_segs)
        pts.append(Point2D(x=p_start.x + r_cap * math.cos(ang), y=p_start.y + r_cap * math.sin(ang)))

    cleaned = _clean_ring(_pts_from_point2d(pts), 1e-7)
    if not cleaned:
        return None
    return _pts_to_point2d(_canonicalize_ring(cleaned, want_ccw=True))


def _expand_arc_to_polygons(
    arc: PCB_PrimitiveArc,
    clearance_mm: float,
    arc_segments: int,
) -> list[list[Point2D]]:
    """Expand an arc into one smooth polygon or polyline capsules for full/tight rings."""
    hw = arc.width * 0.5 + clearance_mm
    single = _arc_to_stadium_polygon(
        arc.center,
        arc.radius,
        arc.start_angle,
        arc.end_angle,
        hw,
        arc_segments,
    )
    if single is not None:
        return [single]

    pts = arc_to_polyline(
        arc.center,
        arc.radius,
        arc.start_angle,
        arc.end_angle,
        segments=max(8, arc_segments),
    )
    cap_segs = max(8, arc_segments // 2)
    return [
        _circumscribed_capsule_polygon(pts[i], pts[i + 1], hw, cap_segs)
        for i in range(len(pts) - 1)
    ]


def expand_primitive_to_polygon(
    primitive: Any,
    clearance_mm: float = 0.0,
    *,
    center: Point2D | None = None,
    rotation_deg: float | None = None,
    arc_segments: int = 16,
) -> list[Point2D]:
    """Convert a PCB primitive into a closed CCW polygon expanded by clearance_mm.

    Supports:
    - `PCB_PrimitivePad` (ROUND, RECT, OVAL, POLYGON, rotated, THT, NPTH)
    - `PCB_PrimitiveLine` (capsule)
    - `PCB_PrimitiveArc` (swept arc polygon / envelope)
    - `PCB_PrimitiveVia` (circle)
    - `PCB_PrimitiveHole` (circle)
    - `PCB_PrimitiveRegion` (KEEPOUT/CUTOUT without extra bloat; SOLID exact)
    """
    clr = require_non_negative(clearance_mm, "clearance_mm")
    _normalize_circle_segments(arc_segments)

    if isinstance(primitive, PCB_PrimitivePad):
        pos = center if center is not None else Point2D(x=primitive.x, y=primitive.y)
        rot = primitive.rotation if rotation_deg is None else require_finite(rotation_deg, "rotation_deg")

        if primitive.pad_type == PadType.NPTH:
            base_d = max(primitive.width, primitive.height, primitive.drill_diameter)
            return _circumscribed_circle_polygon(pos.x, pos.y, base_d * 0.5 + clr, arc_segments, rot)

        if primitive.shape == PadShape.ROUND and abs(primitive.width - primitive.height) <= 1e-9:
            return _circumscribed_circle_polygon(
                pos.x, pos.y, primitive.width * 0.5 + clr, arc_segments, rot
            )

        if primitive.shape in (PadShape.OVAL, PadShape.ROUND):
            if abs(primitive.width - primitive.height) <= 1e-9:
                return _circumscribed_circle_polygon(
                    pos.x, pos.y, primitive.width * 0.5 + clr, arc_segments, rot
                )
            r = min(primitive.width, primitive.height) * 0.5 + clr
            half_span = abs(primitive.width - primitive.height) * 0.5
            origin = Point2D(x=0.0, y=0.0)
            if primitive.width >= primitive.height:
                local_a = Point2D(x=-half_span, y=0.0)
                local_b = Point2D(x=half_span, y=0.0)
            else:
                local_a = Point2D(x=0.0, y=-half_span)
                local_b = Point2D(x=0.0, y=half_span)
            ra = rotate_point(local_a, origin, rot, mirrored=False)
            rb = rotate_point(local_b, origin, rot, mirrored=False)
            return _circumscribed_capsule_polygon(
                Point2D(x=pos.x + ra.x, y=pos.y + ra.y),
                Point2D(x=pos.x + rb.x, y=pos.y + rb.y),
                r,
                arc_segments,
            )

        # RECT / POLYGON pad -> expanded rotated rectangle
        verts = _rot_rect_vertices(
            pos.x,
            pos.y,
            primitive.width + 2.0 * clr,
            primitive.height + 2.0 * clr,
            rot,
        )
        cleaned = _clean_ring(_pts_from_point2d(verts), 1e-7)
        return _pts_to_point2d(_canonicalize_ring(cleaned, want_ccw=True))

    if isinstance(primitive, PCB_PrimitiveLine):
        return _circumscribed_capsule_polygon(
            primitive.start,
            primitive.end,
            primitive.width * 0.5 + clr,
            arc_segments,
        )

    if isinstance(primitive, PCB_PrimitiveVia):
        return _circumscribed_circle_polygon(
            primitive.x,
            primitive.y,
            primitive.diameter * 0.5 + clr,
            arc_segments,
        )

    if isinstance(primitive, PCB_PrimitiveHole):
        return _circumscribed_circle_polygon(
            primitive.x,
            primitive.y,
            primitive.diameter * 0.5 + clr,
            arc_segments,
        )

    if isinstance(primitive, PCB_PrimitiveArc):
        hw = primitive.width * 0.5 + clr
        single = _arc_to_stadium_polygon(
            primitive.center,
            primitive.radius,
            primitive.start_angle,
            primitive.end_angle,
            hw,
            arc_segments,
        )
        if single is not None:
            return single
        # Fallback for full 360-deg rings or thick arcs where hw >= radius
        return _circumscribed_circle_polygon(
            primitive.center.x,
            primitive.center.y,
            primitive.radius + hw,
            arc_segments,
        )

    if isinstance(primitive, PCB_PrimitiveRegion):
        # KEEPOUT and CUTOUT regions are used as exact boundaries without extra clearance bloat
        cleaned = _clean_ring(_pts_from_point2d(primitive.points), 1e-7)
        if not cleaned:
            raise ValidationError("Region polygon is degenerate")
        return _pts_to_point2d(_canonicalize_ring(cleaned, want_ccw=True))

    raise ValidationError(
        f"Unsupported primitive type for polygon expansion: {type(primitive).__name__}",
        details={"type": type(primitive).__name__},
    )


# ---------------------------------------------------------------------------
# Face Containment & Anchor Connectivity Helpers
# ---------------------------------------------------------------------------


def _point_in_face(
    pt: Point2D,
    outer_pts: Sequence[_Pt],
    holes_pts: Sequence[Sequence[_Pt]],
    tol: float = 1e-6,
) -> bool:
    """Return True if pt lies inside or on outer_pts and not strictly inside any hole."""
    p = (pt.x, pt.y)
    in_outer = _point_in_ring_strict(p[0], p[1], outer_pts) or _point_on_ring_boundary(
        p, outer_pts, tol
    )
    if not in_outer:
        return False
    for hole in holes_pts:
        if _point_in_ring_strict(p[0], p[1], hole) and not _point_on_ring_boundary(p, hole, tol):
            return False
    return True


def _dist_pt_to_ring_edges(pt: Point2D, ring: Sequence[Point2D]) -> float:
    n = len(ring)
    if n < 2:
        return float("inf")
    return min(distance_point_to_segment(pt, ring[i], ring[(i + 1) % n]) for i in range(n))


def _dist_seg_to_ring_edges(a: Point2D, b: Point2D, ring: Sequence[Point2D]) -> float:
    n = len(ring)
    if n < 2:
        return float("inf")
    return min(distance_segment_to_segment(a, b, ring[i], ring[(i + 1) % n]) for i in range(n))


def _shape_intersects_face(
    shape: tuple[Any, ...],
    outer: list[Point2D],
    holes: list[list[Point2D]],
    outer_pts: list[_Pt],
    holes_pts: list[list[_Pt]],
    outer_bbox: tuple[float, float, float, float],
    tol: float = _CONNECTIVITY_TOL_MM,
) -> bool:
    """Return True if a copper primitive shape overlaps or touches a CopperFace."""
    kind = shape[0]

    if kind == "circle":
        _, center, radius = shape
        if (
            center.x + radius + tol < outer_bbox[0]
            or center.x - radius - tol > outer_bbox[2]
            or center.y + radius + tol < outer_bbox[1]
            or center.y - radius - tol > outer_bbox[3]
        ):
            return False
        if _point_in_face(center, outer_pts, holes_pts, tol=tol):
            return True
        # Check if center is outside outer or inside a hole, yet its disk reaches face copper
        if _dist_pt_to_ring_edges(center, outer) <= radius + tol:
            return True
        for hole in holes:
            if _dist_pt_to_ring_edges(center, hole) <= radius + tol:
                return True
        # Check if circle completely encloses outer
        return any(distance_point_to_point(center, v) <= radius + tol for v in outer)

    if kind == "capsule":
        _, a, b, radius = shape
        c_bbox = (
            min(a.x, b.x) - radius,
            min(a.y, b.y) - radius,
            max(a.x, b.x) + radius,
            max(a.y, b.y) + radius,
        )
        if not _bboxes_overlap(c_bbox, outer_bbox, tol):
            return False
        mid = Point2D(x=0.5 * (a.x + b.x), y=0.5 * (a.y + b.y))
        if (
            _point_in_face(a, outer_pts, holes_pts, tol=tol)
            or _point_in_face(b, outer_pts, holes_pts, tol=tol)
            or _point_in_face(mid, outer_pts, holes_pts, tol=tol)
        ):
            return True
        if _dist_seg_to_ring_edges(a, b, outer) <= radius + tol:
            return True
        for hole in holes:
            if _dist_seg_to_ring_edges(a, b, hole) <= radius + tol:
                return True
        return any(distance_point_to_segment(v, a, b) <= radius + tol for v in outer)

    if kind == "polyline":
        _, pts, radius = shape
        if len(pts) < 2:
            return _shape_intersects_face(
                ("circle", pts[0], radius), outer, holes, outer_pts, holes_pts, outer_bbox, tol
            )
        return any(
            _shape_intersects_face(
                ("capsule", pts[i], pts[i + 1], radius),
                outer,
                holes,
                outer_pts,
                holes_pts,
                outer_bbox,
                tol,
            )
            for i in range(len(pts) - 1)
        )

    if kind == "polygon":
        _, verts = shape
        v_pts = _pts_from_point2d(verts)
        if not v_pts or not _bboxes_overlap(_ring_bbox(v_pts), outer_bbox, tol):
            return False
        for v in verts:
            if _point_in_face(v, outer_pts, holes_pts, tol=tol):
                return True
        cx = sum(v.x for v in verts) / len(verts)
        cy = sum(v.y for v in verts) / len(verts)
        if _point_in_face(Point2D(x=cx, y=cy), outer_pts, holes_pts, tol=tol):
            return True
        for ov in outer:
            if _point_in_ring_strict(ov.x, ov.y, v_pts) or _point_on_ring_boundary(
                (ov.x, ov.y), v_pts, tol
            ):
                return True
        n_v = len(verts)
        for i in range(n_v):
            a = verts[i]
            b = verts[(i + 1) % n_v]
            if _dist_seg_to_ring_edges(a, b, outer) <= tol:
                return True
            for hole in holes:
                if _dist_seg_to_ring_edges(a, b, hole) <= tol:
                    return True
        return False

    raise ValidationError(f"Unsupported shape kind for face connectivity: {kind!r}")


def _spoke_crosses_outside_outline(
    start: Point2D,
    end: Point2D,
    outline_ring: list[Point2D],
    outline_pts: list[_Pt],
) -> bool:
    """Return True if spoke tip or segment leaves the board outline."""
    if not (
        _point_in_ring_strict(end.x, end.y, outline_pts)
        or _point_on_ring_boundary((end.x, end.y), outline_pts, 1e-6)
    ):
        return True
    n = len(outline_ring)
    for i in range(n):
        if segments_intersect(start, end, outline_ring[i], outline_ring[(i + 1) % n], tol=1e-9):
            return True
    return False


# ---------------------------------------------------------------------------
# Main Pour Clipping Entrypoint
# ---------------------------------------------------------------------------


def clip_pour(
    board: PCB_Document,
    pour: PCB_PrimitivePour,
    *,
    remove_islands: bool = True,
    clip_to_outline: bool = True,
    min_island_area_mm2: float = 0.0,
    arc_segments: int = 16,
) -> PourClipResult:
    """Clip a PCB copper pour against outline, foreign copper, holes, keepouts, and thermals.

    Steps:
    1. Optionally clip pour polygon to the board outline via `polygon_intersection`.
    2. Expand foreign-net copper (pads, vias, tracks, arcs), holes (standalone + NPTH),
       KEEPOUT/CUTOUT regions, and (if `pour.thermal_relief=True`) same-net thermal pad
       moats into clip polygons.
    3. Compute exact 2D boolean difference `pour \\ union(clips)` into CCW faces with CW holes.
    4. Generate and collision-check 4 orthogonal thermal relief spokes per same-net pad
       against foreign copper, holes, keepouts, outline, and face landing.
    5. Test electrical connectivity of each face to same-net anchors (including valid
       thermal spokes, MULTI_LAYER THT pads, and vias spanning `pour.layer`); remove
       isolated or undersized islands when `remove_islands=True`.
    """
    if not isinstance(board, PCB_Document):
        raise ValidationError("board must be a PCB_Document instance")
    if not isinstance(pour, PCB_PrimitivePour):
        raise ValidationError("pour must be a PCB_PrimitivePour instance")
    min_area = require_non_negative(min_island_area_mm2, "min_island_area_mm2")
    _normalize_circle_segments(arc_segments)

    lid = pour.layer
    clr = pour.clearance_mm
    net = pour.net_name
    warnings: list[str] = []

    # Step 1: Optional outline clipping
    outline_ring: list[Point2D] | None = None
    outline_pts: list[_Pt] | None = None
    clipped_subjects: list[tuple[list[Point2D], list[list[Point2D]]]]

    if clip_to_outline:
        raw_outline = board.get_board_outline()
        if len(raw_outline) >= 4 and is_closed_polygon(raw_outline, tol=1e-4):
            outline_ring = raw_outline[:-1]
            outline_pts = _pts_from_point2d(outline_ring)
            clipped_subjects = polygon_intersection(pour.points, outline_ring)
            if not clipped_subjects:
                warnings.append(
                    f"Pour {pour.uuid} on net {net!r} lies completely outside the board outline"
                )
                return PourClipResult(
                    pour_uuid=pour.uuid,
                    net_name=net,
                    layer=lid,
                    kept_faces=[],
                    removed_islands=[],
                    thermal_spokes=[],
                    warnings=warnings,
                )
        else:
            warnings.append("Board outline is not defined; skipping outline clipping")
            subj_clean = _clean_ring(_pts_from_point2d(pour.points), 1e-6)
            clipped_subjects = (
                [(_pts_to_point2d(_canonicalize_ring(subj_clean, want_ccw=True)), [])]
                if subj_clean
                else []
            )
    else:
        subj_clean = _clean_ring(_pts_from_point2d(pour.points), 1e-6)
        clipped_subjects = (
            [(_pts_to_point2d(_canonicalize_ring(subj_clean, want_ccw=True)), [])]
            if subj_clean
            else []
        )

    if not clipped_subjects:
        return PourClipResult(
            pour_uuid=pour.uuid,
            net_name=net,
            layer=lid,
            kept_faces=[],
            removed_islands=[],
            thermal_spokes=[],
            warnings=warnings,
        )

    # Precompute subject shapes & face geometry for proximity and pad-overlap filtering
    subject_shapes = [("polygon", sub_outer) for sub_outer, _ in clipped_subjects]
    subject_face_data = [
        (
            sub_outer,
            sub_holes,
            (o_pts := _pts_from_point2d(sub_outer)),
            [_pts_from_point2d(h) for h in sub_holes],
            _ring_bbox(o_pts),
        )
        for sub_outer, sub_holes in clipped_subjects
    ]

    # Step 2: Collect obstacles, thermal pads, and direct same-net anchors
    clip_polygons: list[list[Point2D]] = []
    foreign_copper_obstacles: list[tuple[tuple[Any, ...], str]] = []
    hole_obstacles: list[tuple[tuple[Any, ...], str]] = []
    keepout_obstacles: list[tuple[tuple[Any, ...], str]] = []
    direct_anchors: list[tuple[str, tuple[Any, ...]]] = []
    thermal_pads: list[tuple[PCB_PrimitivePad, Point2D, float, str]] = []

    def _shape_near_subject(shape: tuple[Any, ...], margin: float) -> bool:
        return any(distance_between_shapes(sub_s, shape) <= margin for sub_s in subject_shapes)

    def _shape_overlaps_subject(shape: tuple[Any, ...]) -> bool:
        return any(
            _shape_intersects_face(
                shape, sub_o, sub_h, o_pts, h_pts, o_bbox, tol=_CONNECTIVITY_TOL_MM
            )
            for sub_o, sub_h, o_pts, h_pts, o_bbox in subject_face_data
        )

    def _process_pad(
        pad: PCB_PrimitivePad,
        w_pos: Point2D,
        w_rot: float,
        label: str,
    ) -> None:
        if pad.pad_type == PadType.NPTH:
            base_d = max(pad.width, pad.height, pad.drill_diameter)
            hole_shape = ("circle", w_pos, base_d * 0.5)
            hole_obstacles.append((hole_shape, label))
            if _shape_near_subject(hole_shape, clr + 1e-2):
                clip_polygons.append(
                    expand_primitive_to_polygon(
                        pad,
                        clr,
                        center=w_pos,
                        rotation_deg=w_rot,
                        arc_segments=arc_segments,
                    )
                )
            return

        if lid not in board._pad_copper_layers(pad):
            return

        p_shape = pad_to_shape(pad, center=w_pos, rotation_deg=w_rot)
        if pad.net_name != net:
            foreign_copper_obstacles.append((p_shape, label))
            if _shape_near_subject(p_shape, clr + 1e-2):
                clip_polygons.append(
                    expand_primitive_to_polygon(
                        pad,
                        clr,
                        center=w_pos,
                        rotation_deg=w_rot,
                        arc_segments=arc_segments,
                    )
                )
        else:
            if pour.thermal_relief:
                if _shape_overlaps_subject(p_shape):
                    thermal_pads.append((pad, w_pos, w_rot, label))
                    clip_polygons.append(
                        expand_primitive_to_polygon(
                            pad,
                            clr,
                            center=w_pos,
                            rotation_deg=w_rot,
                            arc_segments=arc_segments,
                        )
                    )
            else:
                direct_anchors.append((pad.uuid, p_shape))

    for prim in board.list_primitives():
        if isinstance(prim, PCB_PrimitiveComponent):
            for pad in prim.pads:
                w_pos = prim.world_pad_position(pad.pad_number)
                w_rot = prim.world_pad_rotation(pad)
                _process_pad(pad, w_pos, w_rot, f"{prim.designator}.{pad.pad_number}")

        elif isinstance(prim, PCB_PrimitivePad):
            _process_pad(
                prim,
                Point2D(x=prim.x, y=prim.y),
                prim.rotation,
                f"PAD.{prim.pad_number}",
            )

        elif isinstance(prim, PCB_PrimitiveVia):
            via_layers = board.layer_stack.copper_layers_between(prim.start_layer, prim.end_layer)
            if lid not in via_layers:
                continue
            v_shape = ("circle", Point2D(x=prim.x, y=prim.y), prim.diameter * 0.5)
            if prim.net_name != net:
                foreign_copper_obstacles.append((v_shape, f"Via({prim.uuid[:8]})"))
                if _shape_near_subject(v_shape, clr + 1e-2):
                    clip_polygons.append(
                        expand_primitive_to_polygon(prim, clr, arc_segments=arc_segments)
                    )
            else:
                direct_anchors.append((prim.uuid, v_shape))

        elif isinstance(prim, PCB_PrimitiveHole):
            h_shape = ("circle", Point2D(x=prim.x, y=prim.y), prim.diameter * 0.5)
            hole_obstacles.append((h_shape, f"Hole({prim.uuid[:8]})"))
            if _shape_near_subject(h_shape, clr + 1e-2):
                clip_polygons.append(
                    expand_primitive_to_polygon(prim, clr, arc_segments=arc_segments)
                )

        elif isinstance(prim, PCB_PrimitiveLine):
            if prim.layer != lid:
                continue
            l_shape = ("capsule", prim.start, prim.end, prim.width * 0.5)
            if prim.net_name != net:
                foreign_copper_obstacles.append((l_shape, f"Track({prim.uuid[:8]})"))
                if _shape_near_subject(l_shape, clr + 1e-2):
                    clip_polygons.append(
                        expand_primitive_to_polygon(prim, clr, arc_segments=arc_segments)
                    )
            else:
                direct_anchors.append((prim.uuid, l_shape))

        elif isinstance(prim, PCB_PrimitiveArc):
            if prim.layer != lid:
                continue
            pts = arc_to_polyline(
                prim.center,
                prim.radius,
                prim.start_angle,
                prim.end_angle,
                segments=max(8, arc_segments),
            )
            a_shape = ("polyline", pts, prim.width * 0.5)
            if prim.net_name != net:
                foreign_copper_obstacles.append((a_shape, f"Arc({prim.uuid[:8]})"))
                if _shape_near_subject(a_shape, clr + 1e-2):
                    clip_polygons.extend(
                        _expand_arc_to_polygons(prim, clr, arc_segments=arc_segments)
                    )
            else:
                direct_anchors.append((prim.uuid, a_shape))

        elif isinstance(prim, PCB_PrimitiveRegion):
            if prim.region_type not in ("KEEPOUT", "CUTOUT"):
                continue
            applies = prim.layer in (
                lid,
                int(PCB_LayerId.KEEPOUT),
                int(PCB_LayerId.MULTI_LAYER),
            ) or (
                prim.region_type == "CUTOUT"
                and prim.layer == int(PCB_LayerId.BOARD_OUTLINE)
            )
            if not applies:
                continue
            r_shape = ("polygon", prim.points)
            keepout_obstacles.append((r_shape, f"{prim.region_type}({prim.uuid[:8]})"))
            if _shape_near_subject(r_shape, 1e-2):
                clip_polygons.append(
                    expand_primitive_to_polygon(prim, 0.0, arc_segments=arc_segments)
                )

    # Step 3: Exact boolean difference on each outline-clipped piece
    raw_face_records: list[dict[str, Any]] = []
    for sub_outer, sub_holes in clipped_subjects:
        piece_clips = list(clip_polygons) + [list(h) for h in sub_holes]
        diff_faces = polygon_difference(sub_outer, piece_clips)
        for outer_ccw, holes_cw in diff_faces:
            net_area = polygon_area(outer_ccw) - sum(polygon_area(h) for h in holes_cw)
            if net_area <= 1e-8:
                continue
            outer_pts = _pts_from_point2d(outer_ccw)
            holes_pts = [_pts_from_point2d(h) for h in holes_cw]
            raw_face_records.append(
                {
                    "outer": outer_ccw,
                    "holes": holes_cw,
                    "outer_pts": outer_pts,
                    "holes_pts": holes_pts,
                    "bbox": _ring_bbox(outer_pts),
                    "area_mm2": net_area,
                    "anchors": set(),
                }
            )

    # Step 4 (Pass 1): Generate and collision-check candidate thermal relief spokes
    # Each entry: (ThermalSpoke, target_face_idx | None, pad_label)
    candidate_spokes: list[tuple[ThermalSpoke, int | None, str]] = []
    origin = Point2D(x=0.0, y=0.0)
    min_spoke_clr = max(0.0, clr - _SPOKE_CLEARANCE_TOL_MM)

    for pad, w_pos, w_rot, label in thermal_pads:
        spoke_w = max(0.15, min(0.4, min(pad.width, pad.height) * 0.25))
        rx = pad.width * 0.5 + clr + _SPOKE_OVERSHOOT_MM
        ry = pad.height * 0.5 + clr + _SPOKE_OVERSHOOT_MM
        directions = (
            (rx, 0.0, 0.0),
            (0.0, ry, 90.0),
            (-rx, 0.0, 180.0),
            (0.0, -ry, 270.0),
        )
        for dx, dy, local_ang in directions:
            tip_rel = rotate_point(Point2D(x=dx, y=dy), origin, w_rot, mirrored=False)
            end_pt = Point2D(x=w_pos.x + tip_rel.x, y=w_pos.y + tip_rel.y)
            world_ang = (w_rot + local_ang) % 360.0
            spoke_capsule = ("capsule", w_pos, end_pt, spoke_w * 0.5)

            blocked_reason = ""

            # Check foreign-net copper obstacles
            for obs_shape, obs_label in foreign_copper_obstacles:
                dist = distance_between_shapes(spoke_capsule, obs_shape)
                if dist < min_spoke_clr:
                    blocked_reason = (
                        f"foreign_copper_clearance ({dist:.4f}mm < {clr:.4f}mm): {obs_label}"
                    )
                    break

            # Check hole obstacles (standalone holes + NPTH pads)
            if not blocked_reason:
                for hole_shape, hole_label in hole_obstacles:
                    dist = distance_between_shapes(spoke_capsule, hole_shape)
                    if dist < min_spoke_clr:
                        blocked_reason = (
                            f"hole_clearance ({dist:.4f}mm < {clr:.4f}mm): {hole_label}"
                        )
                        break

            # Check keepout / cutout regions
            if not blocked_reason:
                for ko_shape, ko_label in keepout_obstacles:
                    dist = distance_between_shapes(spoke_capsule, ko_shape)
                    if dist < min_spoke_clr:
                        blocked_reason = (
                            f"keepout_clearance ({dist:.4f}mm < {clr:.4f}mm): {ko_label}"
                        )
                        break

            # Check board outline containment if clip_to_outline=True
            if not blocked_reason and outline_ring is not None and outline_pts is not None:
                if _spoke_crosses_outside_outline(w_pos, end_pt, outline_ring, outline_pts):
                    blocked_reason = "outside_board_outline"

            # Check spoke tip lands inside a clipped copper face
            target_face_idx: int | None = None
            if not blocked_reason:
                for f_idx, rec in enumerate(raw_face_records):
                    if _point_in_face(end_pt, rec["outer_pts"], rec["holes_pts"], tol=1e-5):
                        target_face_idx = f_idx
                        break
                if target_face_idx is None:
                    blocked_reason = "tip_not_in_pour_copper"

            spoke_obj = ThermalSpoke(
                pad_uuid=pad.uuid,
                start=w_pos,
                end=end_pt,
                width_mm=spoke_w,
                angle_deg=world_ang,
                kept=(not blocked_reason),
                blocked_reason=blocked_reason,
            )
            if spoke_obj.kept and target_face_idx is not None:
                raw_face_records[target_face_idx]["anchors"].add(pad.uuid)
            candidate_spokes.append((spoke_obj, target_face_idx, label))

    # Step 5 (Pass 2): Anchor connectivity & dead-copper / isolated island removal
    kept_face_indices: set[int] = set()
    kept_faces: list[CopperFace] = []
    removed_islands: list[CopperFace] = []

    for f_idx, rec in enumerate(raw_face_records):
        anchors: set[str] = rec["anchors"]
        for anchor_uuid, anchor_shape in direct_anchors:
            if _shape_intersects_face(
                anchor_shape,
                rec["outer"],
                rec["holes"],
                rec["outer_pts"],
                rec["holes_pts"],
                rec["bbox"],
                tol=_CONNECTIVITY_TOL_MM,
            ):
                anchors.add(anchor_uuid)

        connected = len(anchors) > 0
        is_removed = bool(remove_islands and ((not connected) or (rec["area_mm2"] < min_area)))

        face_model = CopperFace(
            outer=rec["outer"],
            holes=rec["holes"],
            area_mm2=rec["area_mm2"],
            connected_to_net=connected,
            anchor_uuids=sorted(anchors),
            removed_as_island=is_removed,
        )
        if is_removed:
            removed_islands.append(face_model)
        else:
            kept_face_indices.add(f_idx)
            kept_faces.append(face_model)

    # Step 6 (Pass 3): Finalize thermal spokes against kept_faces and emit < 2 spoke warnings
    final_spokes: list[ThermalSpoke] = []
    kept_count_by_pad: dict[str, int] = {pad.uuid: 0 for pad, _, _, _ in thermal_pads}
    label_by_pad: dict[str, str] = {pad.uuid: label for pad, _, _, label in thermal_pads}

    for spoke_obj, target_face_idx, _ in candidate_spokes:
        if spoke_obj.kept and (target_face_idx is None or target_face_idx not in kept_face_indices):
            spoke_obj = spoke_obj.model_copy(
                update={
                    "kept": False,
                    "blocked_reason": "target_face_removed_as_island",
                }
            )
        if spoke_obj.kept:
            kept_count_by_pad[spoke_obj.pad_uuid] = kept_count_by_pad.get(spoke_obj.pad_uuid, 0) + 1
        final_spokes.append(spoke_obj)

    for pad, _, _, _ in thermal_pads:
        count = kept_count_by_pad.get(pad.uuid, 0)
        if count < 2:
            warnings.append(
                f"Thermal relief warning: pad {label_by_pad[pad.uuid]} ({pad.uuid}) on net "
                f"{net!r} has only {count} surviving spoke(s) (< 2 required)"
            )

    return PourClipResult(
        pour_uuid=pour.uuid,
        net_name=net,
        layer=lid,
        kept_faces=kept_faces,
        removed_islands=removed_islands,
        thermal_spokes=final_spokes,
        warnings=warnings,
    )
