"""Schematic document model, primitive CRUD, annotation, and serialization."""

from __future__ import annotations

import copy
import re
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, ValidationError as PydanticValidationError

from jlceda.core.errors import ConflictError, NotFoundError, ValidationError
from jlceda.core.geometry import Point2D
from jlceda.core.validation import require_non_empty_str, require_uuid
from jlceda.lib.models import LIB_Device, LIB_Symbol
from jlceda.sch.primitives import (
    SCH_PrimitiveArc,
    SCH_PrimitiveBus,
    SCH_PrimitiveCircle,
    SCH_PrimitiveComponent,
    SCH_PrimitiveJunction,
    SCH_PrimitiveLine,
    SCH_PrimitiveNetFlag,
    SCH_PrimitiveNetPort,
    SCH_PrimitivePin,
    SCH_PrimitivePolygon,
    SCH_PrimitiveRectangle,
    SCH_PrimitiveText,
    SCH_PrimitiveWire,
)

_PRIMITIVE_KIND_MAP: dict[str, tuple[str, type[BaseModel]]] = {
    "component": ("component", SCH_PrimitiveComponent),
    "sch_primitivecomponent": ("component", SCH_PrimitiveComponent),
    "wire": ("wire", SCH_PrimitiveWire),
    "sch_primitivewire": ("wire", SCH_PrimitiveWire),
    "bus": ("bus", SCH_PrimitiveBus),
    "sch_primitivebus": ("bus", SCH_PrimitiveBus),
    "net_flag": ("net_flag", SCH_PrimitiveNetFlag),
    "netflag": ("net_flag", SCH_PrimitiveNetFlag),
    "sch_primitivenetflag": ("net_flag", SCH_PrimitiveNetFlag),
    "net_port": ("net_port", SCH_PrimitiveNetPort),
    "netport": ("net_port", SCH_PrimitiveNetPort),
    "sch_primitivenetport": ("net_port", SCH_PrimitiveNetPort),
    "junction": ("junction", SCH_PrimitiveJunction),
    "sch_primitivejunction": ("junction", SCH_PrimitiveJunction),
    "text": ("text", SCH_PrimitiveText),
    "sch_primitivetext": ("text", SCH_PrimitiveText),
    "line": ("line", SCH_PrimitiveLine),
    "sch_primitiveline": ("line", SCH_PrimitiveLine),
    "arc": ("arc", SCH_PrimitiveArc),
    "sch_primitivearc": ("arc", SCH_PrimitiveArc),
    "circle": ("circle", SCH_PrimitiveCircle),
    "sch_primitivecircle": ("circle", SCH_PrimitiveCircle),
    "rectangle": ("rectangle", SCH_PrimitiveRectangle),
    "sch_primitiverectangle": ("rectangle", SCH_PrimitiveRectangle),
    "polygon": ("polygon", SCH_PrimitivePolygon),
    "sch_primitivepolygon": ("polygon", SCH_PrimitivePolygon),
}

_CLASS_TO_CANONICAL_KIND: dict[type[BaseModel], str] = {
    SCH_PrimitiveComponent: "component",
    SCH_PrimitiveWire: "wire",
    SCH_PrimitiveBus: "bus",
    SCH_PrimitiveNetFlag: "net_flag",
    SCH_PrimitiveNetPort: "net_port",
    SCH_PrimitiveJunction: "junction",
    SCH_PrimitiveText: "text",
    SCH_PrimitiveLine: "line",
    SCH_PrimitiveArc: "arc",
    SCH_PrimitiveCircle: "circle",
    SCH_PrimitiveRectangle: "rectangle",
    SCH_PrimitivePolygon: "polygon",
}


def _coerce_point(pt: Point2D | tuple[float, float]) -> Point2D:
    if isinstance(pt, Point2D):
        return pt
    if isinstance(pt, (tuple, list)) and len(pt) == 2:
        return Point2D(x=pt[0], y=pt[1])
    raise ValidationError(f"Expected Point2D or (x, y) tuple, got {pt!r}")


class SCH_Document:
    """In-memory schematic sheet container supporting primitive CRUD and JSON serialization."""

    def __init__(
        self,
        doc_uuid: str | None = None,
        name: str = "Sheet1",
        sheet_number: int = 1,
    ) -> None:
        self.doc_uuid: str = require_uuid(doc_uuid)
        self.name: str = require_non_empty_str(name, "name")
        if isinstance(sheet_number, bool) or not isinstance(sheet_number, int) or sheet_number < 1:
            raise ValidationError(
                f"sheet_number must be an integer >= 1, got {sheet_number!r}"
            )
        self.sheet_number: int = sheet_number
        self._primitives: dict[str, BaseModel] = {}

    @property
    def uuid(self) -> str:
        """Alias for doc_uuid."""
        return self.doc_uuid

    def _register_primitive(self, primitive: BaseModel) -> Any:
        uid = getattr(primitive, "uuid", None)
        if not isinstance(uid, str):
            raise ValidationError("Primitive must define a valid uuid")
        if uid in self._primitives:
            raise ConflictError(
                f"Duplicate primitive uuid {uid!r} in schematic {self.name!r}",
                details={"uuid": uid, "sheet": self.name},
            )
        self._primitives[uid] = primitive
        return primitive

    def place_device(
        self,
        device: LIB_Device,
        symbol: LIB_Symbol,
        designator: str,
        x: float,
        y: float,
        rotation: float = 0.0,
        mirrored: bool = False,
        value: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> SCH_PrimitiveComponent:
        """Instantiate a library device and symbol onto this schematic sheet."""
        if not isinstance(device, LIB_Device):
            raise ValidationError("device must be a LIB_Device instance")
        if not isinstance(symbol, LIB_Symbol):
            raise ValidationError("symbol must be a LIB_Symbol instance")
        if symbol.uuid != device.symbol_uuid:
            raise ValidationError(
                f"Symbol UUID {symbol.uuid!r} does not match device {device.name!r} "
                f"expected symbol_uuid {device.symbol_uuid!r}",
                details={
                    "device_uuid": device.uuid,
                    "expected_symbol_uuid": device.symbol_uuid,
                    "actual_symbol_uuid": symbol.uuid,
                },
            )
        require_non_empty_str(designator, "designator")

        merged_attrs = copy.deepcopy(device.attributes)
        if device.lcsc_part and "lcsc_part" not in merged_attrs:
            merged_attrs["lcsc_part"] = device.lcsc_part
        if device.mpn and "mpn" not in merged_attrs:
            merged_attrs["mpn"] = device.mpn
        if device.manufacturer and "manufacturer" not in merged_attrs:
            merged_attrs["manufacturer"] = device.manufacturer
        if attributes is not None:
            if not isinstance(attributes, dict):
                raise ValidationError("attributes must be a dictionary")
            merged_attrs.update(copy.deepcopy(attributes))

        resolved_value = (
            str(merged_attrs.get("value", ""))
            if value is None
            else str(value)
        )
        bom_exclude = bool(merged_attrs.get("bom_exclude", False))

        pins = [
            SCH_PrimitivePin(
                pin_number=pin.pin_number,
                pin_name=pin.pin_name,
                electrical_type=pin.electrical_type,
                x=pin.x,
                y=pin.y,
                rotation=pin.rotation,
                length=pin.length,
                net_override=pin.net_override,
            )
            for pin in symbol.pins
        ]
        component = SCH_PrimitiveComponent(
            designator=designator,
            device_uuid=device.uuid,
            symbol_uuid=symbol.uuid,
            footprint_uuid=device.footprint_uuid,
            is_virtual=device.is_virtual,
            name=device.name,
            value=resolved_value,
            x=x,
            y=y,
            rotation=rotation,
            mirrored=mirrored,
            pins=pins,
            attributes=merged_attrs,
            bom_exclude=bom_exclude,
        )
        return self.create_component(component)

    def create_component(self, component: SCH_PrimitiveComponent) -> SCH_PrimitiveComponent:
        """Add an SCH_PrimitiveComponent, permitting duplicate or '?' designators (rejects duplicate uuid)."""
        if not isinstance(component, SCH_PrimitiveComponent):
            raise ValidationError("component must be an SCH_PrimitiveComponent instance")
        return self._register_primitive(component)

    def create_wire(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        net_name: str | None = None,
    ) -> SCH_PrimitiveWire:
        """Create and add an electrical wire polyline."""
        coerced = [_coerce_point(pt) for pt in points]
        wire = SCH_PrimitiveWire(points=coerced, net_name=net_name)
        return self._register_primitive(wire)

    def create_bus(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        bus_name: str,
        members: list[str] | None = None,
    ) -> SCH_PrimitiveBus:
        """Create and add a signal bus polyline."""
        coerced = [_coerce_point(pt) for pt in points]
        bus = SCH_PrimitiveBus(
            points=coerced,
            bus_name=bus_name,
            members=list(members) if members is not None else [],
        )
        return self._register_primitive(bus)

    def create_net_flag(
        self,
        net_name: str,
        x: float,
        y: float,
        flag_type: str = "NET_LABEL",
        rotation: float = 0.0,
    ) -> SCH_PrimitiveNetFlag:
        """Create and add a net label, power flag, or GND flag."""
        flag = SCH_PrimitiveNetFlag(
            net_name=net_name,
            flag_type=flag_type,
            x=x,
            y=y,
            rotation=rotation,
        )
        return self._register_primitive(flag)

    def create_net_port(
        self,
        net_name: str,
        x: float,
        y: float,
        direction: str = "BIDIRECTIONAL",
        sheet_link: str | None = None,
    ) -> SCH_PrimitiveNetPort:
        """Create and add a cross-sheet net port."""
        port = SCH_PrimitiveNetPort(
            net_name=net_name,
            direction=direction,
            x=x,
            y=y,
            sheet_link=sheet_link,
        )
        return self._register_primitive(port)

    def create_junction(self, x: float, y: float) -> SCH_PrimitiveJunction:
        """Create and add an explicit electrical wire junction."""
        junction = SCH_PrimitiveJunction(x=x, y=y)
        return self._register_primitive(junction)

    def create_text(
        self,
        text: str,
        x: float,
        y: float,
        font_size: float = 1.8,
        rotation: float = 0.0,
    ) -> SCH_PrimitiveText:
        """Create and add a schematic text annotation."""
        item = SCH_PrimitiveText(
            text=text,
            x=x,
            y=y,
            font_size=font_size,
            rotation=rotation,
        )
        return self._register_primitive(item)

    def create_line(
        self,
        start: Point2D | tuple[float, float],
        end: Point2D | tuple[float, float],
        width: float = 0.25,
    ) -> SCH_PrimitiveLine:
        """Create and add a non-electrical graphic line."""
        line = SCH_PrimitiveLine(
            start=_coerce_point(start),
            end=_coerce_point(end),
            width=width,
        )
        return self._register_primitive(line)

    def create_arc(
        self,
        center: Point2D | tuple[float, float],
        radius: float,
        start_angle: float,
        end_angle: float,
        width: float = 0.25,
    ) -> SCH_PrimitiveArc:
        """Create and add a non-electrical graphic circular arc."""
        arc = SCH_PrimitiveArc(
            center=_coerce_point(center),
            radius=radius,
            start_angle=start_angle,
            end_angle=end_angle,
            width=width,
        )
        return self._register_primitive(arc)

    def create_circle(
        self,
        center: Point2D | tuple[float, float],
        radius: float,
        width: float = 0.25,
        filled: bool = False,
    ) -> SCH_PrimitiveCircle:
        """Create and add a non-electrical graphic circle."""
        circle = SCH_PrimitiveCircle(
            center=_coerce_point(center),
            radius=radius,
            width=width,
            filled=filled,
        )
        return self._register_primitive(circle)

    def create_rectangle(
        self,
        x: float,
        y: float,
        width: float,
        height: float,
        stroke_width: float = 0.25,
        filled: bool = False,
    ) -> SCH_PrimitiveRectangle:
        """Create and add a non-electrical graphic rectangle."""
        rect = SCH_PrimitiveRectangle(
            x=x,
            y=y,
            width=width,
            height=height,
            stroke_width=stroke_width,
            filled=filled,
        )
        return self._register_primitive(rect)

    def create_polygon(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        stroke_width: float = 0.25,
        filled: bool = False,
    ) -> SCH_PrimitivePolygon:
        """Create and add a non-electrical graphic polygon."""
        coerced = [_coerce_point(pt) for pt in points]
        polygon = SCH_PrimitivePolygon(
            points=coerced,
            stroke_width=stroke_width,
            filled=filled,
        )
        return self._register_primitive(polygon)

    def get_primitive(self, primitive_uuid: str) -> BaseModel:
        """Retrieve a primitive by UUID or raise NotFoundError."""
        require_non_empty_str(primitive_uuid, "primitive_uuid")
        prim = self._primitives.get(primitive_uuid)
        if prim is None:
            raise NotFoundError(
                f"Schematic primitive not found: {primitive_uuid}",
                details={"primitive_uuid": primitive_uuid, "sheet": self.name},
            )
        return prim

    def delete_primitive(self, primitive_uuid: str) -> bool:
        """Delete a primitive by UUID, returning True if removed or False if absent."""
        require_non_empty_str(primitive_uuid, "primitive_uuid")
        if primitive_uuid in self._primitives:
            del self._primitives[primitive_uuid]
            return True
        return False

    def list_primitives(self, kind: str | None = None) -> list[BaseModel]:
        """List all primitives, optionally filtered by primitive kind or class name."""
        if kind is None:
            return list(self._primitives.values())
        require_non_empty_str(kind, "kind")
        entry = _PRIMITIVE_KIND_MAP.get(kind.strip().lower())
        if entry is None:
            raise ValidationError(
                f"Unknown schematic primitive kind: {kind!r}",
                details={"kind": kind},
            )
        _, model_cls = entry
        return [p for p in self._primitives.values() if isinstance(p, model_cls)]

    def auto_annotate(self) -> dict[str, str]:
        """Assign sequential numbers to unannotated '?' designators while preserving existing ones."""
        components = [
            p for p in self._primitives.values() if isinstance(p, SCH_PrimitiveComponent)
        ]
        used_numbers: dict[str, set[int]] = {}
        num_pattern = re.compile(r"^(.+?)(\d+)[A-Za-z]*$")

        for comp in components:
            if "?" in comp.designator:
                continue
            match = num_pattern.match(comp.designator)
            if match:
                prefix, num_str = match.group(1), match.group(2)
                used_numbers.setdefault(prefix, set()).add(int(num_str))

        assigned: dict[str, str] = {}
        for comp in components:
            if "?" not in comp.designator:
                continue
            prefix = comp.designator.replace("?", "").strip()
            if not prefix:
                prefix = str(comp.attributes.get("designator_prefix", "U"))
            used = used_numbers.setdefault(prefix, set())
            candidate = 1
            while candidate in used:
                candidate += 1
            used.add(candidate)
            new_designator = f"{prefix}{candidate}"
            comp.designator = new_designator
            assigned[comp.uuid] = new_designator
        return assigned

    def to_dict(self) -> dict[str, Any]:
        """Serialize the schematic document and all primitives to a JSON-compatible dictionary."""
        serialized_primitives: list[dict[str, Any]] = []
        for prim in self._primitives.values():
            kind = _CLASS_TO_CANONICAL_KIND[type(prim)]
            serialized_primitives.append(
                {"kind": kind, "data": prim.model_dump(mode="json")}
            )
        return {
            "doc_uuid": self.doc_uuid,
            "name": self.name,
            "sheet_number": self.sheet_number,
            "primitives": serialized_primitives,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SCH_Document:
        """Deserialize an SCH_Document from a plain dictionary."""
        if not isinstance(data, dict):
            raise ValidationError("SCH_Document data must be a dictionary")
        if not data:
            return cls()

        doc = cls(
            doc_uuid=data.get("doc_uuid"),
            name=data.get("name", "Sheet1"),
            sheet_number=data.get("sheet_number", 1),
        )
        raw_primitives = data.get("primitives", [])
        if not isinstance(raw_primitives, list):
            raise ValidationError("SCH_Document 'primitives' must be a list")

        try:
            for item in raw_primitives:
                if not isinstance(item, dict) or "kind" not in item or "data" not in item:
                    raise ValidationError(
                        "Each serialized primitive must be an object with 'kind' and 'data'"
                    )
                kind_key = str(item["kind"]).strip().lower()
                entry = _PRIMITIVE_KIND_MAP.get(kind_key)
                if entry is None:
                    raise ValidationError(f"Unknown primitive kind in serialized data: {item['kind']!r}")
                _, model_cls = entry
                prim = model_cls.model_validate(item["data"])
                doc._register_primitive(prim)
        except PydanticValidationError as exc:
            raise ValidationError(f"Invalid schematic primitive schema: {exc}") from exc

        return doc
