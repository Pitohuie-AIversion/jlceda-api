"""Component library domain models and enumerations."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import Field, ValidationInfo, field_validator, model_validator

from jlceda.core.errors import NotFoundError, ValidationError
from jlceda.core.geometry import BBox
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import (
    require_finite,
    require_non_empty_str,
    require_non_negative,
    require_positive,
    require_uuid,
)

_ALLOWED_SIM_MODEL_TYPES = frozenset({"SPICE_SUBCKT", "SPICE_MODEL", "IBIS"})


class LIB_Classification(str, Enum):
    """Standard component categories in the library."""

    RESISTOR = "RESISTOR"
    CAPACITOR = "CAPACITOR"
    INDUCTOR = "INDUCTOR"
    DIODE = "DIODE"
    TRANSISTOR = "TRANSISTOR"
    IC = "IC"
    CONNECTOR = "CONNECTOR"
    POWER = "POWER"
    MECHANICAL = "MECHANICAL"
    OTHER = "OTHER"


class PinElectricalType(str, Enum):
    """Schematic pin electrical type for ERC validation."""

    INPUT = "INPUT"
    OUTPUT = "OUTPUT"
    BIDIRECTIONAL = "BIDIRECTIONAL"
    POWER_IN = "POWER_IN"
    POWER_OUT = "POWER_OUT"
    PASSIVE = "PASSIVE"
    OPEN_COLLECTOR = "OPEN_COLLECTOR"
    NC = "NC"
    UNSPECIFIED = "UNSPECIFIED"


class PadShape(str, Enum):
    """Footprint pad geometric shape."""

    RECT = "RECT"
    ROUND = "ROUND"
    OVAL = "OVAL"
    POLYGON = "POLYGON"


class PadType(str, Enum):
    """Footprint pad mounting/plating type."""

    SMD = "SMD"
    THT = "THT"
    NPTH = "NPTH"


class LIB_SymbolPin(JlcBaseModel):
    """Schematic symbol pin definition."""

    pin_number: str
    pin_name: str
    electrical_type: PinElectricalType = PinElectricalType.PASSIVE
    x: float
    y: float
    rotation: float = 0.0
    length: float = 2.54
    net_override: str | None = None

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


class LIB_Symbol(JlcBaseModel):
    """Schematic symbol asset containing pins and graphic primitives."""

    uuid: str = Field(default_factory=require_uuid)
    name: str
    designator_prefix: str = "U"
    pins: list[LIB_SymbolPin] = Field(default_factory=list)
    graphics: list[dict[str, Any]] = Field(default_factory=list)
    properties: dict[str, str] = Field(default_factory=dict)

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("name", "designator_prefix")
    @classmethod
    def _validate_non_empty(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value")

    def get_pin(self, pin_number: str) -> LIB_SymbolPin:
        """Return pin matching pin_number or raise NotFoundError."""
        require_non_empty_str(pin_number, "pin_number")
        for pin in self.pins:
            if pin.pin_number == pin_number:
                return pin
        raise NotFoundError(
            f"Pin {pin_number!r} not found in symbol {self.name!r}",
            details={"symbol_uuid": self.uuid, "pin_number": pin_number},
        )

    def validate_symbol(self) -> list[str]:
        """Validate symbol integrity and return a list of issue messages."""
        issues: list[str] = []
        seen_pins: set[str] = set()
        for pin in self.pins:
            if pin.pin_number in seen_pins:
                issues.append(f"Duplicate pin_number {pin.pin_number!r} in symbol {self.name!r}")
            else:
                seen_pins.add(pin.pin_number)
        return issues


class LIB_FootprintPad(JlcBaseModel):
    """PCB footprint pad definition."""

    pad_number: str
    shape: PadShape = PadShape.RECT
    pad_type: PadType = PadType.SMD
    x: float
    y: float
    width: float
    height: float
    drill_diameter: float = 0.0
    layer: int = 1
    rotation: float = 0.0

    @field_validator("pad_number")
    @classmethod
    def _validate_pad_number(cls, value: str) -> str:
        return require_non_empty_str(value, "pad_number")

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _validate_finite_coords(cls, value: Any, info: ValidationInfo) -> float:
        return require_finite(value, info.field_name or "value")

    @field_validator("width", "height", mode="before")
    @classmethod
    def _validate_positive_size(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator("drill_diameter", mode="before")
    @classmethod
    def _validate_drill_non_negative(cls, value: Any) -> float:
        return require_non_negative(value, "drill_diameter")

    @field_validator("layer", mode="before")
    @classmethod
    def _validate_layer(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError(
                f"layer must be an integer, got {type(value).__name__}",
                details={"field": "layer"},
            )
        return value

    @model_validator(mode="after")
    def _validate_pad_geometry(self) -> LIB_FootprintPad:
        if self.pad_type in (PadType.THT, PadType.NPTH) and self.drill_diameter <= 0.0:
            raise ValidationError(
                f"{self.pad_type.value} pad {self.pad_number!r} requires drill_diameter > 0",
                details={"pad_number": self.pad_number, "drill_diameter": self.drill_diameter},
            )
        if self.pad_type == PadType.THT and self.drill_diameter >= min(self.width, self.height):
            raise ValidationError(
                f"THT pad {self.pad_number!r} drill_diameter ({self.drill_diameter}) "
                f"must be < min(width, height) ({min(self.width, self.height)})",
                details={
                    "pad_number": self.pad_number,
                    "drill_diameter": self.drill_diameter,
                    "width": self.width,
                    "height": self.height,
                },
            )
        return self


class LIB_Footprint(JlcBaseModel):
    """PCB footprint asset containing pads, silkscreen, courtyard, and 3D model ref."""

    uuid: str = Field(default_factory=require_uuid)
    name: str
    pads: list[LIB_FootprintPad] = Field(default_factory=list)
    silkscreen: list[dict[str, Any]] = Field(default_factory=list)
    courtyard: BBox | None = None
    step_model: str | None = None

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return require_non_empty_str(value, "name")

    def get_pad(self, pad_number: str) -> LIB_FootprintPad:
        """Return pad matching pad_number or raise NotFoundError."""
        require_non_empty_str(pad_number, "pad_number")
        for pad in self.pads:
            if pad.pad_number == pad_number:
                return pad
        raise NotFoundError(
            f"Pad {pad_number!r} not found in footprint {self.name!r}",
            details={"footprint_uuid": self.uuid, "pad_number": pad_number},
        )

    def validate_footprint(self) -> list[str]:
        """Validate footprint integrity and return a list of issue messages."""
        issues: list[str] = []
        seen_pads: set[str] = set()
        for pad in self.pads:
            if pad.pad_number in seen_pads:
                issues.append(f"Duplicate pad_number {pad.pad_number!r} in footprint {self.name!r}")
            else:
                seen_pads.add(pad.pad_number)
            if pad.pad_type == PadType.THT and pad.drill_diameter >= min(pad.width, pad.height):
                issues.append(
                    f"THT pad {pad.pad_number!r} drill_diameter >= min(width, height)"
                )
        return issues


class LIB_SimulationModel(JlcBaseModel):
    """SPICE / IBIS simulation model asset."""

    uuid: str = Field(default_factory=require_uuid)
    name: str
    model_type: str
    spice_text: str
    pin_order: list[str] = Field(default_factory=list)

    @field_validator("uuid")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("name", "spice_text")
    @classmethod
    def _validate_non_empty(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value")

    @field_validator("model_type")
    @classmethod
    def _validate_model_type(cls, value: str) -> str:
        if not isinstance(value, str) or value not in _ALLOWED_SIM_MODEL_TYPES:
            raise ValidationError(
                f"Unsupported simulation model_type {value!r}; expected one of {sorted(_ALLOWED_SIM_MODEL_TYPES)}",
                details={"model_type": value},
            )
        return value


class LIB_Device(JlcBaseModel):
    """Complete component device binding a symbol, optional footprint, and metadata."""

    uuid: str = Field(default_factory=require_uuid)
    name: str
    lcsc_part: str | None = None
    mpn: str | None = None
    manufacturer: str | None = None
    classification: LIB_Classification = LIB_Classification.OTHER
    symbol_uuid: str
    footprint_uuid: str | None = None
    is_virtual: bool = False
    pin_map: dict[str, str] = Field(default_factory=dict)
    simulation_model_uuid: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("uuid", "symbol_uuid")
    @classmethod
    def _validate_required_uuids(cls, value: str) -> str:
        return require_uuid(value)

    @field_validator("footprint_uuid", "simulation_model_uuid")
    @classmethod
    def _validate_optional_uuids(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_uuid(value)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return require_non_empty_str(value, "name")
