"""Self-contained interactive offline HTML5 2D PCB, Pour, DRC & DFM viewer."""

from __future__ import annotations

import html
import json
import math
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationInfo, field_validator

from jlceda.core.errors import ConflictError, ExportError, ValidationError
from jlceda.core.geometry import BBox, Point2D, arc_to_polyline, polygon_area
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import (
    require_non_empty_str,
    require_non_negative,
    require_positive,
)
from jlceda.lib.models import PadShape, PadType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb.dfm_deep import (
    DeepDfmIssue,
    FabCapabilityProfile,
    PCB_DfmReviewer,
)
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.drc import PCB_DRC
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.manufacture import _oval_capsule_vertices
from jlceda.pcb.pour_engine import clip_pour
from jlceda.pcb.primitives import (
    PCB_PrimitiveArc,
    PCB_PrimitiveComponent,
    PCB_PrimitiveHole,
    PCB_PrimitiveLine,
    PCB_PrimitivePad,
    PCB_PrimitivePour,
    PCB_PrimitiveRegion,
    PCB_PrimitiveText,
    PCB_PrimitiveVia,
    _rot_rect_vertices,
)
from jlceda.pcb.vector_font import render_text_polylines

__all__ = [
    "BoardViewerOptions",
    "BoardViewerSummary",
    "build_board_viewer_data",
    "export_board_viewer",
]

_LAYER_STYLE_MAP: dict[int, tuple[str, bool, float]] = {
    int(PCB_LayerId.TOP_LAYER): ("#ef4444", True, 0.85),
    int(PCB_LayerId.BOTTOM_LAYER): ("#3b82f6", True, 0.80),
    int(PCB_LayerId.INNER_1): ("#eab308", True, 0.70),
    int(PCB_LayerId.INNER_2): ("#a855f7", True, 0.70),
    int(PCB_LayerId.INNER_3): ("#06b6d4", True, 0.70),
    int(PCB_LayerId.INNER_4): ("#f97316", True, 0.70),
    int(PCB_LayerId.TOP_SILK): ("#f8fafc", True, 0.95),
    int(PCB_LayerId.BOTTOM_SILK): ("#94a3b8", True, 0.75),
    int(PCB_LayerId.TOP_SOLDER_MASK): ("#10b981", False, 0.45),
    int(PCB_LayerId.BOTTOM_SOLDER_MASK): ("#059669", False, 0.40),
    int(PCB_LayerId.TOP_PASTE): ("#cbd5e1", False, 0.55),
    int(PCB_LayerId.BOTTOM_PASTE): ("#64748b", False, 0.50),
    int(PCB_LayerId.TOP_ASSEMBLY): ("#38bdf8", False, 0.65),
    int(PCB_LayerId.BOTTOM_ASSEMBLY): ("#0284c7", False, 0.60),
    int(PCB_LayerId.BOARD_OUTLINE): ("#facc15", True, 1.00),
    int(PCB_LayerId.MULTI_LAYER): ("#f59e0b", True, 0.90),
    int(PCB_LayerId.DOCUMENT): ("#a1a1aa", False, 0.70),
    int(PCB_LayerId.KEEPOUT): ("#f43f5e", True, 0.55),
}

_FALLBACK_LAYER_STYLE: tuple[str, bool, float] = ("#9ca3af", True, 0.75)

_DFM_LAYER_NAME_MAP: dict[str, int] = {
    "top": int(PCB_LayerId.TOP_LAYER),
    "top_copper": int(PCB_LayerId.TOP_LAYER),
    "toplayer": int(PCB_LayerId.TOP_LAYER),
    "gtl": int(PCB_LayerId.TOP_LAYER),
    "bottom": int(PCB_LayerId.BOTTOM_LAYER),
    "bottom_copper": int(PCB_LayerId.BOTTOM_LAYER),
    "bottomlayer": int(PCB_LayerId.BOTTOM_LAYER),
    "gbl": int(PCB_LayerId.BOTTOM_LAYER),
    "inner1": int(PCB_LayerId.INNER_1),
    "innerlayer1": int(PCB_LayerId.INNER_1),
    "g1": int(PCB_LayerId.INNER_1),
    "inner2": int(PCB_LayerId.INNER_2),
    "innerlayer2": int(PCB_LayerId.INNER_2),
    "g2": int(PCB_LayerId.INNER_2),
    "inner3": int(PCB_LayerId.INNER_3),
    "innerlayer3": int(PCB_LayerId.INNER_3),
    "g3": int(PCB_LayerId.INNER_3),
    "inner4": int(PCB_LayerId.INNER_4),
    "innerlayer4": int(PCB_LayerId.INNER_4),
    "g4": int(PCB_LayerId.INNER_4),
    "top_silk": int(PCB_LayerId.TOP_SILK),
    "topsilkscreenlayer": int(PCB_LayerId.TOP_SILK),
    "gto": int(PCB_LayerId.TOP_SILK),
    "bottom_silk": int(PCB_LayerId.BOTTOM_SILK),
    "bottomsilkscreenlayer": int(PCB_LayerId.BOTTOM_SILK),
    "gbo": int(PCB_LayerId.BOTTOM_SILK),
    "top_mask": int(PCB_LayerId.TOP_SOLDER_MASK),
    "topsoldermasklayer": int(PCB_LayerId.TOP_SOLDER_MASK),
    "gts": int(PCB_LayerId.TOP_SOLDER_MASK),
    "bottom_mask": int(PCB_LayerId.BOTTOM_SOLDER_MASK),
    "bottomsoldermasklayer": int(PCB_LayerId.BOTTOM_SOLDER_MASK),
    "gbs": int(PCB_LayerId.BOTTOM_SOLDER_MASK),
    "top_paste": int(PCB_LayerId.TOP_PASTE),
    "toppastemasklayer": int(PCB_LayerId.TOP_PASTE),
    "gtp": int(PCB_LayerId.TOP_PASTE),
    "bottom_paste": int(PCB_LayerId.BOTTOM_PASTE),
    "bottompastemasklayer": int(PCB_LayerId.BOTTOM_PASTE),
    "gbp": int(PCB_LayerId.BOTTOM_PASTE),
    "top_assembly": int(PCB_LayerId.TOP_ASSEMBLY),
    "topassemblylayer": int(PCB_LayerId.TOP_ASSEMBLY),
    "bottom_assembly": int(PCB_LayerId.BOTTOM_ASSEMBLY),
    "bottomassemblylayer": int(PCB_LayerId.BOTTOM_ASSEMBLY),
    "outline": int(PCB_LayerId.BOARD_OUTLINE),
    "boardoutline": int(PCB_LayerId.BOARD_OUTLINE),
    "boardoutlinelayer": int(PCB_LayerId.BOARD_OUTLINE),
    "gko": int(PCB_LayerId.BOARD_OUTLINE),
    "gm1": int(PCB_LayerId.BOARD_OUTLINE),
    "multi": int(PCB_LayerId.MULTI_LAYER),
    "multilayer": int(PCB_LayerId.MULTI_LAYER),
    "document": int(PCB_LayerId.DOCUMENT),
    "documentlayer": int(PCB_LayerId.DOCUMENT),
    "keepout": int(PCB_LayerId.KEEPOUT),
    "keepoutlayer": int(PCB_LayerId.KEEPOUT),
}


class BoardViewerOptions(JlcBaseModel):
    """Configuration options for generating interactive 2D PCB viewer data and HTML5 output."""

    title: str | None = None
    output_path: str | Path | None = None
    include_clipped_pours: bool = True
    include_removed_islands: bool = True
    include_drc: bool = True
    include_dfm: bool = True
    fab_tier: Literal["standard", "precision"] = "standard"
    board_thickness_mm: float = 1.6
    solder_mask_expansion_mm: float = 0.0
    include_ratsnest: bool = True
    include_silkscreen_vectors: bool = True
    use_system_font: bool = True
    overwrite: bool = False

    @field_validator("title", mode="before")
    @classmethod
    def _validate_title(cls, value: Any) -> str | None:
        if value is None:
            return None
        return require_non_empty_str(value, "title")

    @field_validator("output_path", mode="before")
    @classmethod
    def _validate_output_path(cls, value: Any) -> str | Path | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (str, Path)):
            raise ValidationError(
                f"output_path must be a str or Path, got {type(value).__name__}",
                details={"field": "output_path"},
            )
        text = str(value)
        if "\x00" in text:
            raise ValidationError(
                "output_path cannot contain null bytes",
                details={"field": "output_path"},
            )
        require_non_empty_str(text, "output_path")
        return value

    @field_validator("fab_tier", mode="before")
    @classmethod
    def _validate_fab_tier(cls, value: Any) -> str:
        if not isinstance(value, str) or value not in ("standard", "precision"):
            raise ValidationError(
                f"fab_tier must be 'standard' or 'precision', got {value!r}",
                details={"field": "fab_tier"},
            )
        return value

    @field_validator("board_thickness_mm", mode="before")
    @classmethod
    def _validate_board_thickness(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "board_thickness_mm")

    @field_validator("solder_mask_expansion_mm", mode="before")
    @classmethod
    def _validate_solder_mask_expansion(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "solder_mask_expansion_mm")


class BoardViewerSummary(JlcBaseModel):
    """Summary metrics produced alongside interactive HTML5 PCB viewer data."""

    board_name: str
    board_uuid: str
    title: str
    copper_layers: int
    bbox: BBox | None = None
    outline_points: int = 0
    cutout_count: int = 0
    keepout_count: int = 0
    component_count: int = 0
    pad_count: int = 0
    track_count: int = 0
    arc_count: int = 0
    via_count: int = 0
    hole_count: int = 0
    pour_count: int = 0
    clipped_face_count: int = 0
    removed_island_count: int = 0
    thermal_spoke_count: int = 0
    silkscreen_text_count: int = 0
    ratsnest_count: int = 0
    net_count: int = 0
    drc_errors: int = 0
    drc_warnings: int = 0
    dfm_errors: int = 0
    dfm_warnings: int = 0
    recommended_fab_tier: str | None = None
    output_path: str | None = None
    html_bytes: int = 0


class _BBoxTracker:
    """Mutable bounding box accumulator in mm."""

    def __init__(self) -> None:
        self.min_x = math.inf
        self.min_y = math.inf
        self.max_x = -math.inf
        self.max_y = -math.inf
        self.has_points = False

    def add_point(self, x: float, y: float, pad: float = 0.0) -> None:
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(pad)):
            return
        self.min_x = min(self.min_x, x - pad)
        self.min_y = min(self.min_y, y - pad)
        self.max_x = max(self.max_x, x + pad)
        self.max_y = max(self.max_y, y + pad)
        self.has_points = True

    def add_points(self, pts: list[list[float]], pad: float = 0.0) -> None:
        for pt in pts:
            self.add_point(pt[0], pt[1], pad=pad)

    def to_bbox(self) -> BBox | None:
        if not self.has_points:
            return None
        return BBox(
            min_x=float(self.min_x),
            min_y=float(self.min_y),
            max_x=float(self.max_x),
            max_y=float(self.max_y),
        )


def _normalize_dfm_layer_id(layer_str: str | None, file_str: str | None) -> int | None:
    """Normalize DeepDfmIssue layer or Gerber filename to canonical PCB_LayerId int."""
    for candidate in (layer_str, file_str):
        if not candidate:
            continue
        cleaned = candidate.strip()
        if not cleaned:
            continue
        if cleaned.lstrip("+-").isdigit():
            return int(cleaned)
        low = cleaned.lower()
        if low in _DFM_LAYER_NAME_MAP:
            return _DFM_LAYER_NAME_MAP[low]
        ext = Path(low).suffix.lstrip(".")
        if ext in _DFM_LAYER_NAME_MAP:
            return _DFM_LAYER_NAME_MAP[ext]
        for key, lid in _DFM_LAYER_NAME_MAP.items():
            if len(key) >= 4 and key in low:
                return lid
    return None


def _build_pad_record(
    board: PCB_Document,
    pad: PCB_PrimitivePad,
    center: Point2D,
    rotation_deg: float,
    designator: str | None,
    solder_mask_expansion_mm: float,
) -> dict[str, Any]:
    """Serialize a pad primitive (component or standalone) with exact geometry vertices."""
    layers = sorted(board._pad_copper_layers(pad))
    is_square_round = pad.shape == PadShape.ROUND and abs(pad.width - pad.height) <= 1e-6
    vertices: list[list[float]]
    if is_square_round:
        vertices = []
    elif pad.shape == PadShape.OVAL:
        oval_pts = _oval_capsule_vertices(
            center.x, center.y, pad.width, pad.height, rotation_deg, arc_segments=12
        )
        vertices = [[float(p.x), float(p.y)] for p in oval_pts]
    else:
        # RECT, POLYGON, and non-square ROUND render as rotated rectangles
        rect_pts = _rot_rect_vertices(
            center.x, center.y, pad.width, pad.height, rotation_deg
        )
        vertices = [[float(p.x), float(p.y)] for p in rect_pts]

    mask_exp = 0.0 if pad.pad_type == PadType.NPTH else float(solder_mask_expansion_mm)
    has_paste = (
        pad.pad_type == PadType.SMD
        and pad.layer in (int(PCB_LayerId.TOP_LAYER), int(PCB_LayerId.BOTTOM_LAYER))
    )

    return {
        "uuid": pad.uuid,
        "pad_number": pad.pad_number,
        "shape": pad.shape.value,
        "pad_type": pad.pad_type.value,
        "layer": int(pad.layer),
        "layers": layers,
        "x": float(center.x),
        "y": float(center.y),
        "width": float(pad.width),
        "height": float(pad.height),
        "drill_diameter": float(pad.drill_diameter),
        "rotation": float(rotation_deg),
        "net_name": pad.net_name,
        "component_uuid": pad.component_uuid,
        "designator": designator,
        "mask_expansion_mm": mask_exp,
        "has_paste": has_paste,
        "vertices": vertices,
    }


def _track_pad_record_bbox(tracker: _BBoxTracker, pad_rec: dict[str, Any]) -> None:
    verts = pad_rec["vertices"]
    if verts:
        tracker.add_points(verts)
    else:
        tracker.add_point(pad_rec["x"], pad_rec["y"], pad=pad_rec["width"] * 0.5)


def build_board_viewer_data(
    board: PCB_Document,
    options: BoardViewerOptions | None = None,
    *,
    lib_registry: LIB_LibrariesList | None = None,
) -> dict[str, Any]:
    """Extract a complete, JSON-serializable viewer payload from a PCB_Document."""
    if not isinstance(board, PCB_Document):
        raise ValidationError("board must be a PCB_Document instance")
    if options is not None and not isinstance(options, BoardViewerOptions):
        raise ValidationError("options must be a BoardViewerOptions instance or None")

    opts = options if options is not None else BoardViewerOptions()
    title = opts.title if opts.title is not None else f"{board.name} — jlceda PCB Viewer"

    board_tracker = _BBoxTracker()

    stackup: list[dict[str, Any]] = []
    for layer_def in board.layer_stack.list_layers(copper_only=False):
        color, vis, opacity = _LAYER_STYLE_MAP.get(layer_def.layer_id, _FALLBACK_LAYER_STYLE)
        stackup.append(
            {
                "layer_id": int(layer_def.layer_id),
                "name": layer_def.name,
                "layer_type": layer_def.layer_type,
                "copper_oz": float(layer_def.copper_oz),
                "thickness_mm": float(layer_def.thickness_mm),
                "enabled": bool(layer_def.enabled),
                "is_copper": bool(board.layer_stack.is_copper_layer(layer_def.layer_id)),
                "default_color": color,
                "default_visible": vis,
                "default_opacity": opacity,
            }
        )

    outline_pts = [[float(p.x), float(p.y)] for p in board.get_board_outline()]
    board_tracker.add_points(outline_pts)

    cutouts: list[dict[str, Any]] = []
    keepouts: list[dict[str, Any]] = []
    regions: list[dict[str, Any]] = []
    components: list[dict[str, Any]] = []
    pads: list[dict[str, Any]] = []
    tracks: list[dict[str, Any]] = []
    arcs: list[dict[str, Any]] = []
    vias: list[dict[str, Any]] = []
    holes: list[dict[str, Any]] = []
    pours: list[dict[str, Any]] = []
    texts: list[dict[str, Any]] = []

    raw_pours: list[PCB_PrimitivePour] = []
    raw_texts: list[PCB_PrimitiveText] = []
    raw_components: list[PCB_PrimitiveComponent] = []

    for prim in board.list_primitives():
        if isinstance(prim, PCB_PrimitiveRegion):
            pts = [[float(p.x), float(p.y)] for p in prim.points]
            board_tracker.add_points(pts)
            if prim.region_type == "CUTOUT":
                cutouts.append({"uuid": prim.uuid, "layer": int(prim.layer), "points": pts})
            elif prim.region_type == "KEEPOUT":
                keepouts.append({"uuid": prim.uuid, "layer": int(prim.layer), "points": pts})
            else:
                regions.append(
                    {
                        "uuid": prim.uuid,
                        "layer": int(prim.layer),
                        "region_type": prim.region_type,
                        "points": pts,
                    }
                )

        elif isinstance(prim, PCB_PrimitiveComponent):
            raw_components.append(prim)
            comp_tracker = _BBoxTracker()
            for pad in prim.pads:
                w_pos = prim.world_pad_position(pad.pad_number)
                w_rot = prim.world_pad_rotation(pad)
                pad_rec = _build_pad_record(
                    board,
                    pad,
                    w_pos,
                    w_rot,
                    prim.designator,
                    opts.solder_mask_expansion_mm,
                )
                pads.append(pad_rec)
                _track_pad_record_bbox(comp_tracker, pad_rec)
                _track_pad_record_bbox(board_tracker, pad_rec)
            comp_bbox = comp_tracker.to_bbox()
            components.append(
                {
                    "uuid": prim.uuid,
                    "designator": prim.designator,
                    "name": prim.name,
                    "value": prim.value,
                    "lcsc_part": prim.lcsc_part,
                    "layer": int(prim.layer),
                    "x": float(prim.x),
                    "y": float(prim.y),
                    "rotation": float(prim.rotation),
                    "locked": bool(prim.locked),
                    "pad_count": len(prim.pads),
                    "bbox": comp_bbox.model_dump(mode="json") if comp_bbox is not None else None,
                }
            )

        elif isinstance(prim, PCB_PrimitivePad):
            pos = Point2D(x=prim.x, y=prim.y)
            pad_rec = _build_pad_record(
                board,
                prim,
                pos,
                prim.rotation,
                None,
                opts.solder_mask_expansion_mm,
            )
            pads.append(pad_rec)
            _track_pad_record_bbox(board_tracker, pad_rec)

        elif isinstance(prim, PCB_PrimitiveLine):
            r_half = prim.width * 0.5
            board_tracker.add_point(prim.start.x, prim.start.y, pad=r_half)
            board_tracker.add_point(prim.end.x, prim.end.y, pad=r_half)
            tracks.append(
                {
                    "uuid": prim.uuid,
                    "layer": int(prim.layer),
                    "x1": float(prim.start.x),
                    "y1": float(prim.start.y),
                    "x2": float(prim.end.x),
                    "y2": float(prim.end.y),
                    "width": float(prim.width),
                    "net_name": prim.net_name,
                }
            )

        elif isinstance(prim, PCB_PrimitiveArc):
            poly = arc_to_polyline(
                prim.center, prim.radius, prim.start_angle, prim.end_angle, segments=24
            )
            pts = [[float(p.x), float(p.y)] for p in poly]
            board_tracker.add_points(pts, pad=prim.width * 0.5)
            arcs.append(
                {
                    "uuid": prim.uuid,
                    "layer": int(prim.layer),
                    "cx": float(prim.center.x),
                    "cy": float(prim.center.y),
                    "radius": float(prim.radius),
                    "start_angle": float(prim.start_angle),
                    "end_angle": float(prim.end_angle),
                    "width": float(prim.width),
                    "net_name": prim.net_name,
                    "points": pts,
                }
            )

        elif isinstance(prim, PCB_PrimitiveVia):
            board_tracker.add_point(prim.x, prim.y, pad=prim.diameter * 0.5)
            via_layers = sorted(
                board.layer_stack.copper_layers_between(prim.start_layer, prim.end_layer)
            )
            active_cu = set(board.layer_stack.active_copper_layer_ids())
            vias.append(
                {
                    "uuid": prim.uuid,
                    "x": float(prim.x),
                    "y": float(prim.y),
                    "diameter": float(prim.diameter),
                    "drill_diameter": float(prim.drill_diameter),
                    "start_layer": int(prim.start_layer),
                    "end_layer": int(prim.end_layer),
                    "layers": via_layers,
                    "is_through": set(via_layers) == active_cu,
                    "net_name": prim.net_name,
                }
            )

        elif isinstance(prim, PCB_PrimitiveHole):
            board_tracker.add_point(prim.x, prim.y, pad=prim.diameter * 0.5)
            holes.append(
                {
                    "uuid": prim.uuid,
                    "x": float(prim.x),
                    "y": float(prim.y),
                    "diameter": float(prim.diameter),
                    "plated": bool(prim.plated),
                }
            )

        elif isinstance(prim, PCB_PrimitivePour):
            raw_pours.append(prim)

        elif isinstance(prim, PCB_PrimitiveText):
            raw_texts.append(prim)

    # Copper pours (sorted outermost first by area for consistent painting)
    raw_pours.sort(key=lambda p: polygon_area(p.points), reverse=True)
    for pour in raw_pours:
        raw_pts = [[float(p.x), float(p.y)] for p in pour.points]
        board_tracker.add_points(raw_pts)
        is_cu = board.layer_stack.is_copper_layer(pour.layer)
        if opts.include_clipped_pours and is_cu:
            clip_res = clip_pour(
                board,
                pour,
                remove_islands=True,
                clip_to_outline=True,
            )
            kept_faces = [
                {
                    "outer": [[float(p.x), float(p.y)] for p in face.outer],
                    "holes": [
                        [[float(p.x), float(p.y)] for p in hole] for hole in face.holes
                    ],
                    "area_mm2": float(face.area_mm2),
                    "connected_to_net": bool(face.connected_to_net),
                    "anchor_uuids": list(face.anchor_uuids),
                }
                for face in sorted(
                    clip_res.kept_faces, key=lambda f: f.area_mm2, reverse=True
                )
            ]
            removed_islands = (
                [
                    {
                        "outer": [[float(p.x), float(p.y)] for p in face.outer],
                        "holes": [
                            [[float(p.x), float(p.y)] for p in hole] for hole in face.holes
                        ],
                        "area_mm2": float(face.area_mm2),
                        "connected_to_net": bool(face.connected_to_net),
                        "anchor_uuids": list(face.anchor_uuids),
                    }
                    for face in clip_res.removed_islands
                ]
                if opts.include_removed_islands
                else []
            )
            thermal_spokes = [
                {
                    "pad_uuid": sp.pad_uuid,
                    "x1": float(sp.start.x),
                    "y1": float(sp.start.y),
                    "x2": float(sp.end.x),
                    "y2": float(sp.end.y),
                    "width_mm": float(sp.width_mm),
                    "angle_deg": float(sp.angle_deg),
                    "kept": bool(sp.kept),
                    "blocked_reason": sp.blocked_reason,
                }
                for sp in clip_res.thermal_spokes
            ]
            pours.append(
                {
                    "uuid": pour.uuid,
                    "layer": int(pour.layer),
                    "net_name": pour.net_name,
                    "clearance_mm": float(pour.clearance_mm),
                    "thermal_relief": bool(pour.thermal_relief),
                    "priority": int(pour.priority),
                    "raw_points": raw_pts,
                    "clipped": True,
                    "kept_faces": kept_faces,
                    "removed_islands": removed_islands,
                    "thermal_spokes": thermal_spokes,
                    "warnings": list(clip_res.warnings),
                }
            )
        else:
            pours.append(
                {
                    "uuid": pour.uuid,
                    "layer": int(pour.layer),
                    "net_name": pour.net_name,
                    "clearance_mm": float(pour.clearance_mm),
                    "thermal_relief": bool(pour.thermal_relief),
                    "priority": int(pour.priority),
                    "raw_points": raw_pts,
                    "clipped": False,
                    "kept_faces": [
                        {
                            "outer": raw_pts,
                            "holes": [],
                            "area_mm2": float(polygon_area(pour.points)),
                            "connected_to_net": True,
                            "anchor_uuids": [],
                        }
                    ],
                    "removed_islands": [],
                    "thermal_spokes": [],
                    "warnings": [],
                }
            )

    # Vector silkscreen / documentation text polylines
    if opts.include_silkscreen_vectors:
        for txt in raw_texts:
            polylines_raw = render_text_polylines(
                txt.text,
                txt.x,
                txt.y,
                txt.height,
                rotation_deg=txt.rotation,
                mirrored=txt.mirrored,
                use_system_font=opts.use_system_font,
            )
            polylines = [
                [[float(p.x), float(p.y)] for p in poly]
                for poly in polylines_raw
                if len(poly) >= 2
            ]
            texts.append(
                {
                    "uuid": txt.uuid,
                    "layer": int(txt.layer),
                    "text": txt.text,
                    "x": float(txt.x),
                    "y": float(txt.y),
                    "height": float(txt.height),
                    "stroke_width": float(txt.stroke_width),
                    "rotation": float(txt.rotation),
                    "mirrored": bool(txt.mirrored),
                    "source": "primitive",
                    "designator": None,
                    "polylines": polylines,
                }
            )

        for comp in raw_components:
            is_bottom = comp.layer == int(PCB_LayerId.BOTTOM_LAYER)
            silk_layer = (
                int(PCB_LayerId.BOTTOM_SILK) if is_bottom else int(PCB_LayerId.TOP_SILK)
            )
            polylines_raw = render_text_polylines(
                comp.designator,
                comp.x,
                comp.y,
                0.8,
                rotation_deg=comp.rotation,
                mirrored=is_bottom,
                use_system_font=opts.use_system_font,
            )
            polylines = [
                [[float(p.x), float(p.y)] for p in poly]
                for poly in polylines_raw
                if len(poly) >= 2
            ]
            texts.append(
                {
                    "uuid": f"{comp.uuid}_silk",
                    "layer": silk_layer,
                    "text": comp.designator,
                    "x": float(comp.x),
                    "y": float(comp.y),
                    "height": 0.8,
                    "stroke_width": 0.12,
                    "rotation": float(comp.rotation),
                    "mirrored": is_bottom,
                    "source": "component_designator",
                    "designator": comp.designator,
                    "polylines": polylines,
                }
            )

    # Ratsnest airwires
    ratsnest: list[dict[str, Any]] = []
    if opts.include_ratsnest:
        for aw in board.compute_ratsnest():
            fx, fy = aw["from_pos"]
            tx, ty = aw["to_pos"]
            ratsnest.append(
                {
                    "net_name": aw["net_name"],
                    "from_pos": [float(fx), float(fy)],
                    "to_pos": [float(tx), float(ty)],
                    "from_designator": aw["from_designator"],
                    "from_pad": aw["from_pad"],
                    "to_designator": aw["to_designator"],
                    "to_pad": aw["to_pad"],
                    "length_mm": float(aw["length_mm"]),
                }
            )

    # Net summary table
    net_names: set[str] = {n.name for n in board.list_nets()}
    for pad_rec in pads:
        if pad_rec["net_name"] and pad_rec["pad_type"] != PadType.NPTH.value:
            net_names.add(pad_rec["net_name"])
    for tr in tracks:
        if tr["net_name"]:
            net_names.add(tr["net_name"])
    for arc in arcs:
        if arc["net_name"]:
            net_names.add(arc["net_name"])
    for via in vias:
        if via["net_name"]:
            net_names.add(via["net_name"])
    for pour_rec in pours:
        if pour_rec["net_name"]:
            net_names.add(pour_rec["net_name"])
    for aw in ratsnest:
        if aw["net_name"]:
            net_names.add(aw["net_name"])

    nets_map: dict[str, dict[str, Any]] = {
        name: {
            "name": name,
            "pad_count": 0,
            "track_count": 0,
            "via_count": 0,
            "pour_count": 0,
            "airwire_count": 0,
        }
        for name in sorted(net_names)
    }
    for pad_rec in pads:
        nn = pad_rec["net_name"]
        if nn and nn in nets_map and pad_rec["pad_type"] != PadType.NPTH.value:
            nets_map[nn]["pad_count"] += 1
    for tr in tracks:
        nn = tr["net_name"]
        if nn and nn in nets_map:
            nets_map[nn]["track_count"] += 1
    for arc in arcs:
        nn = arc["net_name"]
        if nn and nn in nets_map:
            nets_map[nn]["track_count"] += 1
    for via in vias:
        nn = via["net_name"]
        if nn and nn in nets_map:
            nets_map[nn]["via_count"] += 1
    for pour_rec in pours:
        nn = pour_rec["net_name"]
        if nn and nn in nets_map:
            nets_map[nn]["pour_count"] += 1
    for aw in ratsnest:
        nn = aw["net_name"]
        if nn and nn in nets_map:
            nets_map[nn]["airwire_count"] += 1
    nets = [nets_map[name] for name in sorted(nets_map.keys())]

    # DRC Overlay
    if opts.include_drc:
        drc_report = PCB_DRC().check(board, raise_on_error=False)
        drc_payload = {
            "enabled": True,
            "passed": bool(drc_report.passed),
            "error_count": int(drc_report.error_count),
            "warning_count": int(drc_report.warning_count),
            "info_count": int(drc_report.info_count),
            "violations": [
                {
                    "rule_id": v.rule_id,
                    "severity": v.severity.value,
                    "message": v.message,
                    "layer": int(v.layer) if v.layer is not None else None,
                    "layer_id": int(v.layer) if v.layer is not None else None,
                    "net_name": v.net_name,
                    "primitive_uuids": list(v.primitive_uuids),
                    "location": (
                        [float(v.location.x), float(v.location.y)]
                        if v.location is not None
                        else None
                    ),
                }
                for v in drc_report.violations
            ],
        }
    else:
        drc_payload = {
            "enabled": False,
            "passed": True,
            "error_count": 0,
            "warning_count": 0,
            "info_count": 0,
            "violations": [],
        }

    # Deep DFM Overlay
    recommended_fab_tier: str | None = None
    if opts.include_dfm:
        profile = (
            FabCapabilityProfile.precision(board_thickness_mm=opts.board_thickness_mm)
            if opts.fab_tier == "precision"
            else FabCapabilityProfile.standard(board_thickness_mm=opts.board_thickness_mm)
        )
        dfm_report = PCB_DfmReviewer(profile=profile).review_prototype(
            board,
            lib_registry=lib_registry,
            solder_mask_expansion_mm=opts.solder_mask_expansion_mm,
        )
        recommended_fab_tier = dfm_report.summary.recommended_fab_tier.value
        dfm_issues: list[dict[str, Any]] = []
        for iss in dfm_report.issues:
            assert isinstance(iss, DeepDfmIssue)
            dfm_issues.append(
                {
                    "code": iss.code,
                    "severity": iss.severity,
                    "category": iss.category,
                    "file": iss.file,
                    "layer": iss.layer,
                    "layer_id": _normalize_dfm_layer_id(iss.layer, iss.file),
                    "location": (
                        [float(iss.location.x), float(iss.location.y)]
                        if iss.location is not None
                        else None
                    ),
                    "measured_mm": (
                        float(iss.measured_mm) if iss.measured_mm is not None else None
                    ),
                    "limit_mm": (
                        float(iss.limit_mm) if iss.limit_mm is not None else None
                    ),
                    "message": iss.message,
                    "recommendation": iss.recommendation,
                }
            )
        dfm_payload = {
            "enabled": True,
            "passed": bool(dfm_report.passed),
            "profile_name": dfm_report.profile_name,
            "recommended_fab_tier": recommended_fab_tier,
            "error_count": int(dfm_report.summary.error_count),
            "warning_count": int(dfm_report.summary.warning_count),
            "info_count": int(dfm_report.summary.info_count),
            "issues": dfm_issues,
        }
    else:
        dfm_payload = {
            "enabled": False,
            "passed": True,
            "profile_name": opts.fab_tier,
            "recommended_fab_tier": None,
            "error_count": 0,
            "warning_count": 0,
            "info_count": 0,
            "issues": [],
        }

    board_bbox = board_tracker.to_bbox()
    clipped_face_count = sum(len(p["kept_faces"]) for p in pours)
    removed_island_count = sum(len(p["removed_islands"]) for p in pours)
    thermal_spoke_count = sum(
        1 for p in pours for sp in p["thermal_spokes"] if sp["kept"]
    )

    summary = BoardViewerSummary(
        board_name=board.name,
        board_uuid=board.doc_uuid,
        title=title,
        copper_layers=board.copper_layers,
        bbox=board_bbox,
        outline_points=len(outline_pts),
        cutout_count=len(cutouts),
        keepout_count=len(keepouts),
        component_count=len(components),
        pad_count=len(pads),
        track_count=len(tracks),
        arc_count=len(arcs),
        via_count=len(vias),
        hole_count=len(holes),
        pour_count=len(pours),
        clipped_face_count=clipped_face_count,
        removed_island_count=removed_island_count,
        thermal_spoke_count=thermal_spoke_count,
        silkscreen_text_count=len(texts),
        ratsnest_count=len(ratsnest),
        net_count=len(nets),
        drc_errors=int(drc_payload["error_count"]),
        drc_warnings=int(drc_payload["warning_count"]),
        dfm_errors=int(dfm_payload["error_count"]),
        dfm_warnings=int(dfm_payload["warning_count"]),
        recommended_fab_tier=recommended_fab_tier,
        output_path=None,
        html_bytes=0,
    )

    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "title": title,
        "board": {
            "name": board.name,
            "uuid": board.doc_uuid,
            "copper_layers": board.copper_layers,
            "bbox": board_bbox.model_dump(mode="json") if board_bbox is not None else None,
        },
        "stackup": stackup,
        "outline": outline_pts,
        "cutouts": cutouts,
        "keepouts": keepouts,
        "regions": regions,
        "components": components,
        "pads": pads,
        "tracks": tracks,
        "arcs": arcs,
        "vias": vias,
        "holes": holes,
        "pours": pours,
        "texts": texts,
        "ratsnest": ratsnest,
        "nets": nets,
        "drc": drc_payload,
        "dfm": dfm_payload,
        "summary": summary.model_dump(mode="json"),
    }

    try:
        json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ExportError(
            f"Viewer payload contains non-JSON-serializable or non-finite values: {exc}"
        ) from exc

    return payload


def _safe_json_for_script(payload: dict[str, Any]) -> str:
    """Serialize payload with allow_nan=False and escape characters unsafe in <script>."""
    raw = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__</title>
<style>
  :root {
    --bg: #0b0f17;
    --panel: #111827;
    --panel-alt: #161f30;
    --border: #243044;
    --text: #e5e7eb;
    --muted: #9ca3af;
    --accent: #38bdf8;
    --accent-bg: rgba(56, 189, 248, 0.14);
    --ok: #10b981;
    --warn: #f59e0b;
    --err: #ef4444;
    --font-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --font-sans: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    background: var(--bg);
    color: var(--text);
    font-family: var(--font-sans);
    font-size: 13px;
    overflow: hidden;
  }
  .app {
    display: grid;
    grid-template-rows: 48px 1fr;
    height: 100vh;
    width: 100vw;
  }
  .topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 0 14px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
    overflow-x: auto;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }
  .brand-tag {
    background: var(--accent-bg);
    color: var(--accent);
    border: 1px solid rgba(56, 189, 248, 0.35);
    padding: 2px 7px;
    border-radius: 4px;
    font-family: var(--font-mono);
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.04em;
    flex-shrink: 0;
  }
  .brand-title {
    font-weight: 600;
    font-size: 14px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .toolbar-controls {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-shrink: 0;
  }
  .btn {
    background: var(--panel-alt);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 5px;
    padding: 5px 10px;
    font-size: 12px;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    white-space: nowrap;
  }
  .btn:hover:not(:disabled) {
    border-color: var(--accent);
    color: #fff;
  }
  .btn.active {
    background: var(--accent-bg);
    border-color: var(--accent);
    color: var(--accent);
  }
  .btn:disabled {
    opacity: 0.45;
    cursor: not-allowed;
  }
  .pill {
    padding: 3px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    font-family: var(--font-mono);
    border: 1px solid var(--border);
    background: var(--panel-alt);
    white-space: nowrap;
  }
  .pill.ok { color: var(--ok); border-color: rgba(16, 185, 129, 0.4); }
  .pill.warn { color: var(--warn); border-color: rgba(245, 158, 11, 0.4); }
  .pill.err { color: var(--err); border-color: rgba(239, 68, 68, 0.4); }
  .workspace {
    display: grid;
    grid-template-columns: 270px 1fr 330px;
    min-height: 0;
    min-width: 0;
  }
  .sidebar {
    background: var(--panel);
    border-right: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    min-height: 0;
    overflow: hidden;
  }
  .sidebar.right {
    border-right: none;
    border-left: 1px solid var(--border);
  }
  .section {
    display: flex;
    flex-direction: column;
    min-height: 0;
    border-bottom: 1px solid var(--border);
  }
  .section.grow {
    flex: 1 1 0;
  }
  .section-head {
    padding: 9px 12px;
    background: var(--panel-alt);
    border-bottom: 1px solid var(--border);
    font-size: 11px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .section-body {
    padding: 8px 10px;
    overflow-y: auto;
    min-height: 0;
  }
  .layer-row {
    display: grid;
    grid-template-columns: 18px 12px 1fr 68px;
    align-items: center;
    gap: 6px;
    padding: 4px 2px;
    font-size: 12px;
  }
  .swatch {
    width: 11px;
    height: 11px;
    border-radius: 3px;
    border: 1px solid rgba(255,255,255,0.25);
  }
  .layer-name {
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .slider {
    width: 68px;
    accent-color: var(--accent);
    cursor: pointer;
  }
  .overlay-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 4px 8px;
    padding-top: 6px;
    border-top: 1px dashed var(--border);
    margin-top: 6px;
    font-size: 11px;
  }
  .overlay-grid label {
    display: flex;
    align-items: center;
    gap: 5px;
    cursor: pointer;
    color: var(--text);
  }
  .search-input {
    width: 100%;
    background: var(--bg);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 5px;
    padding: 6px 8px;
    font-size: 12px;
    margin-bottom: 6px;
    outline: none;
  }
  .search-input:focus {
    border-color: var(--accent);
  }
  .net-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 5px 7px;
    border-radius: 4px;
    cursor: pointer;
    font-family: var(--font-mono);
    font-size: 11px;
    border: 1px solid transparent;
  }
  .net-item:hover {
    background: var(--panel-alt);
  }
  .net-item.active {
    background: var(--accent-bg);
    border-color: rgba(56, 189, 248, 0.45);
    color: #fff;
  }
  .net-meta {
    color: var(--muted);
    font-size: 10px;
  }
  .canvas-stage {
    position: relative;
    background: radial-gradient(circle at center, #111927 0%, #070b12 100%);
    min-width: 0;
    min-height: 0;
    overflow: hidden;
  }
  canvas {
    display: block;
    width: 100%;
    height: 100%;
    cursor: grab;
  }
  canvas.panning { cursor: grabbing; }
  canvas.measuring { cursor: crosshair; }
  .hud-bottom {
    position: absolute;
    left: 12px;
    right: 12px;
    bottom: 10px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    pointer-events: none;
  }
  .hud-card {
    background: rgba(17, 24, 39, 0.88);
    border: 1px solid var(--border);
    backdrop-filter: blur(6px);
    padding: 5px 10px;
    border-radius: 6px;
    font-family: var(--font-mono);
    font-size: 11px;
    color: var(--text);
    pointer-events: auto;
    display: flex;
    align-items: center;
    gap: 12px;
  }
  .inspector-kv {
    display: grid;
    grid-template-columns: 96px 1fr;
    gap: 4px 8px;
    font-size: 12px;
  }
  .inspector-k {
    color: var(--muted);
    font-family: var(--font-mono);
    font-size: 11px;
  }
  .inspector-v {
    word-break: break-word;
    font-family: var(--font-mono);
    font-size: 11px;
  }
  .tabs {
    display: flex;
    gap: 4px;
    padding: 6px 10px;
    border-bottom: 1px solid var(--border);
    background: var(--panel);
  }
  .tab {
    background: var(--panel-alt);
    border: 1px solid var(--border);
    color: var(--muted);
    border-radius: 4px;
    padding: 3px 8px;
    font-size: 11px;
    cursor: pointer;
  }
  .tab.active {
    background: var(--accent-bg);
    border-color: var(--accent);
    color: var(--accent);
    font-weight: 600;
  }
  .issue-card {
    background: var(--panel-alt);
    border: 1px solid var(--border);
    border-left: 3px solid var(--muted);
    border-radius: 5px;
    padding: 7px 9px;
    margin-bottom: 7px;
    font-size: 12px;
  }
  .issue-card.ERROR { border-left-color: var(--err); }
  .issue-card.WARNING { border-left-color: var(--warn); }
  .issue-card.INFO { border-left-color: var(--accent); }
  .issue-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    margin-bottom: 4px;
  }
  .issue-badges {
    display: flex;
    align-items: center;
    gap: 4px;
    flex-wrap: wrap;
  }
  .badge {
    font-family: var(--font-mono);
    font-size: 10px;
    font-weight: 700;
    padding: 1px 5px;
    border-radius: 3px;
    background: rgba(255,255,255,0.08);
  }
  .badge.ERROR { background: rgba(239, 68, 68, 0.2); color: #fca5a5; }
  .badge.WARNING { background: rgba(245, 158, 11, 0.2); color: #fcd34d; }
  .badge.INFO { background: rgba(56, 189, 248, 0.2); color: #7dd3fc; }
  .issue-msg {
    color: var(--text);
    line-height: 1.4;
    margin-bottom: 4px;
  }
  .issue-rec {
    color: var(--muted);
    font-size: 11px;
    line-height: 1.35;
  }
  .empty-note {
    color: var(--muted);
    font-size: 12px;
    padding: 8px 2px;
  }
</style>
</head>
<body>
<div class="app">
  <header class="topbar">
    <div class="brand">
      <span class="brand-tag">JLCEDA 2D</span>
      <span id="board-title" class="brand-title">PCB Viewer</span>
      <span id="summary-badges" style="display:flex;gap:6px;align-items:center;"></span>
    </div>
    <div class="toolbar-controls">
      <button id="btn-fit" class="btn" title="Fit to Board (F)">Fit (F)</button>
      <button id="btn-zoom-in" class="btn" title="Zoom In (+)">+</button>
      <button id="btn-zoom-out" class="btn" title="Zoom Out (-)">-</button>
      <button id="btn-flip" class="btn" title="Flip Top / Bottom Mirror (B)">View: TOP (B)</button>
      <button id="btn-ruler" class="btn" title="2-Point Distance Ruler (M)">Ruler (M)</button>
      <button id="btn-ruler-clear" class="btn" style="display:none;">Clear Ruler</button>
    </div>
  </header>

  <main class="workspace">
    <aside class="sidebar">
      <div class="section" style="max-height:56%;">
        <div class="section-head">
          <span>Layers &amp; Overlays</span>
          <span style="display:flex;gap:4px;">
            <button id="btn-layers-all" class="btn" style="padding:2px 6px;font-size:10px;">All</button>
            <button id="btn-layers-top" class="btn" style="padding:2px 6px;font-size:10px;">Top</button>
            <button id="btn-layers-bot" class="btn" style="padding:2px 6px;font-size:10px;">Bot</button>
          </span>
        </div>
        <div class="section-body">
          <div id="layer-list"></div>
          <div class="overlay-grid">
            <label><input type="checkbox" id="ov-pours" checked> Clipped Pours</label>
            <label><input type="checkbox" id="ov-spokes" checked> Thermal Spokes</label>
            <label><input type="checkbox" id="ov-islands" checked> Dead Islands</label>
            <label><input type="checkbox" id="ov-ratsnest" checked> Ratsnest</label>
            <label><input type="checkbox" id="ov-drills" checked> Drills/Holes</label>
            <label><input type="checkbox" id="ov-issues" checked> DRC/DFM Pins</label>
          </div>
        </div>
      </div>

      <div class="section grow">
        <div class="section-head">
          <span>Nets (<span id="net-count">0</span>)</span>
          <button id="btn-clear-net" class="btn" style="padding:2px 6px;font-size:10px;">Clear</button>
        </div>
        <div class="section-body">
          <input id="net-search" class="search-input" type="text" placeholder="Filter nets...">
          <div id="net-list"></div>
        </div>
      </div>
    </aside>

    <section class="canvas-stage">
      <canvas id="pcb-canvas"></canvas>
      <div class="hud-bottom">
        <div class="hud-card">
          <span id="coord-readout">X: 0.000 mm &nbsp; Y: 0.000 mm</span>
          <span id="zoom-readout">Zoom: 1.0x</span>
        </div>
        <div id="ruler-hud" class="hud-card" style="display:none;"></div>
      </div>
    </section>

    <aside class="sidebar right">
      <div class="section" style="max-height:42%;">
        <div class="section-head">
          <span>Inspector</span>
          <span id="inspector-kind" style="font-family:var(--font-mono);color:var(--accent);">None</span>
        </div>
        <div id="inspector-body" class="section-body">
          <div class="empty-note">Click a pad, component, track, via, hole, or pour on the canvas to inspect properties.</div>
        </div>
      </div>

      <div class="section grow">
        <div class="section-head">
          <span>DRC &amp; DFM Diagnostics</span>
          <span id="diag-counts" style="font-family:var(--font-mono);">0</span>
        </div>
        <div class="tabs">
          <button class="tab active" data-filter="ALL">All</button>
          <button class="tab" data-filter="ERROR">Errors</button>
          <button class="tab" data-filter="WARNING">Warnings</button>
          <button class="tab" data-filter="DRC">DRC</button>
          <button class="tab" data-filter="DFM">DFM</button>
        </div>
        <div id="issue-list" class="section-body"></div>
      </div>
    </aside>
  </main>
</div>

<script id="jlceda-viewer-data" type="application/json">__VIEWER_DATA_JSON__</script>
<script>
(function () {
  "use strict";

  const DATA = JSON.parse(document.getElementById("jlceda-viewer-data").textContent || "{}");
  const canvas = document.getElementById("pcb-canvas");
  const ctx = canvas.getContext("2d");

  function escapeHtml(val) {
    if (val === null || val === undefined) return "";
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function hexToRgba(hex, alpha) {
    const clean = String(hex || "#9ca3af").replace("#", "");
    const full = clean.length === 3
      ? clean[0] + clean[0] + clean[1] + clean[1] + clean[2] + clean[2]
      : clean.padEnd(6, "0").slice(0, 6);
    const r = parseInt(full.slice(0, 2), 16) || 0;
    const g = parseInt(full.slice(2, 4), 16) || 0;
    const b = parseInt(full.slice(4, 6), 16) || 0;
    return "rgba(" + r + "," + g + "," + b + "," + Math.max(0, Math.min(1, alpha)) + ")";
  }

  const state = {
    scale: 10,
    panX: 0,
    panY: 0,
    centerX: 0,
    centerY: 0,
    bottomFlip: false,
    dragging: false,
    dragMoved: false,
    lastMouseX: 0,
    lastMouseY: 0,
    mouseWorld: { x: 0, y: 0 },
    activeNet: null,
    selectedItem: null,
    rulerMode: false,
    rulerStart: null,
    rulerEnd: null,
    pulseMarker: null,
    diagFilter: "ALL",
    layers: {},
    overlays: {
      pours: true,
      spokes: true,
      islands: true,
      ratsnest: true,
      drills: true,
      issues: true
    }
  };

  for (const lyr of DATA.stackup || []) {
    state.layers[lyr.layer_id] = {
      def: lyr,
      visible: Boolean(lyr.default_visible),
      opacity: Number(lyr.default_opacity)
    };
  }

  function boardBounds() {
    const b = DATA.board && DATA.board.bbox ? DATA.board.bbox : null;
    if (!b) {
      return { min_x: -10, min_y: -10, max_x: 10, max_y: 10 };
    }
    return {
      min_x: Number(b.min_x),
      min_y: Number(b.min_y),
      max_x: Number(b.max_x),
      max_y: Number(b.max_y)
    };
  }

  function fitToBoard() {
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(100, rect.width || canvas.clientWidth || 800);
    const h = Math.max(100, rect.height || canvas.clientHeight || 600);
    const bb = boardBounds();
    const spanX = Math.max(1.0, bb.max_x - bb.min_x);
    const spanY = Math.max(1.0, bb.max_y - bb.min_y);
    state.centerX = 0.5 * (bb.min_x + bb.max_x);
    state.centerY = 0.5 * (bb.min_y + bb.max_y);
    state.panX = 0;
    state.panY = 0;
    const rawScale = Math.min((w * 0.84) / spanX, (h * 0.84) / spanY);
    state.scale = Number.isFinite(rawScale) && rawScale > 0 ? Math.max(0.2, Math.min(2000, rawScale)) : 10;
    render();
  }

  function worldToScreen(wx, wy) {
    const rect = canvas.getBoundingClientRect();
    const cx = rect.width * 0.5;
    const cy = rect.height * 0.5;
    const flipSign = state.bottomFlip ? -1 : 1;
    const sx = cx + (flipSign * (wx - state.centerX) + state.panX) * state.scale;
    const sy = cy - ((wy - state.centerY) + state.panY) * state.scale;
    return { x: sx, y: sy };
  }

  function screenToWorld(sx, sy) {
    const rect = canvas.getBoundingClientRect();
    const cx = rect.width * 0.5;
    const cy = rect.height * 0.5;
    const flipSign = state.bottomFlip ? -1 : 1;
    const wx = state.centerX + flipSign * ((sx - cx) / state.scale - state.panX);
    const wy = state.centerY + ((cy - sy) / state.scale - state.panY);
    return { x: wx, y: wy };
  }

  function centerOnWorld(wx, wy, layerId) {
    if (!Number.isFinite(wx) || !Number.isFinite(wy)) return;
    if (layerId !== null && layerId !== undefined && state.layers[layerId]) {
      state.layers[layerId].visible = true;
      buildLayerUI();
    }
    const flipSign = state.bottomFlip ? -1 : 1;
    state.panX = -flipSign * (wx - state.centerX);
    state.panY = -(wy - state.centerY);
    if (state.scale < 12) {
      state.scale = 18;
    }
    state.pulseMarker = { x: wx, y: wy, until: performance.now() + 1800 };
    render();
    requestPulseFrame();
  }

  function requestPulseFrame() {
    if (!state.pulseMarker) return;
    if (performance.now() < state.pulseMarker.until) {
      requestAnimationFrame(() => {
        render();
        requestPulseFrame();
      });
    } else {
      state.pulseMarker = null;
      render();
    }
  }

  function isLayerVisible(layerId) {
    const entry = state.layers[layerId];
    return entry ? entry.visible : false;
  }

  function layerStyle(layerId) {
    const entry = state.layers[layerId];
    if (!entry) return { color: "#9ca3af", alpha: 0.75, visible: false };
    return {
      color: entry.def.default_color || "#9ca3af",
      alpha: entry.opacity,
      visible: entry.visible
    };
  }

  function itemAlphaForNet(itemNet, baseAlpha) {
    if (!state.activeNet) return baseAlpha;
    if (itemNet === state.activeNet) return Math.min(1.0, baseAlpha + 0.15);
    return Math.max(0.08, baseAlpha * 0.16);
  }

  function isHighlightedNet(itemNet) {
    return Boolean(state.activeNet && itemNet === state.activeNet);
  }

  function drawPolygonPath(pts) {
    if (!pts || pts.length < 2) return;
    const p0 = worldToScreen(pts[0][0], pts[0][1]);
    ctx.moveTo(p0.x, p0.y);
    for (let i = 1; i < pts.length; i++) {
      const pi = worldToScreen(pts[i][0], pts[i][1]);
      ctx.lineTo(pi.x, pi.y);
    }
    ctx.closePath();
  }

  function drawGrid(w, h) {
    const tl = screenToWorld(0, 0);
    const br = screenToWorld(w, h);
    const minX = Math.min(tl.x, br.x);
    const maxX = Math.max(tl.x, br.x);
    const minY = Math.min(tl.y, br.y);
    const maxY = Math.max(tl.y, br.y);
    let step = 1;
    while (step * state.scale < 24) step *= 2;
    if (step * state.scale > 120 && step >= 2) step /= 2;

    ctx.save();
    ctx.lineWidth = 1;
    ctx.strokeStyle = "rgba(148, 163, 184, 0.08)";
    ctx.beginPath();
    const startX = Math.floor(minX / step) * step;
    for (let gx = startX; gx <= maxX; gx += step) {
      const s = worldToScreen(gx, 0);
      ctx.moveTo(s.x, 0);
      ctx.lineTo(s.x, h);
    }
    const startY = Math.floor(minY / step) * step;
    for (let gy = startY; gy <= maxY; gy += step) {
      const s = worldToScreen(0, gy);
      ctx.moveTo(0, s.y);
      ctx.lineTo(w, s.y);
    }
    ctx.stroke();

    const origin = worldToScreen(0, 0);
    ctx.strokeStyle = "rgba(56, 189, 248, 0.25)";
    ctx.beginPath();
    ctx.moveTo(origin.x - 10, origin.y);
    ctx.lineTo(origin.x + 10, origin.y);
    ctx.moveTo(origin.x, origin.y - 10);
    ctx.lineTo(origin.x, origin.y + 10);
    ctx.stroke();
    ctx.restore();
  }

  function renderPoursForLayer(lid) {
    if (!state.overlays.pours) return;
    const st = layerStyle(lid);
    if (!st.visible) return;

    for (const pour of DATA.pours || []) {
      if (pour.layer !== lid) continue;
      const alpha = itemAlphaForNet(pour.net_name, st.alpha * 0.42);
      const fillColor = isHighlightedNet(pour.net_name) ? "#fde047" : st.color;

      for (const face of pour.kept_faces || []) {
        if (!face.outer || face.outer.length < 3) continue;
        ctx.save();
        ctx.beginPath();
        drawPolygonPath(face.outer);
        for (const hole of face.holes || []) {
          if (hole.length >= 3) drawPolygonPath(hole);
        }
        ctx.fillStyle = hexToRgba(fillColor, alpha);
        ctx.fill("evenodd");
        ctx.lineWidth = Math.max(1, 0.08 * state.scale);
        ctx.strokeStyle = hexToRgba(fillColor, Math.min(1, alpha + 0.35));
        ctx.stroke();
        ctx.restore();
      }

      if (state.overlays.spokes) {
        for (const sp of pour.thermal_spokes || []) {
          if (!sp.kept) continue;
          const a = worldToScreen(sp.x1, sp.y1);
          const b = worldToScreen(sp.x2, sp.y2);
          ctx.save();
          ctx.beginPath();
          ctx.moveTo(a.x, a.y);
          ctx.lineTo(b.x, b.y);
          ctx.lineCap = "round";
          ctx.lineWidth = Math.max(1.2, sp.width_mm * state.scale);
          ctx.strokeStyle = hexToRgba(fillColor, itemAlphaForNet(pour.net_name, st.alpha));
          ctx.stroke();
          ctx.restore();
        }
      }

      if (state.overlays.islands) {
        for (const isl of pour.removed_islands || []) {
          if (!isl.outer || isl.outer.length < 3) continue;
          ctx.save();
          ctx.beginPath();
          drawPolygonPath(isl.outer);
          for (const hole of isl.holes || []) {
            if (hole.length >= 3) drawPolygonPath(hole);
          }
          ctx.fillStyle = "rgba(245, 158, 11, 0.16)";
          ctx.fill("evenodd");
          ctx.setLineDash([4, 3]);
          ctx.lineWidth = 1.2;
          ctx.strokeStyle = "rgba(245, 158, 11, 0.85)";
          ctx.stroke();
          ctx.restore();
        }
      }
    }
  }

  function renderCopperLayer(lid) {
    const st = layerStyle(lid);
    if (!st.visible) return;

    renderPoursForLayer(lid);

    for (const reg of DATA.regions || []) {
      if (reg.layer !== lid) continue;
      ctx.save();
      ctx.beginPath();
      drawPolygonPath(reg.points);
      ctx.fillStyle = hexToRgba(st.color, st.alpha * 0.65);
      ctx.fill();
      ctx.restore();
    }

    for (const tr of DATA.tracks || []) {
      if (tr.layer !== lid) continue;
      const a = worldToScreen(tr.x1, tr.y1);
      const b = worldToScreen(tr.x2, tr.y2);
      const hi = isHighlightedNet(tr.net_name);
      const alpha = itemAlphaForNet(tr.net_name, st.alpha);
      ctx.save();
      ctx.beginPath();
      ctx.moveTo(a.x, a.y);
      ctx.lineTo(b.x, b.y);
      ctx.lineCap = "round";
      ctx.lineWidth = Math.max(1.2, tr.width * state.scale);
      ctx.strokeStyle = hexToRgba(hi ? "#fde047" : st.color, alpha);
      ctx.stroke();
      ctx.restore();
    }

    for (const arc of DATA.arcs || []) {
      if (arc.layer !== lid || !arc.points || arc.points.length < 2) continue;
      const hi = isHighlightedNet(arc.net_name);
      const alpha = itemAlphaForNet(arc.net_name, st.alpha);
      ctx.save();
      ctx.beginPath();
      const p0 = worldToScreen(arc.points[0][0], arc.points[0][1]);
      ctx.moveTo(p0.x, p0.y);
      for (let i = 1; i < arc.points.length; i++) {
        const pi = worldToScreen(arc.points[i][0], arc.points[i][1]);
        ctx.lineTo(pi.x, pi.y);
      }
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      ctx.lineWidth = Math.max(1.2, arc.width * state.scale);
      ctx.strokeStyle = hexToRgba(hi ? "#fde047" : st.color, alpha);
      ctx.stroke();
      ctx.restore();
    }

    for (const pad of DATA.pads || []) {
      if (pad.pad_type === "NPTH") continue;
      const onThisLayer = (pad.layers || []).includes(lid) || pad.layer === lid;
      if (!onThisLayer) continue;
      const hi = isHighlightedNet(pad.net_name);
      const alpha = itemAlphaForNet(pad.net_name, st.alpha);
      const col = hi ? "#fde047" : st.color;
      ctx.save();
      ctx.beginPath();
      if (pad.vertices && pad.vertices.length >= 3) {
        drawPolygonPath(pad.vertices);
      } else {
        const sc = worldToScreen(pad.x, pad.y);
        ctx.arc(sc.x, sc.y, Math.max(1.5, pad.width * 0.5 * state.scale), 0, Math.PI * 2);
      }
      ctx.fillStyle = hexToRgba(col, alpha);
      ctx.fill();
      if (state.selectedItem && state.selectedItem.item === pad) {
        ctx.lineWidth = 2;
        ctx.strokeStyle = "#ffffff";
        ctx.stroke();
      }
      ctx.restore();
    }
  }

  function renderMaskOrPasteLayer(lid, mode) {
    const st = layerStyle(lid);
    if (!st.visible) return;
    const targetCopper = (lid === 5 || lid === 7) ? 1 : 2;
    for (const pad of DATA.pads || []) {
      if (pad.pad_type === "NPTH") continue;
      if (mode === "paste") {
        if (!pad.has_paste || pad.layer !== targetCopper) continue;
      } else {
        const exposed = pad.layer === 12 || pad.layer === targetCopper;
        if (!exposed) continue;
      }
      const expand = mode === "mask" ? (pad.mask_expansion_mm || 0) * 2 : 0;
      const w = pad.width + expand;
      const h = pad.height + expand;
      const sc = worldToScreen(pad.x, pad.y);
      const flipSign = state.bottomFlip ? -1 : 1;
      const rotRad = (pad.rotation * Math.PI) / 180;
      ctx.save();
      ctx.translate(sc.x, sc.y);
      ctx.scale(flipSign, 1);
      ctx.rotate(-rotRad);
      ctx.fillStyle = hexToRgba(st.color, st.alpha);
      ctx.beginPath();
      if (pad.shape === "ROUND" && Math.abs(pad.width - pad.height) <= 1e-6) {
        ctx.arc(0, 0, Math.max(1, w * 0.5 * state.scale), 0, Math.PI * 2);
      } else if (pad.shape === "OVAL") {
        const rx = (w * 0.5) * state.scale;
        const ry = (h * 0.5) * state.scale;
        const rad = Math.min(rx, ry);
        if (ctx.roundRect) {
          ctx.roundRect(-rx, -ry, w * state.scale, h * state.scale, rad);
        } else {
          ctx.rect(-rx, -ry, w * state.scale, h * state.scale);
        }
      } else {
        ctx.rect(-w * 0.5 * state.scale, -h * 0.5 * state.scale, w * state.scale, h * state.scale);
      }
      ctx.fill();
      ctx.restore();
    }
  }

  function renderSilkAndDocLayer(lid) {
    const st = layerStyle(lid);
    if (!st.visible) return;
    for (const tr of DATA.tracks || []) {
      if (tr.layer !== lid) continue;
      const a = worldToScreen(tr.x1, tr.y1);
      const b = worldToScreen(tr.x2, tr.y2);
      ctx.save();
      ctx.beginPath();
      ctx.moveTo(a.x, a.y);
      ctx.lineTo(b.x, b.y);
      ctx.lineCap = "round";
      ctx.lineWidth = Math.max(1, tr.width * state.scale);
      ctx.strokeStyle = hexToRgba(st.color, st.alpha);
      ctx.stroke();
      ctx.restore();
    }
    for (const arc of DATA.arcs || []) {
      if (arc.layer !== lid || !arc.points || arc.points.length < 2) continue;
      ctx.save();
      ctx.beginPath();
      const p0 = worldToScreen(arc.points[0][0], arc.points[0][1]);
      ctx.moveTo(p0.x, p0.y);
      for (let i = 1; i < arc.points.length; i++) {
        const pi = worldToScreen(arc.points[i][0], arc.points[i][1]);
        ctx.lineTo(pi.x, pi.y);
      }
      ctx.lineCap = "round";
      ctx.lineWidth = Math.max(1, arc.width * state.scale);
      ctx.strokeStyle = hexToRgba(st.color, st.alpha);
      ctx.stroke();
      ctx.restore();
    }
    for (const txt of DATA.texts || []) {
      if (txt.layer !== lid) continue;
      ctx.save();
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      ctx.lineWidth = Math.max(1, (txt.stroke_width || 0.12) * state.scale);
      ctx.strokeStyle = hexToRgba(st.color, st.alpha);
      ctx.beginPath();
      for (const poly of txt.polylines || []) {
        if (poly.length < 2) continue;
        const p0 = worldToScreen(poly[0][0], poly[0][1]);
        ctx.moveTo(p0.x, p0.y);
        for (let i = 1; i < poly.length; i++) {
          const pi = worldToScreen(poly[i][0], poly[i][1]);
          ctx.lineTo(pi.x, pi.y);
        }
      }
      ctx.stroke();
      ctx.restore();
    }
  }

  function renderOutlineKeepouts() {
    const outStyle = layerStyle(11);
    if (outStyle.visible && DATA.outline && DATA.outline.length >= 3) {
      ctx.save();
      ctx.beginPath();
      drawPolygonPath(DATA.outline);
      ctx.lineWidth = Math.max(1.5, 0.15 * state.scale);
      ctx.strokeStyle = hexToRgba(outStyle.color, outStyle.alpha);
      ctx.stroke();
      ctx.restore();
    }
    for (const cut of DATA.cutouts || []) {
      if (!outStyle.visible && !isLayerVisible(cut.layer)) continue;
      ctx.save();
      ctx.beginPath();
      drawPolygonPath(cut.points);
      ctx.fillStyle = "rgba(11, 15, 23, 0.85)";
      ctx.fill();
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = hexToRgba(outStyle.color, 0.9);
      ctx.stroke();
      ctx.restore();
    }
    const koStyle = layerStyle(47);
    if (koStyle.visible) {
      for (const ko of DATA.keepouts || []) {
        ctx.save();
        ctx.beginPath();
        drawPolygonPath(ko.points);
        ctx.fillStyle = hexToRgba(koStyle.color, koStyle.alpha * 0.28);
        ctx.fill();
        ctx.setLineDash([5, 4]);
        ctx.lineWidth = 1.4;
        ctx.strokeStyle = hexToRgba(koStyle.color, koStyle.alpha);
        ctx.stroke();
        ctx.restore();
      }
    }
  }

  function renderViasAndHoles() {
    const multiStyle = layerStyle(12);
    for (const via of DATA.vias || []) {
      const anyVisible = (via.layers || []).some((l) => isLayerVisible(l)) || multiStyle.visible;
      if (!anyVisible) continue;
      const sc = worldToScreen(via.x, via.y);
      const rPad = Math.max(2, via.diameter * 0.5 * state.scale);
      const rDrill = Math.max(1, via.drill_diameter * 0.5 * state.scale);
      const hi = isHighlightedNet(via.net_name);
      const alpha = itemAlphaForNet(via.net_name, multiStyle.alpha);
      ctx.save();
      ctx.beginPath();
      ctx.arc(sc.x, sc.y, rPad, 0, Math.PI * 2);
      ctx.fillStyle = hexToRgba(hi ? "#fde047" : (via.is_through ? multiStyle.color : "#22d3ee"), alpha);
      ctx.fill();
      if (state.overlays.drills) {
        ctx.beginPath();
        ctx.arc(sc.x, sc.y, rDrill, 0, Math.PI * 2);
        ctx.fillStyle = "#070b12";
        ctx.fill();
      }
      ctx.restore();
    }

    if (state.overlays.drills) {
      for (const pad of DATA.pads || []) {
        if (!pad.drill_diameter || pad.drill_diameter <= 0) continue;
        const sc = worldToScreen(pad.x, pad.y);
        const rDrill = Math.max(1, pad.drill_diameter * 0.5 * state.scale);
        ctx.save();
        ctx.beginPath();
        ctx.arc(sc.x, sc.y, rDrill, 0, Math.PI * 2);
        ctx.fillStyle = "#070b12";
        ctx.fill();
        if (pad.pad_type === "NPTH") {
          ctx.lineWidth = 1.4;
          ctx.strokeStyle = "#f43f5e";
          ctx.stroke();
        }
        ctx.restore();
      }
      for (const hole of DATA.holes || []) {
        const sc = worldToScreen(hole.x, hole.y);
        const rDrill = Math.max(1.5, hole.diameter * 0.5 * state.scale);
        ctx.save();
        ctx.beginPath();
        ctx.arc(sc.x, sc.y, rDrill, 0, Math.PI * 2);
        ctx.fillStyle = "#070b12";
        ctx.fill();
        ctx.lineWidth = 1.4;
        ctx.strokeStyle = hole.plated ? "#f59e0b" : "#f43f5e";
        ctx.stroke();
        ctx.restore();
      }
    }
  }

  function renderRatsnest() {
    if (!state.overlays.ratsnest) return;
    for (const aw of DATA.ratsnest || []) {
      const a = worldToScreen(aw.from_pos[0], aw.from_pos[1]);
      const b = worldToScreen(aw.to_pos[0], aw.to_pos[1]);
      const hi = isHighlightedNet(aw.net_name);
      const alpha = itemAlphaForNet(aw.net_name, 0.85);
      ctx.save();
      ctx.beginPath();
      ctx.moveTo(a.x, a.y);
      ctx.lineTo(b.x, b.y);
      ctx.setLineDash([5, 4]);
      ctx.lineWidth = hi ? 2.0 : 1.2;
      ctx.strokeStyle = hexToRgba(hi ? "#fde047" : "#38bdf8", alpha);
      ctx.stroke();
      ctx.restore();
    }
  }

  function renderIssuePins() {
    if (!state.overlays.issues) return;
    const markers = [];
    for (const v of (DATA.drc && DATA.drc.violations) || []) {
      if (v.location) markers.push({ loc: v.location, sev: v.severity, label: v.rule_id });
    }
    for (const iss of (DATA.dfm && DATA.dfm.issues) || []) {
      if (iss.location) markers.push({ loc: iss.location, sev: iss.severity, label: iss.code });
    }
    for (const m of markers) {
      const sc = worldToScreen(m.loc[0], m.loc[1]);
      const col = m.sev === "ERROR" ? "#ef4444" : (m.sev === "WARNING" ? "#f59e0b" : "#38bdf8");
      ctx.save();
      ctx.beginPath();
      ctx.arc(sc.x, sc.y, 7, 0, Math.PI * 2);
      ctx.fillStyle = hexToRgba(col, 0.25);
      ctx.fill();
      ctx.lineWidth = 1.6;
      ctx.strokeStyle = col;
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(sc.x - 4, sc.y);
      ctx.lineTo(sc.x + 4, sc.y);
      ctx.moveTo(sc.x, sc.y - 4);
      ctx.lineTo(sc.x, sc.y + 4);
      ctx.stroke();
      ctx.restore();
    }
    if (state.pulseMarker) {
      const rem = (state.pulseMarker.until - performance.now()) / 1800;
      if (rem > 0) {
        const sc = worldToScreen(state.pulseMarker.x, state.pulseMarker.y);
        const radius = 12 + (1 - (rem * 3 % 1)) * 22;
        ctx.save();
        ctx.beginPath();
        ctx.arc(sc.x, sc.y, radius, 0, Math.PI * 2);
        ctx.lineWidth = 2.4;
        ctx.strokeStyle = hexToRgba("#38bdf8", Math.min(1, rem * 1.4));
        ctx.stroke();
        ctx.restore();
      }
    }
  }

  function renderRuler() {
    if (!state.rulerStart) return;
    const p1 = worldToScreen(state.rulerStart.x, state.rulerStart.y);
    const endWorld = state.rulerEnd || state.mouseWorld;
    const p2 = worldToScreen(endWorld.x, endWorld.y);
    const dx = endWorld.x - state.rulerStart.x;
    const dy = endWorld.y - state.rulerStart.y;
    const dist = Math.hypot(dx, dy);

    ctx.save();
    ctx.beginPath();
    ctx.moveTo(p1.x, p1.y);
    ctx.lineTo(p2.x, p2.y);
    ctx.lineWidth = 1.8;
    ctx.strokeStyle = "#facc15";
    ctx.stroke();
    for (const pt of [p1, p2]) {
      ctx.beginPath();
      ctx.arc(pt.x, pt.y, 4, 0, Math.PI * 2);
      ctx.fillStyle = "#facc15";
      ctx.fill();
    }
    const midX = 0.5 * (p1.x + p2.x);
    const midY = 0.5 * (p1.y + p2.y) - 10;
    const label = dist.toFixed(3) + " mm";
    ctx.font = "12px monospace";
    const tw = ctx.measureText(label).width;
    ctx.fillStyle = "rgba(11, 15, 23, 0.85)";
    ctx.fillRect(midX - tw * 0.5 - 5, midY - 12, tw + 10, 17);
    ctx.fillStyle = "#facc15";
    ctx.textAlign = "center";
    ctx.fillText(label, midX, midY);
    ctx.restore();

    const hud = document.getElementById("ruler-hud");
    hud.style.display = "flex";
    hud.textContent =
      "Ruler: dX=" + dx.toFixed(3) + " mm  dY=" + dy.toFixed(3) + " mm  Dist=" + dist.toFixed(3) + " mm";
    document.getElementById("btn-ruler-clear").style.display = "inline-flex";
  }

  function render() {
    const rect = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(1, Math.floor(rect.width));
    const h = Math.max(1, Math.floor(rect.height));
    if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
      canvas.width = Math.floor(w * dpr);
      canvas.height = Math.floor(h * dpr);
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    drawGrid(w, h);

    const backToFront = state.bottomFlip
      ? [1, 15, 16, 17, 18, 2]
      : [2, 18, 17, 16, 15, 1];
    for (const lid of backToFront) {
      renderCopperLayer(lid);
    }

    const maskOrder = state.bottomFlip ? [5, 6] : [6, 5];
    for (const lid of maskOrder) renderMaskOrPasteLayer(lid, "mask");

    const pasteOrder = state.bottomFlip ? [7, 8] : [8, 7];
    for (const lid of pasteOrder) renderMaskOrPasteLayer(lid, "paste");

    renderViasAndHoles();

    const silkOrder = state.bottomFlip ? [3, 9, 13, 10, 4] : [4, 10, 13, 9, 3];
    for (const lid of silkOrder) renderSilkAndDocLayer(lid);

    renderOutlineKeepouts();
    renderRatsnest();
    renderIssuePins();
    renderRuler();

    document.getElementById("zoom-readout").textContent = "Zoom: " + state.scale.toFixed(1) + " px/mm";
  }

  function findHitAt(wx, wy) {
    const tol = Math.max(0.25, 6 / state.scale);
    for (const pad of DATA.pads || []) {
      const rx = Math.max(tol, pad.width * 0.5);
      const ry = Math.max(tol, pad.height * 0.5);
      if (Math.hypot(wx - pad.x, wy - pad.y) <= Math.max(rx, ry) + 0.1) {
        return { kind: "Pad", item: pad };
      }
    }
    for (const via of DATA.vias || []) {
      if (Math.hypot(wx - via.x, wy - via.y) <= Math.max(tol, via.diameter * 0.5)) {
        return { kind: "Via", item: via };
      }
    }
    for (const hole of DATA.holes || []) {
      if (Math.hypot(wx - hole.x, wy - hole.y) <= Math.max(tol, hole.diameter * 0.5)) {
        return { kind: "Hole", item: hole };
      }
    }
    for (const tr of DATA.tracks || []) {
      if (!isLayerVisible(tr.layer)) continue;
      const dx = tr.x2 - tr.x1;
      const dy = tr.y2 - tr.y1;
      const l2 = dx * dx + dy * dy;
      let t = l2 > 0 ? ((wx - tr.x1) * dx + (wy - tr.y1) * dy) / l2 : 0;
      t = Math.max(0, Math.min(1, t));
      const d = Math.hypot(wx - (tr.x1 + t * dx), wy - (tr.y1 + t * dy));
      if (d <= Math.max(tol, tr.width * 0.5)) {
        return { kind: "Track", item: tr };
      }
    }
    for (const comp of DATA.components || []) {
      if (comp.bbox) {
        if (
          wx >= comp.bbox.min_x &&
          wx <= comp.bbox.max_x &&
          wy >= comp.bbox.min_y &&
          wy <= comp.bbox.max_y
        ) {
          return { kind: "Component", item: comp };
        }
      } else if (Math.hypot(wx - comp.x, wy - comp.y) <= 0.8) {
        return { kind: "Component", item: comp };
      }
    }
    return null;
  }

  function renderInspector(hit) {
    state.selectedItem = hit;
    const kindEl = document.getElementById("inspector-kind");
    const bodyEl = document.getElementById("inspector-body");
    if (!hit) {
      kindEl.textContent = "None";
      bodyEl.innerHTML =
        '<div class="empty-note">Click a pad, component, track, via, hole, or pour on the canvas to inspect properties.</div>';
      render();
      return;
    }
    kindEl.textContent = hit.kind;
    const item = hit.item;
    const rows = [];
    if (hit.kind === "Pad") {
      rows.push(["Designator", item.designator || "(standalone)"]);
      rows.push(["Pad #", item.pad_number]);
      rows.push(["Type / Shape", item.pad_type + " / " + item.shape]);
      rows.push(["Net", item.net_name || "(unassigned)"]);
      rows.push(["Position", item.x.toFixed(3) + ", " + item.y.toFixed(3) + " mm"]);
      rows.push(["Size", item.width.toFixed(3) + " x " + item.height.toFixed(3) + " mm"]);
      rows.push(["Drill", item.drill_diameter.toFixed(3) + " mm"]);
      rows.push(["Rotation", item.rotation.toFixed(1) + " deg"]);
      rows.push(["Layer(s)", (item.layers && item.layers.length ? item.layers.join(", ") : String(item.layer))]);
    } else if (hit.kind === "Component") {
      rows.push(["Designator", item.designator]);
      rows.push(["Name", item.name || "-"]);
      rows.push(["Value", item.value || "-"]);
      rows.push(["LCSC Part", item.lcsc_part || "-"]);
      rows.push(["Layer", item.layer === 1 ? "Top (1)" : "Bottom (2)"]);
      rows.push(["Position", item.x.toFixed(3) + ", " + item.y.toFixed(3) + " mm"]);
      rows.push(["Rotation", item.rotation.toFixed(1) + " deg"]);
      rows.push(["Pads", String(item.pad_count)]);
    } else if (hit.kind === "Via") {
      rows.push(["Net", item.net_name || "(unassigned)"]);
      rows.push(["Position", item.x.toFixed(3) + ", " + item.y.toFixed(3) + " mm"]);
      rows.push(["Dia / Drill", item.diameter.toFixed(3) + " / " + item.drill_diameter.toFixed(3) + " mm"]);
      rows.push(["Span", item.start_layer + " -> " + item.end_layer + (item.is_through ? " (Through)" : " (Blind/Buried)")]);
    } else if (hit.kind === "Track") {
      rows.push(["Net", item.net_name || "(unassigned)"]);
      rows.push(["Layer", String(item.layer)]);
      rows.push(["Width", item.width.toFixed(3) + " mm"]);
      rows.push(["Start", item.x1.toFixed(3) + ", " + item.y1.toFixed(3) + " mm"]);
      rows.push(["End", item.x2.toFixed(3) + ", " + item.y2.toFixed(3) + " mm"]);
    } else if (hit.kind === "Hole") {
      rows.push(["Plated", item.plated ? "Yes (PTH)" : "No (NPTH)"]);
      rows.push(["Position", item.x.toFixed(3) + ", " + item.y.toFixed(3) + " mm"]);
      rows.push(["Diameter", item.diameter.toFixed(3) + " mm"]);
    }

    let htmlStr = '<div class="inspector-kv">';
    for (const [k, v] of rows) {
      htmlStr += '<div class="inspector-k">' + escapeHtml(k) + '</div><div class="inspector-v">' + escapeHtml(v) + "</div>";
    }
    htmlStr += "</div>";
    if (item.net_name) {
      htmlStr +=
        '<div style="margin-top:8px;"><button id="btn-inspect-net" class="btn">Highlight Net: ' +
        escapeHtml(item.net_name) +
        "</button></div>";
    }
    bodyEl.innerHTML = htmlStr;
    const netBtn = document.getElementById("btn-inspect-net");
    if (netBtn) {
      netBtn.addEventListener("click", () => {
        setActiveNet(item.net_name);
      });
    }
    render();
  }

  function setActiveNet(netName) {
    state.activeNet = state.activeNet === netName ? null : netName;
    buildNetUI();
    render();
  }

  function buildLayerUI() {
    const container = document.getElementById("layer-list");
    let htmlStr = "";
    for (const lyr of DATA.stackup || []) {
      const st = state.layers[lyr.layer_id];
      htmlStr +=
        '<div class="layer-row">' +
        '<input type="checkbox" data-layer-vis="' + escapeHtml(lyr.layer_id) + '"' + (st.visible ? " checked" : "") + ">" +
        '<span class="swatch" style="background:' + escapeHtml(lyr.default_color) + '"></span>' +
        '<span class="layer-name" title="' + escapeHtml(lyr.name) + '">' + escapeHtml(lyr.name) + "</span>" +
        '<input class="slider" type="range" min="10" max="100" value="' + Math.round(st.opacity * 100) + '" data-layer-op="' + escapeHtml(lyr.layer_id) + '">' +
        "</div>";
    }
    container.innerHTML = htmlStr;
    container.querySelectorAll("[data-layer-vis]").forEach((el) => {
      el.addEventListener("change", (ev) => {
        const lid = Number(ev.target.getAttribute("data-layer-vis"));
        if (state.layers[lid]) state.layers[lid].visible = Boolean(ev.target.checked);
        render();
      });
    });
    container.querySelectorAll("[data-layer-op]").forEach((el) => {
      el.addEventListener("input", (ev) => {
        const lid = Number(ev.target.getAttribute("data-layer-op"));
        if (state.layers[lid]) state.layers[lid].opacity = Number(ev.target.value) / 100;
        render();
      });
    });
  }

  function buildNetUI() {
    const filter = (document.getElementById("net-search").value || "").trim().toLowerCase();
    const listEl = document.getElementById("net-list");
    const nets = (DATA.nets || []).filter((n) => !filter || n.name.toLowerCase().includes(filter));
    document.getElementById("net-count").textContent = String((DATA.nets || []).length);
    if (!nets.length) {
      listEl.innerHTML = '<div class="empty-note">No matching nets.</div>';
      return;
    }
    let htmlStr = "";
    for (const n of nets) {
      const activeCls = state.activeNet === n.name ? " active" : "";
      const meta = "P" + n.pad_count + " T" + n.track_count + " V" + n.via_count + (n.airwire_count ? " !" + n.airwire_count : "");
      htmlStr +=
        '<div class="net-item' + activeCls + '" data-net-name="' + escapeHtml(n.name) + '">' +
        "<span>" + escapeHtml(n.name) + "</span>" +
        '<span class="net-meta">' + escapeHtml(meta) + "</span>" +
        "</div>";
    }
    listEl.innerHTML = htmlStr;
    listEl.querySelectorAll("[data-net-name]").forEach((el) => {
      el.addEventListener("click", () => {
        setActiveNet(el.getAttribute("data-net-name"));
      });
    });
  }

  function buildDiagnosticsUI() {
    const allItems = [];
    for (const v of (DATA.drc && DATA.drc.violations) || []) {
      allItems.push({
        source: "DRC",
        code: v.rule_id,
        severity: v.severity,
        category: v.net_name ? "net:" + v.net_name : "drc",
        layerId: v.layer_id !== undefined ? v.layer_id : v.layer,
        location: v.location || null,
        message: v.message,
        recommendation: ""
      });
    }
    for (const iss of (DATA.dfm && DATA.dfm.issues) || []) {
      allItems.push({
        source: "DFM",
        code: iss.code,
        severity: iss.severity,
        category: iss.category || "dfm",
        layerId: iss.layer_id !== undefined ? iss.layer_id : null,
        location: iss.location || null,
        message: iss.message,
        recommendation: iss.recommendation || ""
      });
    }

    const filtered = allItems.filter((item) => {
      if (state.diagFilter === "ALL") return true;
      if (state.diagFilter === "ERROR" || state.diagFilter === "WARNING") return item.severity === state.diagFilter;
      return item.source === state.diagFilter;
    });

    document.getElementById("diag-counts").textContent = allItems.length + " total";
    const listEl = document.getElementById("issue-list");
    if (!filtered.length) {
      listEl.innerHTML = '<div class="empty-note">No diagnostics in this view.</div>';
      return;
    }

    listEl.innerHTML = "";
    filtered.forEach((item) => {
      const card = document.createElement("div");
      card.className = "issue-card " + item.severity;
      const hasLoc = Array.isArray(item.location) && item.location.length === 2 && Number.isFinite(item.location[0]) && Number.isFinite(item.location[1]);
      const locLabel = hasLoc ? item.location[0].toFixed(2) + ", " + item.location[1].toFixed(2) : "No location";

      card.innerHTML =
        '<div class="issue-head">' +
          '<div class="issue-badges">' +
            '<span class="badge">' + escapeHtml(item.source) + "</span>" +
            '<span class="badge ' + escapeHtml(item.severity) + '">' + escapeHtml(item.code) + "</span>" +
            '<span class="badge">' + escapeHtml(item.category) + "</span>" +
          "</div>" +
          '<button class="btn issue-jump-btn" style="padding:2px 7px;font-size:10px;"' + (hasLoc ? "" : " disabled") + ">" +
            (hasLoc ? "Center (" + escapeHtml(locLabel) + ")" : "No Location") +
          "</button>" +
        "</div>" +
        '<div class="issue-msg">' + escapeHtml(item.message) + "</div>" +
        (item.recommendation ? '<div class="issue-rec">' + escapeHtml(item.recommendation) + "</div>" : "");

      const btn = card.querySelector(".issue-jump-btn");
      if (hasLoc && btn) {
        btn.addEventListener("click", () => {
          centerOnWorld(item.location[0], item.location[1], item.layerId);
        });
      }
      listEl.appendChild(card);
    });
  }

  function buildHeaderBadges() {
    const s = DATA.summary || {};
    document.getElementById("board-title").textContent = DATA.title || s.board_name || "PCB Viewer";
    const badges = document.getElementById("summary-badges");
    const items = [];
    items.push({ text: (s.copper_layers || 2) + "L", cls: "" });
    items.push({ text: (s.component_count || 0) + " Comp", cls: "" });
    const drcErr = s.drc_errors || 0;
    const dfmErr = s.dfm_errors || 0;
    items.push({ text: "DRC " + drcErr + "E/" + (s.drc_warnings || 0) + "W", cls: drcErr > 0 ? "err" : "ok" });
    items.push({ text: "DFM " + dfmErr + "E/" + (s.dfm_warnings || 0) + "W", cls: dfmErr > 0 ? "err" : ((s.dfm_warnings || 0) > 0 ? "warn" : "ok") });
    if (s.recommended_fab_tier) {
      items.push({ text: "Tier: " + s.recommended_fab_tier, cls: "" });
    }
    badges.innerHTML = items
      .map((it) => '<span class="pill ' + escapeHtml(it.cls) + '">' + escapeHtml(it.text) + "</span>")
      .join("");
  }

  function toggleFlip() {
    state.bottomFlip = !state.bottomFlip;
    const btn = document.getElementById("btn-flip");
    btn.textContent = state.bottomFlip ? "View: BOTTOM (B)" : "View: TOP (B)";
    btn.classList.toggle("active", state.bottomFlip);
    render();
  }

  function toggleRuler() {
    state.rulerMode = !state.rulerMode;
    document.getElementById("btn-ruler").classList.toggle("active", state.rulerMode);
    canvas.classList.toggle("measuring", state.rulerMode);
    if (!state.rulerMode && !state.rulerEnd) {
      state.rulerStart = null;
      document.getElementById("ruler-hud").style.display = "none";
    }
    render();
  }

  function clearRuler() {
    state.rulerStart = null;
    state.rulerEnd = null;
    document.getElementById("ruler-hud").style.display = "none";
    document.getElementById("btn-ruler-clear").style.display = "none";
    render();
  }

  canvas.addEventListener("mousedown", (ev) => {
    if (ev.button !== 0) return;
    state.dragging = true;
    state.dragMoved = false;
    state.lastMouseX = ev.clientX;
    state.lastMouseY = ev.clientY;
    canvas.classList.add("panning");
  });

  window.addEventListener("mousemove", (ev) => {
    const rect = canvas.getBoundingClientRect();
    const sx = ev.clientX - rect.left;
    const sy = ev.clientY - rect.top;
    state.mouseWorld = screenToWorld(sx, sy);
    document.getElementById("coord-readout").textContent =
      "X: " + state.mouseWorld.x.toFixed(3) + " mm  Y: " + state.mouseWorld.y.toFixed(3) + " mm";

    if (state.dragging) {
      const dx = ev.clientX - state.lastMouseX;
      const dy = ev.clientY - state.lastMouseY;
      if (Math.hypot(dx, dy) > 3) state.dragMoved = true;
      state.panX += dx / state.scale;
      state.panY -= dy / state.scale;
      state.lastMouseX = ev.clientX;
      state.lastMouseY = ev.clientY;
      render();
    } else if (state.rulerMode && state.rulerStart && !state.rulerEnd) {
      render();
    }
  });

  window.addEventListener("mouseup", (ev) => {
    if (!state.dragging) return;
    state.dragging = false;
    canvas.classList.remove("panning");
    if (!state.dragMoved) {
      const rect = canvas.getBoundingClientRect();
      if (
        ev.clientX >= rect.left &&
        ev.clientX <= rect.right &&
        ev.clientY >= rect.top &&
        ev.clientY <= rect.bottom
      ) {
        const wpt = screenToWorld(ev.clientX - rect.left, ev.clientY - rect.top);
        if (state.rulerMode) {
          if (!state.rulerStart || state.rulerEnd) {
            state.rulerStart = { x: wpt.x, y: wpt.y };
            state.rulerEnd = null;
          } else {
            state.rulerEnd = { x: wpt.x, y: wpt.y };
          }
          render();
        } else {
          renderInspector(findHitAt(wpt.x, wpt.y));
        }
      }
    }
  });

  canvas.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const rect = canvas.getBoundingClientRect();
    const sx = ev.clientX - rect.left;
    const sy = ev.clientY - rect.top;
    const before = screenToWorld(sx, sy);
    const factor = ev.deltaY < 0 ? 1.18 : 1 / 1.18;
    const nextScale = Math.max(0.2, Math.min(2000, state.scale * factor));
    state.scale = nextScale;
    const after = screenToWorld(sx, sy);
    const flipSign = state.bottomFlip ? -1 : 1;
    state.panX += flipSign * (after.x - before.x);
    state.panY += after.y - before.y;
    render();
  }, { passive: false });

  window.addEventListener("keydown", (ev) => {
    if (document.activeElement && document.activeElement.tagName === "INPUT") return;
    const key = ev.key.toLowerCase();
    if (key === "f") fitToBoard();
    else if (key === "b") toggleFlip();
    else if (key === "m") toggleRuler();
    else if (key === "=" || key === "+") {
      state.scale = Math.min(2000, state.scale * 1.25);
      render();
    } else if (key === "-") {
      state.scale = Math.max(0.2, state.scale / 1.25);
      render();
    } else if (key === "escape" && state.rulerMode) {
      clearRuler();
      toggleRuler();
    }
  });

  document.getElementById("btn-fit").addEventListener("click", fitToBoard);
  document.getElementById("btn-zoom-in").addEventListener("click", () => {
    state.scale = Math.min(2000, state.scale * 1.25);
    render();
  });
  document.getElementById("btn-zoom-out").addEventListener("click", () => {
    state.scale = Math.max(0.2, state.scale / 1.25);
    render();
  });
  document.getElementById("btn-flip").addEventListener("click", toggleFlip);
  document.getElementById("btn-ruler").addEventListener("click", toggleRuler);
  document.getElementById("btn-ruler-clear").addEventListener("click", clearRuler);
  document.getElementById("btn-clear-net").addEventListener("click", () => {
    state.activeNet = null;
    buildNetUI();
    render();
  });
  document.getElementById("net-search").addEventListener("input", buildNetUI);

  document.getElementById("btn-layers-all").addEventListener("click", () => {
    Object.values(state.layers).forEach((l) => { l.visible = true; });
    buildLayerUI();
    render();
  });
  document.getElementById("btn-layers-top").addEventListener("click", () => {
    const topSet = new Set([1, 3, 5, 7, 9, 11, 12, 47]);
    Object.entries(state.layers).forEach(([k, l]) => { l.visible = topSet.has(Number(k)); });
    buildLayerUI();
    render();
  });
  document.getElementById("btn-layers-bot").addEventListener("click", () => {
    const botSet = new Set([2, 4, 6, 8, 10, 11, 12, 47]);
    Object.entries(state.layers).forEach(([k, l]) => { l.visible = botSet.has(Number(k)); });
    buildLayerUI();
    render();
  });

  [["ov-pours", "pours"], ["ov-spokes", "spokes"], ["ov-islands", "islands"], ["ov-ratsnest", "ratsnest"], ["ov-drills", "drills"], ["ov-issues", "issues"]].forEach(([id, key]) => {
    document.getElementById(id).addEventListener("change", (ev) => {
      state.overlays[key] = Boolean(ev.target.checked);
      render();
    });
  });

  document.querySelectorAll(".tab[data-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab[data-filter]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.diagFilter = btn.getAttribute("data-filter") || "ALL";
      buildDiagnosticsUI();
    });
  });

  window.addEventListener("resize", render);

  buildHeaderBadges();
  buildLayerUI();
  buildNetUI();
  buildDiagnosticsUI();
  fitToBoard();
})();
</script>
</body>
</html>
"""


def export_board_viewer(
    board: PCB_Document,
    options: BoardViewerOptions | None = None,
    *,
    lib_registry: LIB_LibrariesList | None = None,
) -> tuple[str, BoardViewerSummary]:
    """Build viewer payload and render a 100% self-contained offline HTML5 2D PCB viewer."""
    opts = options if options is not None else BoardViewerOptions()
    if not isinstance(opts, BoardViewerOptions):
        raise ValidationError("options must be a BoardViewerOptions instance or None")

    data = build_board_viewer_data(board, opts, lib_registry=lib_registry)
    safe_title = html.escape(str(data["title"]), quote=True)
    safe_json = _safe_json_for_script(data)
    html_text = _HTML_TEMPLATE.replace("__TITLE__", safe_title).replace(
        "__VIEWER_DATA_JSON__", safe_json
    )

    summary = BoardViewerSummary.model_validate(data["summary"])
    summary.html_bytes = len(html_text.encode("utf-8"))

    if opts.output_path is not None:
        out_path = Path(opts.output_path)
        if out_path.is_dir():
            raise ValidationError(
                f"output_path must be a file path, not a directory: {opts.output_path}",
                details={"output_path": str(opts.output_path)},
            )
        if out_path.is_symlink():
            raise ConflictError(
                f"Refusing to write to symlink output_path: {opts.output_path}",
                details={"output_path": str(opts.output_path)},
            )
        if out_path.exists() and not opts.overwrite:
            raise ConflictError(
                f"Viewer output file already exists (pass overwrite=True to replace): {opts.output_path}",
                details={"output_path": str(opts.output_path)},
            )
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(html_text, encoding="utf-8")
        except OSError as exc:
            raise ExportError(
                f"Failed to write HTML viewer to {opts.output_path}: {exc}",
                details={"output_path": str(opts.output_path)},
            ) from exc
        summary.output_path = str(out_path.resolve())

    return html_text, summary
