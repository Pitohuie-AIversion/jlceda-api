"""Schematic primitives domain models."""

from __future__ import annotations

from typing import Any

from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.errors import NotFoundError, ValidationError
from jlceda.core.geometry import Point2D, distance_point_to_point, rotate_point
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import (
    require_finite,
    require_non_empty_str,
    require_non_negative,
    require_positive,
    require_uuid,
)
from jlceda.lib.models import PinElectricalType

_ALLOWED_FLAG_TYPES = frozenset({"NET_LABEL", "POWER", "GND"})
_ALLOWED_PORT_DIRECTIONS = frozenset({"INPUT", "OUTPUT", "BIDIRECTIONAL"})


def _polyline_length(points: list[Point2D]) -> float:
    return sum(
        distance_point_to_point(points[i], points[i + 1])
        for i in range(len(points) - 1)
    )


class SCH_PrimitivePin(JlcBaseModel):
    """Schematic component pin instance."""

    uuid: str = Field(default_factory=require_uuid)
    pin_number: str
    pin_name: str
    electrical_type: PinElectricalType = PinElectricalType.PASSIVE
    x: float
    y: float
    rotation: float = 0.0
    length: float = 2.54
    net_override: str | None = None

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("pin_number", "pin_name")
    @classmethod
    def _validate_non_empty(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value")

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _validate_finite_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")

    @field_validator("length", mode="before")
    @classmethod
    def _validate_length(cls, value: Any) -> float:
        return require_non_negative(value, "length")

    @field_validator("net_override")
    @classmethod
    def _validate_net_override(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_non_empty_str(value, "net_override")


class SCH_PrimitiveComponent(JlcBaseModel):
    """Placed schematic component instance."""

    uuid: str = Field(default_factory=require_uuid)
    designator: str
    device_uuid: str
    symbol_uuid: str
    footprint_uuid: str | None = None
    is_virtual: bool = False
    name: str
    value: str = ""
    x: float
    y: float
    rotation: float = 0.0
    mirrored: bool = False
    pins: list[SCH_PrimitivePin] = Field(default_factory=list)
    attributes: dict[str, Any] = Field(default_factory=dict)
    bom_exclude: bool = False

    @field_validator("uuid", "device_uuid", "symbol_uuid")
    @classmethod
    def _validate_required_uuids(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("footprint_uuid")
    @classmethod
    def _validate_footprint_uuid(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_uuid(value)

    @field_validator("designator", "name")
    @classmethod
    def _validate_non_empty(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value")

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _validate_finite_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")

    def world_pin_position(self, pin_number: str) -> Point2D:
        """Transform local pin coordinates using component mirror, rotation, and translation."""
        require_non_empty_str(pin_number, "pin_number")
        target_pin = next((p for p in self.pins if p.pin_number == pin_number), None)
        if target_pin is None:
            raise NotFoundError(
                f"Pin {pin_number!r} not found on component {self.designator!r}",
                details={"component_uuid": self.uuid, "pin_number": pin_number},
            )
        rotated = rotate_point(
            Point2D(x=target_pin.x, y=target_pin.y),
            Point2D(x=0.0, y=0.0),
            self.rotation,
            mirrored=self.mirrored,
        )
        return Point2D(x=self.x + rotated.x, y=self.y + rotated.y)


class SCH_PrimitiveWire(JlcBaseModel):
    """Electrical schematic wire polyline."""

    uuid: str = Field(default_factory=require_uuid)
    points: list[Point2D]
    net_name: str | None = None

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("points")
    @classmethod
    def _validate_points(cls, value: list[Point2D]) -> list[Point2D]:
        if len(value) < 2:
            raise ValidationError("Wire must have at least 2 points")
        if _polyline_length(value) <= 1e-12:
            raise ValidationError("Wire must have non-zero total length")
        return value

    @field_validator("net_name")
    @classmethod
    def _validate_net_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_non_empty_str(value, "net_name")


class SCH_PrimitiveBus(JlcBaseModel):
    """Schematic signal bus polyline."""

    uuid: str = Field(default_factory=require_uuid)
    points: list[Point2D]
    bus_name: str
    members: list[str] = Field(default_factory=list)

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("bus_name")
    @classmethod
    def _validate_bus_name(cls, value: str) -> str:
        return require_non_empty_str(value, "bus_name")

    @field_validator("points")
    @classmethod
    def _validate_points(cls, value: list[Point2D]) -> list[Point2D]:
        if len(value) < 2:
            raise ValidationError("Bus must have at least 2 points")
        if _polyline_length(value) <= 1e-12:
            raise ValidationError("Bus must have non-zero total length")
        return value


class SCH_PrimitiveNetFlag(JlcBaseModel):
    """Net label, power flag, or ground flag attached to a schematic point."""

    uuid: str = Field(default_factory=require_uuid)
    net_name: str
    flag_type: str = "NET_LABEL"
    x: float
    y: float
    rotation: float = 0.0

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("net_name")
    @classmethod
    def _validate_net_name(cls, value: str) -> str:
        return require_non_empty_str(value, "net_name")

    @field_validator("flag_type")
    @classmethod
    def _validate_flag_type(cls, value: str) -> str:
        if not isinstance(value, str) or value not in _ALLOWED_FLAG_TYPES:
            raise ValidationError(
                f"Invalid flag_type {value!r}; expected one of {sorted(_ALLOWED_FLAG_TYPES)}"
            )
        return value

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _validate_finite_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")


class SCH_PrimitiveNetPort(JlcBaseModel):
    """Cross-sheet electrical net port."""

    uuid: str = Field(default_factory=require_uuid)
    net_name: str
    direction: str = "BIDIRECTIONAL"
    x: float
    y: float
    sheet_link: str | None = None

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("net_name")
    @classmethod
    def _validate_net_name(cls, value: str) -> str:
        return require_non_empty_str(value, "net_name")

    @field_validator("direction")
    @classmethod
    def _validate_direction(cls, value: str) -> str:
        if not isinstance(value, str) or value not in _ALLOWED_PORT_DIRECTIONS:
            raise ValidationError(
                f"Invalid port direction {value!r}; expected one of {sorted(_ALLOWED_PORT_DIRECTIONS)}"
            )
        return value

    @field_validator("x", "y", mode="before")
    @classmethod
    def _validate_finite_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")


class SCH_PrimitiveJunction(JlcBaseModel):
    """Explicit electrical junction connecting intersecting wires."""

    uuid: str = Field(default_factory=require_uuid)
    x: float
    y: float

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("x", "y", mode="before")
    @classmethod
    def _validate_finite_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")


class SCH_PrimitiveText(JlcBaseModel):
    """Graphic text annotation on a schematic sheet."""

    uuid: str = Field(default_factory=require_uuid)
    text: str
    x: float
    y: float
    font_size: float = 1.8
    rotation: float = 0.0

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("text")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        return require_non_empty_str(value, "text")

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _validate_finite_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")

    @field_validator("font_size", mode="before")
    @classmethod
    def _validate_font_size(cls, value: Any) -> float:
        return require_positive(value, "font_size")


class SCH_PrimitiveLine(JlcBaseModel):
    """Non-electrical graphic line segment."""

    uuid: str = Field(default_factory=require_uuid)
    start: Point2D
    end: Point2D
    width: float = 0.25

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("width", mode="before")
    @classmethod
    def _validate_width(cls, value: Any) -> float:
        return require_positive(value, "width")


class SCH_PrimitiveArc(JlcBaseModel):
    """Non-electrical graphic circular arc."""

    uuid: str = Field(default_factory=require_uuid)
    center: Point2D
    radius: float
    start_angle: float
    end_angle: float
    width: float = 0.25

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("radius", "width", mode="before")
    @classmethod
    def _validate_positive_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator("start_angle", "end_angle", mode="before")
    @classmethod
    def _validate_angles(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")


class SCH_PrimitiveCircle(JlcBaseModel):
    """Non-electrical graphic circle."""

    uuid: str = Field(default_factory=require_uuid)
    center: Point2D
    radius: float
    width: float = 0.25
    filled: bool = False

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("radius", "width", mode="before")
    @classmethod
    def _validate_positive_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")


class SCH_PrimitiveRectangle(JlcBaseModel):
    """Non-electrical graphic rectangle."""

    uuid: str = Field(default_factory=require_uuid)
    x: float
    y: float
    width: float
    height: float
    stroke_width: float = 0.25
    filled: bool = False

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("x", "y", mode="before")
    @classmethod
    def _validate_finite_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")

    @field_validator("width", "height", "stroke_width", mode="before")
    @classmethod
    def _validate_positive_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")


class SCH_PrimitivePolygon(JlcBaseModel):
    """Non-electrical graphic polygon."""

    uuid: str = Field(default_factory=require_uuid)
    points: list[Point2D]
    stroke_width: float = 0.25
    filled: bool = False

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("points")
    @classmethod
    def _validate_points(cls, value: list[Point2D]) -> list[Point2D]:
        if len(value) < 3:
            raise ValidationError("Polygon must have at least 3 points")
        return value

    @field_validator("stroke_width", mode="before")
    @classmethod
    def _validate_stroke_width(cls, value: Any) -> float:
        return require_positive(value, "stroke_width")
