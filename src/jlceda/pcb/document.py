"""PCB document container, primitive CRUD, ECO netlist sync, and MST ratsnest engine."""

from __future__ import annotations

import copy
from collections.abc import Sequence
from typing import Any

import networkx as nx
from pydantic import BaseModel, ValidationError as PydanticValidationError

from jlceda.core.errors import ConflictError, NotFoundError, StateError, ValidationError
from jlceda.core.geometry import (
    BBox,
    Point2D,
    arc_to_polyline,
    distance_point_to_point,
    is_closed_polygon,
    polygon_area,
    polygon_is_simple,
)
from jlceda.core.validation import require_finite, require_non_empty_str, require_uuid
from jlceda.lib.models import LIB_Footprint, PadType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb.layers import PCB_Layer, PCB_LayerId
from jlceda.pcb.net import PCB_Net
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
    distance_between_shapes,
    pad_to_shape,
)
from jlceda.sch.netlist import NetlistData

_COPPER_CONNECTIVITY_TOL_MM = 1e-3

_PRIMITIVE_KIND_MAP: dict[str, tuple[str, type[BaseModel]]] = {
    "component": ("component", PCB_PrimitiveComponent),
    "pcb_primitivecomponent": ("component", PCB_PrimitiveComponent),
    "pad": ("pad", PCB_PrimitivePad),
    "pcb_primitivepad": ("pad", PCB_PrimitivePad),
    "line": ("line", PCB_PrimitiveLine),
    "track": ("line", PCB_PrimitiveLine),
    "pcb_primitiveline": ("line", PCB_PrimitiveLine),
    "arc": ("arc", PCB_PrimitiveArc),
    "pcb_primitivearc": ("arc", PCB_PrimitiveArc),
    "via": ("via", PCB_PrimitiveVia),
    "pcb_primitivevia": ("via", PCB_PrimitiveVia),
    "pour": ("pour", PCB_PrimitivePour),
    "pcb_primitivepour": ("pour", PCB_PrimitivePour),
    "text": ("text", PCB_PrimitiveText),
    "pcb_primitivetext": ("text", PCB_PrimitiveText),
    "region": ("region", PCB_PrimitiveRegion),
    "pcb_primitiveregion": ("region", PCB_PrimitiveRegion),
    "hole": ("hole", PCB_PrimitiveHole),
    "pcb_primitivehole": ("hole", PCB_PrimitiveHole),
}

_CLASS_TO_CANONICAL_KIND: dict[type[BaseModel], str] = {
    PCB_PrimitiveComponent: "component",
    PCB_PrimitivePad: "pad",
    PCB_PrimitiveLine: "line",
    PCB_PrimitiveArc: "arc",
    PCB_PrimitiveVia: "via",
    PCB_PrimitivePour: "pour",
    PCB_PrimitiveText: "text",
    PCB_PrimitiveRegion: "region",
    PCB_PrimitiveHole: "hole",
}


def _coerce_point(pt: Point2D | tuple[float, float]) -> Point2D:
    if isinstance(pt, Point2D):
        return pt
    if isinstance(pt, (tuple, list)) and len(pt) == 2:
        return Point2D(x=pt[0], y=pt[1])
    raise ValidationError(f"Expected Point2D or (x, y) tuple, got {pt!r}")


class PCB_Document:
    """In-memory PCB document supporting outline, stackup, primitives, ECO sync, and ratsnest."""

    def __init__(
        self,
        doc_uuid: str | None = None,
        name: str = "Board1",
        copper_layers: int = 2,
    ) -> None:
        self.doc_uuid: str = require_uuid(doc_uuid)
        self.name: str = require_non_empty_str(name, "name")
        self.layer_stack: PCB_Layer = PCB_Layer(copper_layers=copper_layers)
        self.layer_stack._on_before_set_copper_layers = self._validate_copper_layer_count_change
        self._outline: list[Point2D] = []
        self._nets: dict[str, PCB_Net] = {}
        self._primitives: dict[str, BaseModel] = {}

    @property
    def uuid(self) -> str:
        """Alias for doc_uuid."""
        return self.doc_uuid

    @property
    def copper_layers(self) -> int:
        """Active copper layer count from layer_stack."""
        return self.layer_stack.copper_layers

    def _register_primitive(self, primitive: BaseModel) -> Any:
        uid = getattr(primitive, "uuid", None)
        if not isinstance(uid, str):
            raise ValidationError("Primitive must define a valid uuid")
        if uid in self._primitives:
            raise ConflictError(
                f"Duplicate primitive uuid {uid!r} in PCB {self.name!r}",
                details={"uuid": uid, "board": self.name},
            )
        self._primitives[uid] = primitive
        return primitive

    def _validate_copper_layer_count_change(self, new_count: int) -> None:
        inner_ids = (
            int(PCB_LayerId.INNER_1),
            int(PCB_LayerId.INNER_2),
            int(PCB_LayerId.INNER_3),
            int(PCB_LayerId.INNER_4),
        )
        kept_inner = set(inner_ids[: max(0, new_count - 2)])
        removed_inner = set(inner_ids) - kept_inner
        if not removed_inner:
            return
        for prim in self._primitives.values():
            if isinstance(prim, PCB_PrimitiveVia):
                if prim.start_layer in removed_inner or prim.end_layer in removed_inner:
                    raise ValidationError(
                        f"Cannot shrink stackup to {new_count} layers: via {prim.uuid} "
                        f"spans ({prim.start_layer}, {prim.end_layer}) on removed inner layer",
                        details={
                            "new_copper_layers": new_count,
                            "primitive_uuid": prim.uuid,
                            "start_layer": prim.start_layer,
                            "end_layer": prim.end_layer,
                        },
                    )
            else:
                prim_layer = getattr(prim, "layer", None)
                if prim_layer in removed_inner:
                    raise ValidationError(
                        f"Cannot shrink stackup to {new_count} layers: {type(prim).__name__} "
                        f"{getattr(prim, 'uuid', '')} resides on removed inner layer {prim_layer}",
                        details={
                            "new_copper_layers": new_count,
                            "primitive_uuid": getattr(prim, "uuid", None),
                            "layer": prim_layer,
                        },
                    )

    def _require_valid_layer(self, layer_id: int) -> int:
        if not self.layer_stack.is_valid_layer(layer_id):
            raise ValidationError(
                f"Invalid or disabled PCB layer {layer_id} for {self.copper_layers}-layer board",
                details={"layer": layer_id, "copper_layers": self.copper_layers},
            )
        return layer_id

    def _ensure_net(self, net_name: str | None) -> None:
        if net_name and net_name not in self._nets:
            self._nets[net_name] = PCB_Net(name=net_name)

    def get_net(self, net_name: str) -> PCB_Net:
        """Return PCB_Net by name or raise NotFoundError."""
        require_non_empty_str(net_name, "net_name")
        net = self._nets.get(net_name)
        if net is None:
            raise NotFoundError(
                f"Net {net_name!r} not found on PCB {self.name!r}",
                details={"net_name": net_name, "board": self.name},
            )
        return net

    def list_nets(self) -> list[PCB_Net]:
        """Return all defined PCB_Net objects sorted by net name."""
        return [self._nets[k] for k in sorted(self._nets.keys())]

    def set_board_outline(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        auto_close: bool = False,
    ) -> list[Point2D]:
        """Set and validate closed simple board outline polygon."""
        coerced = [_coerce_point(pt) for pt in points]
        if auto_close:
            if len(coerced) < 3:
                raise ValidationError(
                    "Board outline with auto_close=True requires at least 3 vertices",
                    details={"point_count": len(coerced)},
                )
            if distance_point_to_point(coerced[0], coerced[-1]) > 1e-4:
                coerced.append(Point2D(x=coerced[0].x, y=coerced[0].y))
        else:
            if not is_closed_polygon(coerced, tol=1e-4):
                raise ValidationError(
                    "Board outline must be a closed polygon (>= 4 points with first == last within 1e-4 mm)",
                    details={"point_count": len(coerced)},
                )

        ring = coerced[:-1]
        if not polygon_is_simple(ring) or polygon_area(ring) <= 0.0:
            raise ValidationError(
                "Board outline must be a simple non-self-intersecting polygon with positive area"
            )
        self._outline = coerced
        return self.get_board_outline()

    def get_board_outline(self) -> list[Point2D]:
        """Return copy of the board outline polygon vertices."""
        return [Point2D(x=p.x, y=p.y) for p in self._outline]

    def _find_component(self, uuid_or_designator: str) -> PCB_PrimitiveComponent:
        require_non_empty_str(uuid_or_designator, "uuid_or_designator")
        prim = self._primitives.get(uuid_or_designator)
        if isinstance(prim, PCB_PrimitiveComponent):
            return prim
        for item in self._primitives.values():
            if isinstance(item, PCB_PrimitiveComponent) and item.designator == uuid_or_designator:
                return item
        raise NotFoundError(
            f"PCB component not found: {uuid_or_designator}",
            details={"uuid_or_designator": uuid_or_designator, "board": self.name},
        )

    @staticmethod
    def _build_component_pads(
        footprint: LIB_Footprint,
        component_layer: int,
        component_uuid: str,
    ) -> list[PCB_PrimitivePad]:
        pads: list[PCB_PrimitivePad] = []
        for fp_pad in footprint.pads:
            if fp_pad.pad_type in (PadType.THT, PadType.NPTH):
                pad_layer = int(PCB_LayerId.MULTI_LAYER)
            else:
                if component_layer == int(PCB_LayerId.BOTTOM_LAYER):
                    if fp_pad.layer == int(PCB_LayerId.TOP_LAYER):
                        pad_layer = int(PCB_LayerId.BOTTOM_LAYER)
                    elif fp_pad.layer == int(PCB_LayerId.BOTTOM_LAYER):
                        pad_layer = int(PCB_LayerId.TOP_LAYER)
                    else:
                        pad_layer = int(PCB_LayerId.BOTTOM_LAYER)
                else:
                    pad_layer = (
                        fp_pad.layer
                        if fp_pad.layer in (int(PCB_LayerId.TOP_LAYER), int(PCB_LayerId.BOTTOM_LAYER))
                        else int(PCB_LayerId.TOP_LAYER)
                    )
            pads.append(
                PCB_PrimitivePad(
                    pad_number=fp_pad.pad_number,
                    shape=fp_pad.shape,
                    pad_type=fp_pad.pad_type,
                    layer=pad_layer,
                    x=fp_pad.x,
                    y=fp_pad.y,
                    width=fp_pad.width,
                    height=fp_pad.height,
                    drill_diameter=fp_pad.drill_diameter,
                    rotation=fp_pad.rotation,
                    net_name=None,
                    component_uuid=component_uuid,
                )
            )
        return pads

    def place_component(
        self,
        designator: str,
        footprint: LIB_Footprint,
        x: float,
        y: float,
        rotation: float = 0.0,
        layer: int = 1,
        value: str = "",
        lcsc_part: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> PCB_PrimitiveComponent:
        """Instantiate and place a footprint component onto the PCB."""
        require_non_empty_str(designator, "designator")
        if not isinstance(footprint, LIB_Footprint):
            raise ValidationError("footprint must be a LIB_Footprint instance")
        if isinstance(layer, bool) or not isinstance(layer, int):
            raise ValidationError(f"layer must be an integer, got {type(layer).__name__}")
        if layer not in (int(PCB_LayerId.TOP_LAYER), int(PCB_LayerId.BOTTOM_LAYER)):
            raise ValidationError(
                f"Component placement layer must be TopLayer (1) or BottomLayer (2), got {layer}"
            )
        for existing in self._primitives.values():
            if isinstance(existing, PCB_PrimitiveComponent) and existing.designator == designator:
                raise ConflictError(
                    f"Component designator {designator!r} already placed on PCB {self.name!r}",
                    details={"designator": designator, "board": self.name},
                )

        comp_uuid = require_uuid(None)
        pads = self._build_component_pads(footprint, layer, comp_uuid)
        attrs = copy.deepcopy(attributes) if attributes is not None else {}
        if not isinstance(attrs, dict):
            raise ValidationError("attributes must be a dictionary")

        component = PCB_PrimitiveComponent(
            uuid=comp_uuid,
            designator=designator,
            footprint_uuid=footprint.uuid,
            name=footprint.name,
            value=str(value),
            lcsc_part=lcsc_part,
            layer=layer,
            x=x,
            y=y,
            rotation=rotation,
            locked=False,
            pads=pads,
            attributes=attrs,
        )
        return self._register_primitive(component)

    def move_component(
        self,
        uuid_or_designator: str,
        x: float,
        y: float,
        rotation: float | None = None,
    ) -> PCB_PrimitiveComponent:
        """Move and optionally rotate an unlocked PCB component."""
        comp = self._find_component(uuid_or_designator)
        if comp.locked:
            raise StateError(
                f"Component {comp.designator!r} is locked and cannot be moved",
                details={"component_uuid": comp.uuid, "designator": comp.designator},
            )
        nx_val = require_finite(x, "x")
        ny_val = require_finite(y, "y")
        comp.x = nx_val
        comp.y = ny_val
        if rotation is not None:
            comp.rotation = require_finite(rotation, "rotation")
        return comp

    def flip_component(self, uuid_or_designator: str) -> PCB_PrimitiveComponent:
        """Flip component TopLayer <-> BottomLayer and update SMD pad layers without mutating local x/y."""
        comp = self._find_component(uuid_or_designator)
        if comp.locked:
            raise StateError(
                f"Component {comp.designator!r} is locked and cannot be flipped",
                details={"component_uuid": comp.uuid, "designator": comp.designator},
            )
        new_layer = (
            int(PCB_LayerId.BOTTOM_LAYER)
            if comp.layer == int(PCB_LayerId.TOP_LAYER)
            else int(PCB_LayerId.TOP_LAYER)
        )
        comp.layer = new_layer
        for pad in comp.pads:
            if pad.pad_type in (PadType.THT, PadType.NPTH):
                pad.layer = int(PCB_LayerId.MULTI_LAYER)
            else:
                if pad.layer == int(PCB_LayerId.TOP_LAYER):
                    pad.layer = int(PCB_LayerId.BOTTOM_LAYER)
                elif pad.layer == int(PCB_LayerId.BOTTOM_LAYER):
                    pad.layer = int(PCB_LayerId.TOP_LAYER)
                else:
                    pad.layer = new_layer
        return comp

    def create_track(
        self,
        start: Point2D | tuple[float, float],
        end: Point2D | tuple[float, float],
        width: float,
        layer: int = 1,
        net_name: str | None = None,
    ) -> PCB_PrimitiveLine:
        """Create and register a copper track or graphic line on the board."""
        self._require_valid_layer(layer)
        track = PCB_PrimitiveLine(
            layer=layer,
            start=_coerce_point(start),
            end=_coerce_point(end),
            width=width,
            net_name=net_name,
        )
        self._ensure_net(track.net_name)
        return self._register_primitive(track)

    def create_arc(
        self,
        center: Point2D | tuple[float, float],
        radius: float,
        start_angle: float,
        end_angle: float,
        width: float,
        layer: int = 1,
        net_name: str | None = None,
    ) -> PCB_PrimitiveArc:
        """Create and register a circular copper or graphic arc on the board."""
        self._require_valid_layer(layer)
        arc = PCB_PrimitiveArc(
            layer=layer,
            center=_coerce_point(center),
            radius=radius,
            start_angle=start_angle,
            end_angle=end_angle,
            width=width,
            net_name=net_name,
        )
        self._ensure_net(arc.net_name)
        return self._register_primitive(arc)

    def create_via(
        self,
        x: float,
        y: float,
        diameter: float,
        drill_diameter: float,
        net_name: str | None = None,
        start_layer: int = 1,
        end_layer: int = 2,
    ) -> PCB_PrimitiveVia:
        """Create and register a plated via spanning active copper layers."""
        if not self.layer_stack.is_copper_layer(start_layer):
            raise ValidationError(f"Via start_layer {start_layer} is not an active copper layer")
        if not self.layer_stack.is_copper_layer(end_layer):
            raise ValidationError(f"Via end_layer {end_layer} is not an active copper layer")
        via = PCB_PrimitiveVia(
            x=x,
            y=y,
            diameter=diameter,
            drill_diameter=drill_diameter,
            start_layer=start_layer,
            end_layer=end_layer,
            net_name=net_name,
        )
        self._ensure_net(via.net_name)
        return self._register_primitive(via)

    def create_pad(self, pad: PCB_PrimitivePad) -> PCB_PrimitivePad:
        """Register a standalone pad primitive onto the board."""
        if not isinstance(pad, PCB_PrimitivePad):
            raise ValidationError("pad must be a PCB_PrimitivePad instance")
        self._require_valid_layer(pad.layer)
        if pad.pad_type in (PadType.THT, PadType.NPTH):
            pad.layer = int(PCB_LayerId.MULTI_LAYER)
        self._ensure_net(pad.net_name)
        return self._register_primitive(pad)

    def create_pour(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        net_name: str,
        layer: int = 1,
        clearance_mm: float = 0.2,
        thermal_relief: bool = True,
        priority: int = 0,
    ) -> PCB_PrimitivePour:
        """Create and register a copper pour polygon zone."""
        self._require_valid_layer(layer)
        if not self.layer_stack.is_copper_layer(layer):
            raise ValidationError(f"Copper pour layer {layer} must be an active copper layer")
        coerced = [_coerce_point(pt) for pt in points]
        pour = PCB_PrimitivePour(
            layer=layer,
            points=coerced,
            net_name=net_name,
            clearance_mm=clearance_mm,
            thermal_relief=thermal_relief,
            priority=priority,
        )
        self._ensure_net(pour.net_name)
        return self._register_primitive(pour)

    def create_text(
        self,
        text: str,
        x: float,
        y: float,
        layer: int = 3,
        height: float = 1.0,
        stroke_width: float = 0.15,
        rotation: float = 0.0,
        mirrored: bool = False,
    ) -> PCB_PrimitiveText:
        """Create and register a PCB text primitive."""
        self._require_valid_layer(layer)
        item = PCB_PrimitiveText(
            layer=layer,
            text=text,
            x=x,
            y=y,
            height=height,
            stroke_width=stroke_width,
            rotation=rotation,
            mirrored=mirrored,
        )
        return self._register_primitive(item)

    def create_region(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        region_type: str = "KEEPOUT",
        layer: int = 47,
    ) -> PCB_PrimitiveRegion:
        """Create and register a keepout, cutout, or solid region polygon."""
        self._require_valid_layer(layer)
        coerced = [_coerce_point(pt) for pt in points]
        region = PCB_PrimitiveRegion(
            layer=layer,
            region_type=region_type,
            points=coerced,
        )
        return self._register_primitive(region)

    def create_hole(
        self,
        x: float,
        y: float,
        diameter: float,
        plated: bool = False,
    ) -> PCB_PrimitiveHole:
        """Create and register a standalone mounting/tooling drill hole."""
        hole = PCB_PrimitiveHole(x=x, y=y, diameter=diameter, plated=plated)
        return self._register_primitive(hole)

    def get_primitive(self, primitive_uuid: str) -> BaseModel:
        """Retrieve a top-level primitive or component pad by UUID, or raise NotFoundError."""
        require_non_empty_str(primitive_uuid, "primitive_uuid")
        prim = self._primitives.get(primitive_uuid)
        if prim is not None:
            return prim
        for item in self._primitives.values():
            if isinstance(item, PCB_PrimitiveComponent):
                for pad in item.pads:
                    if pad.uuid == primitive_uuid:
                        return pad
        raise NotFoundError(
            f"PCB primitive not found: {primitive_uuid}",
            details={"primitive_uuid": primitive_uuid, "board": self.name},
        )

    def delete_primitive(self, primitive_uuid: str) -> bool:
        """Delete a top-level primitive by UUID, returning True if deleted."""
        require_non_empty_str(primitive_uuid, "primitive_uuid")
        if primitive_uuid in self._primitives:
            del self._primitives[primitive_uuid]
            return True
        return False

    def list_primitives(
        self,
        kind: str | None = None,
        layer: int | None = None,
        net_name: str | None = None,
    ) -> list[BaseModel]:
        """List board primitives with optional kind, layer, and net_name filters."""
        target_kind: str | None = None
        target_cls: type[BaseModel] | None = None
        if kind is not None:
            require_non_empty_str(kind, "kind")
            entry = _PRIMITIVE_KIND_MAP.get(kind.strip().lower())
            if entry is None:
                raise ValidationError(
                    f"Unknown PCB primitive kind: {kind!r}",
                    details={"kind": kind},
                )
            target_kind, target_cls = entry

        if layer is not None and (isinstance(layer, bool) or not isinstance(layer, int)):
            raise ValidationError(f"layer must be an integer, got {type(layer).__name__}")
        if net_name is not None:
            require_non_empty_str(net_name, "net_name")

        candidates: list[BaseModel]
        if target_kind == "pad":
            candidates = []
            for prim in self._primitives.values():
                if isinstance(prim, PCB_PrimitivePad):
                    candidates.append(prim)
                elif isinstance(prim, PCB_PrimitiveComponent):
                    candidates.extend(prim.pads)
        else:
            candidates = list(self._primitives.values())
            if target_kind is None and (
                net_name is not None
                or (layer is not None and self.layer_stack.is_copper_layer(layer))
            ):
                for prim in self._primitives.values():
                    if isinstance(prim, PCB_PrimitiveComponent):
                        if net_name is not None:
                            candidates.extend(prim.pads)
                        else:
                            candidates.extend(
                                pad
                                for pad in prim.pads
                                if pad.layer == int(PCB_LayerId.MULTI_LAYER)
                                and pad.pad_type != PadType.NPTH
                            )

        results: list[BaseModel] = []
        for prim in candidates:
            if target_cls is not None and not isinstance(prim, target_cls):
                continue
            if layer is not None:
                prim_layer = getattr(prim, "layer", None)
                if isinstance(prim, PCB_PrimitiveVia):
                    via_layers = self.layer_stack.copper_layers_between(
                        prim.start_layer, prim.end_layer
                    )
                    if layer not in via_layers:
                        continue
                elif isinstance(prim, PCB_PrimitivePad) and (
                    prim_layer == int(PCB_LayerId.MULTI_LAYER)
                    and self.layer_stack.is_copper_layer(layer)
                ):
                    if layer not in self._pad_copper_layers(prim):
                        continue
                elif prim_layer != layer:
                    continue
            if net_name is not None:
                prim_net = getattr(prim, "net_name", None)
                if prim_net != net_name:
                    continue
            results.append(prim)
        return results

    def _compute_auto_place_coords(self, placed_index: int) -> tuple[float, float]:
        spacing_x = 12.0
        spacing_y = 10.0
        if len(self._outline) >= 4:
            xs = [p.x for p in self._outline]
            ys = [p.y for p in self._outline]
            bbox = BBox(min_x=min(xs), min_y=min(ys), max_x=max(xs), max_y=max(ys))
            margin = 6.0
            usable_w = max(spacing_x, bbox.width - 2.0 * margin)
            cols = max(1, int(usable_w // spacing_x))
            col = placed_index % cols
            row = placed_index // cols
            px = min(bbox.max_x - margin, bbox.min_x + margin + col * spacing_x)
            py = min(bbox.max_y - margin, bbox.min_y + margin + row * spacing_y)
            return (px, py)
        cols = 5
        col = placed_index % cols
        row = placed_index // cols
        return (10.0 + col * spacing_x, 10.0 + row * spacing_y)

    def import_netlist(
        self,
        netlist: NetlistData,
        lib_registry: LIB_LibrariesList,
        auto_place_missing: bool = True,
    ) -> dict[str, Any]:
        """Perform ECO import from schematic NetlistData onto this PCB."""
        if not isinstance(netlist, NetlistData):
            raise ValidationError("netlist must be a NetlistData instance")
        if not isinstance(lib_registry, LIB_LibrariesList):
            raise ValidationError("lib_registry must be a LIB_LibrariesList instance")

        existing_by_des: dict[str, PCB_PrimitiveComponent] = {}
        for prim in self._primitives.values():
            if isinstance(prim, PCB_PrimitiveComponent):
                existing_by_des[prim.designator] = prim

        added: list[str] = []
        updated: list[str] = []
        skipped_virtual: list[str] = []
        auto_index = len(existing_by_des)

        for comp_info in netlist.components:
            if comp_info.get("is_virtual") is True or comp_info.get("footprint_uuid") is None:
                skipped_virtual.append(str(comp_info.get("designator", "")))
                continue

            designator = require_non_empty_str(str(comp_info["designator"]), "designator")
            footprint_uuid = require_non_empty_str(
                str(comp_info["footprint_uuid"]), "footprint_uuid"
            )
            footprint = lib_registry.get_footprint(footprint_uuid)
            value = str(comp_info.get("value") or "")
            lcsc_part = comp_info.get("lcsc_part")
            attrs = dict(comp_info.get("attributes") or {})
            name = str(comp_info.get("name") or footprint.name)

            existing = existing_by_des.get(designator)
            if existing is not None:
                existing.name = name
                existing.value = value
                existing.lcsc_part = str(lcsc_part) if lcsc_part else None
                existing.attributes = attrs
                if existing.footprint_uuid != footprint.uuid:
                    existing.footprint_uuid = footprint.uuid
                    existing.pads = self._build_component_pads(
                        footprint, existing.layer, existing.uuid
                    )
                updated.append(designator)
            elif auto_place_missing:
                px, py = self._compute_auto_place_coords(auto_index)
                auto_index += 1
                placed = self.place_component(
                    designator=designator,
                    footprint=footprint,
                    x=px,
                    y=py,
                    rotation=0.0,
                    layer=int(PCB_LayerId.TOP_LAYER),
                    value=value,
                    lcsc_part=str(lcsc_part) if lcsc_part else None,
                    attributes=attrs,
                )
                placed.name = name
                existing_by_des[designator] = placed
                added.append(designator)

        # Reset component pad nets and re-apply from netlist
        for comp in existing_by_des.values():
            for pad in comp.pads:
                pad.net_name = None

        old_nets = dict(self._nets)
        new_nets: dict[str, PCB_Net] = {}

        for net_entry in netlist.nets:
            prev = old_nets.get(net_entry.net_name)
            node_pairs: list[tuple[str, str]] = []
            for node in net_entry.nodes:
                node_pairs.append((node.designator, node.pad_number))
                comp = existing_by_des.get(node.designator)
                if comp is not None:
                    for pad in comp.pads:
                        if pad.pad_number == node.pad_number:
                            pad.net_name = net_entry.net_name
                            break

            if prev is not None:
                new_nets[net_entry.net_name] = PCB_Net(
                    name=net_entry.net_name,
                    net_class=prev.net_class,
                    min_trace_width_mm=prev.min_trace_width_mm,
                    clearance_mm=prev.clearance_mm,
                    via_diameter_mm=prev.via_diameter_mm,
                    via_drill_mm=prev.via_drill_mm,
                    nodes=node_pairs,
                )
            else:
                new_nets[net_entry.net_name] = PCB_Net(
                    name=net_entry.net_name,
                    nodes=node_pairs,
                )

        # Retain any manual copper primitive nets not present in schematic netlist
        for prim in self._primitives.values():
            p_net = getattr(prim, "net_name", None)
            if p_net and p_net not in new_nets:
                new_nets[p_net] = old_nets.get(p_net, PCB_Net(name=p_net))

        self._nets = new_nets
        return {
            "added": added,
            "updated": updated,
            "skipped_virtual": skipped_virtual,
            "nets": len(netlist.nets),
        }

    def _pad_copper_layers(self, pad: PCB_PrimitivePad) -> set[int]:
        if pad.pad_type == PadType.NPTH:
            return set()
        if pad.layer == int(PCB_LayerId.MULTI_LAYER):
            return set(self.layer_stack.active_copper_layer_ids())
        if self.layer_stack.is_copper_layer(pad.layer):
            return {pad.layer}
        return set()

    def compute_ratsnest(self, net_name: str | None = None) -> list[dict[str, Any]]:
        """Compute minimum-spanning-tree (MST) unrouted airwires across copper islands."""
        if net_name is not None:
            require_non_empty_str(net_name, "net_name")

        target_nets: set[str] = set(self._nets.keys())
        for prim in self._primitives.values():
            if isinstance(prim, PCB_PrimitiveComponent):
                for pad in prim.pads:
                    if pad.net_name and pad.pad_type != PadType.NPTH:
                        target_nets.add(pad.net_name)
            else:
                p_net = getattr(prim, "net_name", None)
                if p_net:
                    target_nets.add(p_net)

        if net_name is not None:
            ordered_nets = [net_name] if net_name in target_nets else []
        else:
            ordered_nets = sorted(target_nets)

        airwires: list[dict[str, Any]] = []

        for current_net in ordered_nets:
            items: list[dict[str, Any]] = []

            for prim in self._primitives.values():
                if isinstance(prim, PCB_PrimitiveComponent):
                    for pad in prim.pads:
                        if pad.net_name != current_net or pad.pad_type == PadType.NPTH:
                            continue
                        layers = self._pad_copper_layers(pad)
                        if not layers:
                            continue
                        w_pos = prim.world_pad_position(pad.pad_number)
                        w_rot = prim.world_pad_rotation(pad)
                        items.append(
                            {
                                "layers": layers,
                                "shape": pad_to_shape(pad, center=w_pos, rotation_deg=w_rot),
                                "is_pad": True,
                                "pos": w_pos,
                                "designator": prim.designator,
                                "pad_number": pad.pad_number,
                            }
                        )
                elif isinstance(prim, PCB_PrimitivePad):
                    if prim.net_name != current_net or prim.pad_type == PadType.NPTH:
                        continue
                    layers = self._pad_copper_layers(prim)
                    if not layers:
                        continue
                    pos = Point2D(x=prim.x, y=prim.y)
                    items.append(
                        {
                            "layers": layers,
                            "shape": pad_to_shape(prim, center=pos, rotation_deg=prim.rotation),
                            "is_pad": True,
                            "pos": pos,
                            "designator": "PAD",
                            "pad_number": prim.pad_number,
                        }
                    )
                elif isinstance(prim, PCB_PrimitiveLine):
                    if prim.net_name != current_net or not self.layer_stack.is_copper_layer(prim.layer):
                        continue
                    items.append(
                        {
                            "layers": {prim.layer},
                            "shape": ("capsule", prim.start, prim.end, prim.width * 0.5),
                            "is_pad": False,
                        }
                    )
                elif isinstance(prim, PCB_PrimitiveArc):
                    if prim.net_name != current_net or not self.layer_stack.is_copper_layer(prim.layer):
                        continue
                    pts = arc_to_polyline(
                        prim.center, prim.radius, prim.start_angle, prim.end_angle, segments=16
                    )
                    items.append(
                        {
                            "layers": {prim.layer},
                            "shape": ("polyline", pts, prim.width * 0.5),
                            "is_pad": False,
                        }
                    )
                elif isinstance(prim, PCB_PrimitiveVia):
                    if prim.net_name != current_net:
                        continue
                    layers = self.layer_stack.copper_layers_between(
                        prim.start_layer, prim.end_layer
                    )
                    items.append(
                        {
                            "layers": layers,
                            "shape": ("circle", Point2D(x=prim.x, y=prim.y), prim.diameter * 0.5),
                            "is_pad": False,
                        }
                    )
                elif isinstance(prim, PCB_PrimitivePour):
                    if prim.net_name != current_net or not self.layer_stack.is_copper_layer(prim.layer):
                        continue
                    items.append(
                        {
                            "layers": {prim.layer},
                            "shape": ("polygon", prim.points),
                            "is_pad": False,
                        }
                    )

            if not items:
                continue

            copper_graph = nx.Graph()
            copper_graph.add_nodes_from(range(len(items)))
            for i in range(len(items)):
                for j in range(i + 1, len(items)):
                    if not (items[i]["layers"] & items[j]["layers"]):
                        continue
                    if (
                        distance_between_shapes(items[i]["shape"], items[j]["shape"])
                        <= _COPPER_CONNECTIVITY_TOL_MM
                    ):
                        copper_graph.add_edge(i, j)

            pad_islands: list[list[dict[str, Any]]] = []
            for comp_indices in nx.connected_components(copper_graph):
                island_pads = [items[idx] for idx in comp_indices if items[idx]["is_pad"]]
                if island_pads:
                    pad_islands.append(island_pads)

            if len(pad_islands) < 2:
                continue

            island_graph = nx.Graph()
            island_graph.add_nodes_from(range(len(pad_islands)))
            for u in range(len(pad_islands)):
                for v in range(u + 1, len(pad_islands)):
                    best_pair: tuple[dict[str, Any], dict[str, Any], float] | None = None
                    for pa in pad_islands[u]:
                        for pb in pad_islands[v]:
                            dist = distance_point_to_point(pa["pos"], pb["pos"])
                            if best_pair is None or dist < best_pair[2]:
                                best_pair = (pa, pb, dist)
                    assert best_pair is not None
                    island_graph.add_edge(
                        u,
                        v,
                        weight=best_pair[2],
                        pa=best_pair[0],
                        pb=best_pair[1],
                    )

            mst = nx.minimum_spanning_tree(island_graph, weight="weight")
            net_airwires: list[dict[str, Any]] = []
            for _, _, data in mst.edges(data=True):
                pa = data["pa"]
                pb = data["pb"]
                pos_a: Point2D = pa["pos"]
                pos_b: Point2D = pb["pos"]
                net_airwires.append(
                    {
                        "net_name": current_net,
                        "from_pos": (pos_a.x, pos_a.y),
                        "to_pos": (pos_b.x, pos_b.y),
                        "from_designator": pa["designator"],
                        "from_pad": pa["pad_number"],
                        "to_designator": pb["designator"],
                        "to_pad": pb["pad_number"],
                        "length_mm": float(data["weight"]),
                    }
                )
            net_airwires.sort(
                key=lambda w: (w["from_designator"], w["from_pad"], w["to_designator"], w["to_pad"])
            )
            airwires.extend(net_airwires)

        return airwires

    def to_dict(self) -> dict[str, Any]:
        """Serialize the PCB document, stackup, outline, nets, and primitives to a dict."""
        serialized_primitives: list[dict[str, Any]] = []
        for prim in self._primitives.values():
            kind = _CLASS_TO_CANONICAL_KIND[type(prim)]
            serialized_primitives.append(
                {"kind": kind, "data": prim.model_dump(mode="json")}
            )
        return {
            "doc_uuid": self.doc_uuid,
            "name": self.name,
            "copper_layers": self.copper_layers,
            "outline": [pt.model_dump(mode="json") for pt in self._outline],
            "nets": [net.model_dump(mode="json") for net in self.list_nets()],
            "primitives": serialized_primitives,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PCB_Document:
        """Deserialize a PCB_Document from a plain dictionary (empty dict -> default empty board)."""
        if not isinstance(data, dict):
            raise ValidationError("PCB_Document data must be a dictionary")
        if not data:
            return cls()

        doc = cls(
            doc_uuid=data.get("doc_uuid"),
            name=data.get("name", "Board1"),
            copper_layers=data.get("copper_layers", 2),
        )

        raw_outline = data.get("outline", [])
        if not isinstance(raw_outline, list):
            raise ValidationError("PCB_Document 'outline' must be a list")
        if raw_outline:
            try:
                pts = [Point2D.model_validate(item) for item in raw_outline]
            except PydanticValidationError as exc:
                raise ValidationError(f"Invalid board outline point schema: {exc}") from exc
            doc.set_board_outline(pts, auto_close=False)

        raw_nets = data.get("nets", [])
        if not isinstance(raw_nets, list):
            raise ValidationError("PCB_Document 'nets' must be a list")
        try:
            for net_item in raw_nets:
                net_obj = PCB_Net.model_validate(net_item)
                doc._nets[net_obj.name] = net_obj
        except PydanticValidationError as exc:
            raise ValidationError(f"Invalid PCB net schema: {exc}") from exc

        raw_primitives = data.get("primitives", [])
        if not isinstance(raw_primitives, list):
            raise ValidationError("PCB_Document 'primitives' must be a list")
        try:
            for item in raw_primitives:
                if not isinstance(item, dict) or "kind" not in item or "data" not in item:
                    raise ValidationError(
                        "Each serialized primitive must be an object with 'kind' and 'data'"
                    )
                kind_key = str(item["kind"]).strip().lower()
                entry = _PRIMITIVE_KIND_MAP.get(kind_key)
                if entry is None:
                    raise ValidationError(
                        f"Unknown PCB primitive kind in serialized data: {item['kind']!r}"
                    )
                _, model_cls = entry
                prim = model_cls.model_validate(item["data"])
                doc._register_primitive(prim)
        except PydanticValidationError as exc:
            raise ValidationError(f"Invalid PCB primitive schema: {exc}") from exc

        return doc
