"""Typed live-canvas DTOs and EasyEDA Pro coordinate unit conversion helpers."""

from __future__ import annotations

from typing import Any

from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.errors import ValidationError
from jlceda.core.geometry import Point2D
from jlceda.core.models import JlcBaseModel
from jlceda.core.units import Unit, from_mm, to_mm
from jlceda.core.validation import (
    require_finite,
    require_non_empty_str,
    require_non_negative,
)

SCH_COORD_MM_FACTOR = 0.254  # 1 EasyEDA Pro SCH coord unit = 0.01 inch = 10 mil = 0.254 mm


def mm_to_sch_coord(value_mm: float) -> float:
    """Convert millimeters to EasyEDA Pro schematic canvas units (0.01 inch / 10 mil)."""
    numeric = require_finite(value_mm, "value_mm")
    return numeric / SCH_COORD_MM_FACTOR


def sch_coord_to_mm(value_coord: float) -> float:
    """Convert EasyEDA Pro schematic canvas units (0.01 inch / 10 mil) to millimeters."""
    numeric = require_finite(value_coord, "value_coord")
    return numeric * SCH_COORD_MM_FACTOR


def mm_to_pcb_mil(value_mm: float) -> float:
    """Convert millimeters to EasyEDA Pro PCB canvas units (mil)."""
    return from_mm(value_mm, Unit.MIL)


def pcb_mil_to_mm(value_mil: float) -> float:
    """Convert EasyEDA Pro PCB canvas units (mil) to millimeters."""
    return to_mm(value_mil, Unit.MIL)


def _validate_finite_field(value: Any, info: ValidationInfo) -> float:
    return require_finite(value, info.field_name or "value")


def _validate_optional_finite_field(value: Any, info: ValidationInfo) -> float | None:
    if value is None:
        return None
    return require_finite(value, info.field_name or "value")


def _validate_non_negative_field(value: Any, info: ValidationInfo) -> float:
    return require_non_negative(value, info.field_name or "value")


def _validate_int_field(value: Any, info: ValidationInfo) -> int:
    field_name = info.field_name or "value"
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"{field_name} must be an integer, got {type(value).__name__}",
            details={"field": field_name, "value": repr(value)},
        )
    return int(value)


def _validate_non_negative_int_field(value: Any, info: ValidationInfo) -> int:
    parsed = _validate_int_field(value, info)
    if parsed < 0:
        field_name = info.field_name or "value"
        raise ValidationError(
            f"{field_name} must be >= 0, got {parsed}",
            details={"field": field_name, "value": parsed},
        )
    return parsed


class LivePingResult(JlcBaseModel):
    """Result returned by a live extension ``ping`` probe."""

    ok: bool
    client: str
    has_eda: bool


class LiveProjectInfo(JlcBaseModel):
    """Active EasyEDA Pro project metadata retrieved from the live desktop client."""

    uuid: str
    name: str
    friendly_name: str = ""
    description: str = ""
    items: list[dict[str, Any]] = Field(default_factory=list)


class LiveDocumentInfo(JlcBaseModel):
    """Currently active EasyEDA Pro document tab metadata."""

    uuid: str
    document_type: int
    tab_id: str = ""
    parent_project_uuid: str | None = None
    name: str = ""

    @field_validator("document_type", mode="before")
    @classmethod
    def _check_doc_type(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info)


class LiveSchPin(JlcBaseModel):
    """Schematic pin representation returned from the live canvas."""

    primitive_id: str = ""
    pin_number: str = ""
    pin_name: str = ""
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0
    net: str = ""

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _check_finite(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_finite_field(value, info)


class LiveSchComponent(JlcBaseModel):
    """Schematic component or net-flag/port instance on the live schematic canvas."""

    primitive_id: str
    designator: str = ""
    name: str = ""
    value: str = ""
    component_type: str = "part"
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0
    mirror: bool = False
    net: str = ""
    add_into_bom: bool = True
    add_into_pcb: bool = True
    supplier_id: str | None = None
    other_property: dict[str, Any] = Field(default_factory=dict)

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _check_finite(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_finite_field(value, info)


class LiveSchWire(JlcBaseModel):
    """Schematic electrical wire primitive on the live canvas."""

    primitive_id: str
    points: list[Point2D] = Field(default_factory=list)
    segments: list[list[float]] = Field(default_factory=list)
    net: str = ""
    color: str | None = None
    line_width: float | None = None

    @field_validator("line_width", mode="before")
    @classmethod
    def _check_line_width(cls, value: Any, info: ValidationInfo) -> float | None:
        return _validate_optional_finite_field(value, info)


class LiveSchText(JlcBaseModel):
    """Schematic text primitive on the live canvas."""

    primitive_id: str
    text: str
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0
    font_size: float | None = None
    color: str | None = None

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _check_finite(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_finite_field(value, info)

    @field_validator("font_size", mode="before")
    @classmethod
    def _check_font_size(cls, value: Any, info: ValidationInfo) -> float | None:
        return _validate_optional_finite_field(value, info)


class LiveSchShape(JlcBaseModel):
    """Schematic graphic shape primitive (rectangle, circle, arc, polygon, bus)."""

    primitive_id: str
    kind: str
    data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("kind")
    @classmethod
    def _check_kind(cls, value: str) -> str:
        return require_non_empty_str(value, "kind")


class LivePcbPad(JlcBaseModel):
    """PCB pad primitive on the live board canvas."""

    primitive_id: str
    pad_number: str = ""
    layer: int = 1
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0
    net: str = ""
    shape: Any = None
    hole: Any = None
    parent_component_id: str | None = None
    locked: bool = False

    @field_validator("layer", mode="before")
    @classmethod
    def _check_layer(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info)

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _check_finite(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_finite_field(value, info)


class LivePcbComponent(JlcBaseModel):
    """PCB component footprint instance on the live board canvas."""

    primitive_id: str
    designator: str = ""
    name: str = ""
    value: str = ""
    footprint_name: str = ""
    layer: int = 1
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0
    locked: bool = False
    add_into_bom: bool = True
    supplier_id: str | None = None
    pads: list[dict[str, Any]] = Field(default_factory=list)
    other_property: dict[str, Any] = Field(default_factory=dict)

    @field_validator("layer", mode="before")
    @classmethod
    def _check_layer(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info)

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _check_finite(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_finite_field(value, info)


class LivePcbTrack(JlcBaseModel):
    """PCB straight copper/graphic line segment on the live canvas."""

    primitive_id: str
    layer: int = 1
    start: Point2D
    end: Point2D
    width: float = 0.25
    net: str = ""
    locked: bool = False

    @field_validator("layer", mode="before")
    @classmethod
    def _check_layer(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info)

    @field_validator("width", mode="before")
    @classmethod
    def _check_width(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_non_negative_field(value, info)


class LivePcbArc(JlcBaseModel):
    """PCB circular arc primitive on the live canvas."""

    primitive_id: str
    layer: int = 1
    start: Point2D
    end: Point2D
    arc_angle: float = 90.0
    width: float = 0.25
    net: str = ""
    locked: bool = False

    @field_validator("layer", mode="before")
    @classmethod
    def _check_layer(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info)

    @field_validator("arc_angle", mode="before")
    @classmethod
    def _check_arc_angle(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_finite_field(value, info)

    @field_validator("width", mode="before")
    @classmethod
    def _check_width(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_non_negative_field(value, info)


class LivePcbVia(JlcBaseModel):
    """PCB via primitive on the live canvas."""

    primitive_id: str
    x: float = 0.0
    y: float = 0.0
    diameter: float = 0.6
    hole_diameter: float = 0.3
    via_type: int = 0
    net: str = ""
    locked: bool = False

    @field_validator("via_type", mode="before")
    @classmethod
    def _check_via_type(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info)

    @field_validator("x", "y", mode="before")
    @classmethod
    def _check_xy(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_finite_field(value, info)

    @field_validator("diameter", "hole_diameter", mode="before")
    @classmethod
    def _check_diameters(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_non_negative_field(value, info)


class LivePcbPolyline(JlcBaseModel):
    """PCB polygon-backed polyline (including board outline on layer 11)."""

    primitive_id: str
    layer: int = 1
    source: list[Any] = Field(default_factory=list)
    points: list[Point2D] = Field(default_factory=list)
    width: float = 0.25
    net: str = ""
    locked: bool = False

    @field_validator("layer", mode="before")
    @classmethod
    def _check_layer(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info)

    @field_validator("width", mode="before")
    @classmethod
    def _check_width(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_non_negative_field(value, info)


class LivePcbPour(JlcBaseModel):
    """PCB copper pour primitive on the live canvas."""

    primitive_id: str
    layer: int = 1
    net: str = ""
    pour_name: str = ""
    fill_method: str = "solid"
    priority: int = 0
    width: float = 0.25
    source: list[Any] = Field(default_factory=list)
    locked: bool = False

    @field_validator("layer", "priority", mode="before")
    @classmethod
    def _check_ints(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info)

    @field_validator("width", mode="before")
    @classmethod
    def _check_width(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_non_negative_field(value, info)


class LivePcbRegion(JlcBaseModel):
    """PCB rule/keepout region primitive on the live canvas (defaults to layer 12 MULTI)."""

    primitive_id: str
    layer: int = 12
    region_name: str = ""
    rule_type: list[int] = Field(default_factory=list)
    width: float = 0.25
    source: list[Any] = Field(default_factory=list)
    locked: bool = False

    @field_validator("layer", mode="before")
    @classmethod
    def _check_layer(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info)

    @field_validator("width", mode="before")
    @classmethod
    def _check_width(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_non_negative_field(value, info)


class LivePcbText(JlcBaseModel):
    """PCB string/silkscreen text primitive on the live canvas."""

    primitive_id: str
    layer: int = 3
    text: str = ""
    x: float = 0.0
    y: float = 0.0
    font_size: float = 1.0
    line_width: float = 0.15
    rotation: float = 0.0
    mirror: bool = False
    locked: bool = False

    @field_validator("layer", mode="before")
    @classmethod
    def _check_layer(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info)

    @field_validator("x", "y", "rotation", mode="before")
    @classmethod
    def _check_finite(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_finite_field(value, info)

    @field_validator("font_size", "line_width", mode="before")
    @classmethod
    def _check_non_negative(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_non_negative_field(value, info)


class LivePcbNet(JlcBaseModel):
    """PCB net metadata and length summary."""

    net: str
    color: dict[str, Any] | None = None
    length: float = 0.0

    @field_validator("length", mode="before")
    @classmethod
    def _check_length(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_non_negative_field(value, info)


class LiveLayerInfo(JlcBaseModel):
    """PCB layer descriptor returned from ``pcb_Layer.getAllLayers``."""

    id: int
    name: str
    type: str
    color: str = ""
    layer_status: int = 1
    locked: bool = False
    transparency: float = 0.0

    @field_validator("id", "layer_status", mode="before")
    @classmethod
    def _check_ints(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_int_field(value, info)

    @field_validator("transparency", mode="before")
    @classmethod
    def _check_transparency(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_finite_field(value, info)


class LiveSelectedPrimitive(JlcBaseModel):
    """Normalized currently selected primitive descriptor."""

    primitive_id: str
    primitive_type: str
    layer: int | None = None
    raw: dict[str, Any] = Field(default_factory=dict)

    @field_validator("layer", mode="before")
    @classmethod
    def _check_layer(cls, value: Any, info: ValidationInfo) -> int | None:
        if value is None:
            return None
        return _validate_int_field(value, info)


class LiveDrcViolation(JlcBaseModel):
    """Single normalized ERC or DRC violation record."""

    severity: str
    rule: str
    message: str = ""
    net: str | None = None
    primitives: list[dict[str, Any]] = Field(default_factory=list)


class LiveDrcReport(JlcBaseModel):
    """Normalized live ERC or DRC check result."""

    domain: str
    passed: bool
    strict_passed: bool
    error_count: int = 0
    warning_count: int = 0
    violations: list[LiveDrcViolation] = Field(default_factory=list)
    raw_groups: list[Any] = Field(default_factory=list)

    @field_validator("domain")
    @classmethod
    def _check_domain(cls, value: str) -> str:
        return require_non_empty_str(value, "domain")

    @field_validator("error_count", "warning_count", mode="before")
    @classmethod
    def _check_counts(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_non_negative_int_field(value, info)


class LiveExportFile(JlcBaseModel):
    """Exported manufacturing/documentation artifact retrieved from EasyEDA Pro."""

    name: str
    mime_type: str
    size: int
    data: bytes
    saved_path: str | None = None

    @field_validator("name", "mime_type")
    @classmethod
    def _check_strings(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value")

    @field_validator("size", mode="before")
    @classmethod
    def _check_size(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_non_negative_int_field(value, info)


class LiveSyncResult(JlcBaseModel):
    """Structured summary of syncing a local jlceda project onto the live canvas."""

    project_name: str
    mode: str
    schematic_pages_synced: int = 0
    boards_synced: int = 0
    created_counts: dict[str, int] = Field(default_factory=dict)
    updated_counts: dict[str, int] = Field(default_factory=dict)
    deleted_counts: dict[str, int] = Field(default_factory=dict)
    fallback_components: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    elapsed_ms: float = 0.0

    @field_validator("mode")
    @classmethod
    def _check_mode(cls, value: str) -> str:
        return require_non_empty_str(value, "mode")

    @field_validator("schematic_pages_synced", "boards_synced", mode="before")
    @classmethod
    def _check_counts(cls, value: Any, info: ValidationInfo) -> int:
        return _validate_non_negative_int_field(value, info)

    @field_validator("elapsed_ms", mode="before")
    @classmethod
    def _check_elapsed_ms(cls, value: Any, info: ValidationInfo) -> float:
        return _validate_non_negative_field(value, info)
