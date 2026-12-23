"""PCB net class and electrical net metadata models."""

from __future__ import annotations

from typing import Any

from pydantic import Field, ValidationInfo, field_validator, model_validator

from jlceda.core.errors import ValidationError
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import (
    require_non_empty_str,
    require_non_negative,
    require_positive,
)


class PCB_Net(JlcBaseModel):
    """Electrical net definition with design rule constraints and connected pad nodes."""

    name: str
    net_class: str = "Default"
    min_trace_width_mm: float = 0.15
    clearance_mm: float = 0.15
    via_diameter_mm: float = 0.45
    via_drill_mm: float = 0.25
    nodes: list[tuple[str, str]] = Field(default_factory=list)

    @field_validator("name", "net_class")
    @classmethod
    def _validate_non_empty(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value")

    @field_validator("min_trace_width_mm", "via_diameter_mm", "via_drill_mm", mode="before")
    @classmethod
    def _validate_positive_fields(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator("clearance_mm", mode="before")
    @classmethod
    def _validate_clearance(cls, value: Any) -> float:
        return require_non_negative(value, "clearance_mm")

    @model_validator(mode="after")
    def _validate_via_geometry(self) -> PCB_Net:
        if self.via_drill_mm >= self.via_diameter_mm:
            raise ValidationError(
                f"via_drill_mm ({self.via_drill_mm}) must be < via_diameter_mm ({self.via_diameter_mm})",
                details={
                    "net": self.name,
                    "via_drill_mm": self.via_drill_mm,
                    "via_diameter_mm": self.via_diameter_mm,
                },
            )
        return self
