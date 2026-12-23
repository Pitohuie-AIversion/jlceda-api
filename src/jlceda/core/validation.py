"""Boundary validation and path sandboxing invariants."""

from __future__ import annotations

import math
import re
import uuid
from pathlib import Path

from jlceda.core.errors import SecurityError, ValidationError

_UUID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}")


def require_finite(value: float, name: str = "value") -> float:
    """Validate that value is a finite real number (rejecting bool, NaN, Inf)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(
            f"{name} must be a finite numeric value, got {type(value).__name__}",
            details={"field": name, "value": repr(value)},
        )
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValidationError(
            f"{name} must be finite, got {value!r}",
            details={"field": name, "value": repr(value)},
        )
    return numeric


def require_positive(value: float, name: str = "value") -> float:
    """Validate that value is a finite number strictly greater than 0.0."""
    numeric = require_finite(value, name)
    if numeric <= 0.0:
        raise ValidationError(
            f"{name} must be > 0, got {numeric}",
            details={"field": name, "value": numeric},
        )
    return numeric


def require_non_negative(value: float, name: str = "value") -> float:
    """Validate that value is a finite number >= 0.0."""
    numeric = require_finite(value, name)
    if numeric < 0.0:
        raise ValidationError(
            f"{name} must be >= 0, got {numeric}",
            details={"field": name, "value": numeric},
        )
    return numeric


def require_non_empty_str(value: str, name: str = "value") -> str:
    """Validate that value is a string containing non-whitespace characters."""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(
            f"{name} must be a non-empty string",
            details={"field": name},
        )
    return value


def require_uuid(value: str | None = None) -> str:
    """Generate a new hex UUID if None, or validate an identifier string."""
    if value is None:
        return uuid.uuid4().hex
    if not isinstance(value, str) or not _UUID_PATTERN.fullmatch(value):
        raise ValidationError(
            "Identifier must be 1..128 ASCII alphanumeric, '_' or '-' characters without whitespace",
            details={"value": repr(value)},
        )
    return value


def resolve_safe_path(root: Path, target: str | Path) -> Path:
    """Resolve target inside root and raise SecurityError on escape or null bytes."""
    if not isinstance(target, (str, Path)):
        raise SecurityError(
            f"Target path must be str or Path, got {type(target).__name__}"
        )
    target_str = str(target)
    if "\x00" in target_str:
        raise SecurityError("Null byte is not permitted in path")
    try:
        resolved_root = Path(root).resolve()
        candidate = resolved_root / target
        resolved_target = candidate.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise SecurityError(f"Invalid or unsafe path {target_str!r}: {exc}") from exc

    if not resolved_target.is_relative_to(resolved_root):
        raise SecurityError(
            f"Path {target_str!r} escapes sandbox root {str(resolved_root)!r}",
            details={"target": target_str, "root": str(resolved_root)},
        )
    return resolved_target
