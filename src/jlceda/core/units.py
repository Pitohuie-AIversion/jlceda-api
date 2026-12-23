"""Coordinate and unit conversions canonicalized to millimeters (mm)."""

from __future__ import annotations

from enum import Enum

from jlceda.core.errors import ValidationError
from jlceda.core.validation import require_finite


class Unit(str, Enum):
    """Supported EDA coordinate and length units."""

    MM = "mm"
    MIL = "mil"
    INCH = "inch"
    COORD = "coord"


_FACTOR_TO_MM: dict[Unit, float] = {
    Unit.MM: 1.0,
    Unit.MIL: 0.0254,
    Unit.INCH: 25.4,
    Unit.COORD: 0.01,
}


def _parse_unit(unit: Unit | str) -> Unit:
    if isinstance(unit, Unit):
        return unit
    if isinstance(unit, str):
        try:
            return Unit(unit.lower())
        except ValueError as exc:
            raise ValidationError(
                f"Unsupported unit: {unit!r}",
                details={"unit": unit, "supported": [u.value for u in Unit]},
            ) from exc
    raise ValidationError(
        f"Unit must be Unit or str, got {type(unit).__name__}",
        details={"unit": repr(unit)},
    )


def to_mm(value: float, unit: Unit | str = Unit.MM) -> float:
    """Convert a numeric length in the given unit to millimeters."""
    numeric = require_finite(value, "value")
    parsed_unit = _parse_unit(unit)
    return numeric * _FACTOR_TO_MM[parsed_unit]


def from_mm(value_mm: float, unit: Unit | str = Unit.MM) -> float:
    """Convert a numeric length in millimeters to the target unit."""
    numeric = require_finite(value_mm, "value_mm")
    parsed_unit = _parse_unit(unit)
    return numeric / _FACTOR_TO_MM[parsed_unit]
