"""PCB layer stackup enumerations, definitions, and stackup manager."""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum
from typing import Any

from pydantic import ValidationInfo, field_validator

from jlceda.core.errors import NotFoundError, ValidationError
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import require_non_empty_str, require_non_negative, require_positive

_SUPPORTED_COPPER_COUNTS = frozenset({2, 4, 6})


class PCB_LayerId(int, Enum):
    """Canonical EasyEDA Pro / jlceda PCB layer identifiers."""

    TOP_LAYER = 1
    BOTTOM_LAYER = 2
    TOP_SILK = 3
    BOTTOM_SILK = 4
    TOP_SOLDER_MASK = 5
    BOTTOM_SOLDER_MASK = 6
    TOP_PASTE = 7
    BOTTOM_PASTE = 8
    TOP_ASSEMBLY = 9
    BOTTOM_ASSEMBLY = 10
    BOARD_OUTLINE = 11
    MULTI_LAYER = 12
    DOCUMENT = 13
    INNER_1 = 15
    INNER_2 = 16
    INNER_3 = 17
    INNER_4 = 18
    KEEPOUT = 47


_INNER_LAYER_IDS = (
    PCB_LayerId.INNER_1,
    PCB_LayerId.INNER_2,
    PCB_LayerId.INNER_3,
    PCB_LayerId.INNER_4,
)

_COPPER_LAYER_IDS = frozenset(
    {
        int(PCB_LayerId.TOP_LAYER),
        int(PCB_LayerId.BOTTOM_LAYER),
        int(PCB_LayerId.INNER_1),
        int(PCB_LayerId.INNER_2),
        int(PCB_LayerId.INNER_3),
        int(PCB_LayerId.INNER_4),
    }
)


class PCB_LayerDef(JlcBaseModel):
    """Metadata and physical stackup parameters for a single PCB layer."""

    layer_id: int
    name: str
    layer_type: str
    copper_oz: float = 1.0
    thickness_mm: float = 0.035
    enabled: bool = True

    @field_validator("layer_id", mode="before")
    @classmethod
    def _validate_layer_id(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError(
                f"layer_id must be an integer, got {type(value).__name__}",
                details={"field": "layer_id"},
            )
        return int(value)

    @field_validator("name", "layer_type")
    @classmethod
    def _validate_non_empty(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value")

    @field_validator("copper_oz", mode="before")
    @classmethod
    def _validate_copper_oz(cls, value: Any) -> float:
        return require_non_negative(value, "copper_oz")

    @field_validator("thickness_mm", mode="before")
    @classmethod
    def _validate_thickness(cls, value: Any) -> float:
        return require_non_negative(value, "thickness_mm")


def _coerce_layer_id(layer_id: int | PCB_LayerId) -> int:
    if isinstance(layer_id, PCB_LayerId):
        return int(layer_id)
    if isinstance(layer_id, bool) or not isinstance(layer_id, int):
        raise ValidationError(
            f"layer_id must be an integer or PCB_LayerId, got {type(layer_id).__name__}",
            details={"layer_id": repr(layer_id)},
        )
    return int(layer_id)


def _validate_copper_count(count: int) -> int:
    if isinstance(count, bool) or not isinstance(count, int) or count not in _SUPPORTED_COPPER_COUNTS:
        raise ValidationError(
            f"Unsupported copper layer count {count!r}; expected one of {sorted(_SUPPORTED_COPPER_COUNTS)}",
            details={"copper_layers": count},
        )
    return count


class PCB_Layer:
    """Manages PCB layer definitions and active 2/4/6-layer copper stackup."""

    def __init__(self, copper_layers: int = 2) -> None:
        self._copper_layers: int = _validate_copper_count(copper_layers)
        self._layers: dict[int, PCB_LayerDef] = {}
        self._on_before_set_copper_layers: Callable[[int], None] | None = None
        self._rebuild_layers()

    @property
    def copper_layers(self) -> int:
        """Number of active copper layers (2, 4, or 6)."""
        return self._copper_layers

    def _rebuild_layers(self) -> None:
        inner_enabled_count = max(0, self._copper_layers - 2)
        defs = [
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.TOP_LAYER),
                name="TopLayer",
                layer_type="SIGNAL",
                copper_oz=1.0,
                thickness_mm=0.035,
                enabled=True,
            ),
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.BOTTOM_LAYER),
                name="BottomLayer",
                layer_type="SIGNAL",
                copper_oz=1.0,
                thickness_mm=0.035,
                enabled=True,
            ),
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.TOP_SILK),
                name="TopSilkscreenLayer",
                layer_type="SILK",
                copper_oz=0.0,
                thickness_mm=0.01,
                enabled=True,
            ),
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.BOTTOM_SILK),
                name="BottomSilkscreenLayer",
                layer_type="SILK",
                copper_oz=0.0,
                thickness_mm=0.01,
                enabled=True,
            ),
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.TOP_SOLDER_MASK),
                name="TopSolderMaskLayer",
                layer_type="SOLDER_MASK",
                copper_oz=0.0,
                thickness_mm=0.02,
                enabled=True,
            ),
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.BOTTOM_SOLDER_MASK),
                name="BottomSolderMaskLayer",
                layer_type="SOLDER_MASK",
                copper_oz=0.0,
                thickness_mm=0.02,
                enabled=True,
            ),
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.TOP_PASTE),
                name="TopPasteMaskLayer",
                layer_type="PASTE",
                copper_oz=0.0,
                thickness_mm=0.0,
                enabled=True,
            ),
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.BOTTOM_PASTE),
                name="BottomPasteMaskLayer",
                layer_type="PASTE",
                copper_oz=0.0,
                thickness_mm=0.0,
                enabled=True,
            ),
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.TOP_ASSEMBLY),
                name="TopAssemblyLayer",
                layer_type="ASSEMBLY",
                copper_oz=0.0,
                thickness_mm=0.0,
                enabled=True,
            ),
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.BOTTOM_ASSEMBLY),
                name="BottomAssemblyLayer",
                layer_type="ASSEMBLY",
                copper_oz=0.0,
                thickness_mm=0.0,
                enabled=True,
            ),
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.BOARD_OUTLINE),
                name="BoardOutlineLayer",
                layer_type="OUTLINE",
                copper_oz=0.0,
                thickness_mm=0.0,
                enabled=True,
            ),
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.MULTI_LAYER),
                name="MultiLayer",
                layer_type="MULTI",
                copper_oz=1.0,
                thickness_mm=1.6,
                enabled=True,
            ),
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.DOCUMENT),
                name="DocumentLayer",
                layer_type="DOCUMENT",
                copper_oz=0.0,
                thickness_mm=0.0,
                enabled=True,
            ),
        ]
        for idx, inner_enum in enumerate(_INNER_LAYER_IDS):
            defs.append(
                PCB_LayerDef(
                    layer_id=int(inner_enum),
                    name=f"Inner{idx + 1}",
                    layer_type="INNER",
                    copper_oz=0.5,
                    thickness_mm=0.0175,
                    enabled=(idx < inner_enabled_count),
                )
            )
        defs.append(
            PCB_LayerDef(
                layer_id=int(PCB_LayerId.KEEPOUT),
                name="KeepoutLayer",
                layer_type="KEEPOUT",
                copper_oz=0.0,
                thickness_mm=0.0,
                enabled=True,
            )
        )
        self._layers = {layer_def.layer_id: layer_def for layer_def in defs}

    def set_copper_layers(self, count: int) -> None:
        """Update active copper layer count (2, 4, or 6)."""
        new_count = _validate_copper_count(count)
        if self._on_before_set_copper_layers is not None:
            self._on_before_set_copper_layers(new_count)
        self._copper_layers = new_count
        self._rebuild_layers()

    def get_layer(self, layer_id: int | PCB_LayerId) -> PCB_LayerDef:
        """Return enabled PCB_LayerDef matching layer_id or raise NotFoundError."""
        lid = _coerce_layer_id(layer_id)
        layer_def = self._layers.get(lid)
        if layer_def is None or not layer_def.enabled:
            raise NotFoundError(
                f"PCB layer {lid} is not active or does not exist in {self._copper_layers}-layer stackup",
                details={"layer_id": lid, "copper_layers": self._copper_layers},
            )
        return layer_def

    def list_layers(self, copper_only: bool = False) -> list[PCB_LayerDef]:
        """List active layers (optionally filtered to copper signal/inner layers)."""
        result: list[PCB_LayerDef] = []
        for layer_def in self._layers.values():
            if not layer_def.enabled:
                continue
            if copper_only and layer_def.layer_id not in _COPPER_LAYER_IDS:
                continue
            result.append(layer_def)
        return result

    def is_copper_layer(self, layer_id: int) -> bool:
        """Return True if layer_id is an active copper layer (Top, Bottom, or active Inner)."""
        lid = _coerce_layer_id(layer_id)
        layer_def = self._layers.get(lid)
        return (
            layer_def is not None
            and layer_def.enabled
            and lid in _COPPER_LAYER_IDS
        )

    def is_valid_layer(self, layer_id: int) -> bool:
        """Return True if layer_id is defined and enabled in the current stackup."""
        lid = _coerce_layer_id(layer_id)
        layer_def = self._layers.get(lid)
        return layer_def is not None and layer_def.enabled

    def active_copper_layer_ids(self) -> list[int]:
        """Return ordered active copper layer IDs from Top to Bottom."""
        ids = [int(PCB_LayerId.TOP_LAYER)]
        for idx, inner_enum in enumerate(_INNER_LAYER_IDS):
            if idx < max(0, self._copper_layers - 2):
                ids.append(int(inner_enum))
        ids.append(int(PCB_LayerId.BOTTOM_LAYER))
        return ids

    def copper_layers_between(self, start_layer: int, end_layer: int) -> set[int]:
        """Return active copper layer IDs spanned inclusively between start_layer and end_layer."""
        order = self.active_copper_layer_ids()
        if start_layer not in order or end_layer not in order:
            raise ValidationError(
                f"Via/layer span ({start_layer}, {end_layer}) must reference active copper layers {order}",
                details={"start_layer": start_layer, "end_layer": end_layer},
            )
        i1 = order.index(start_layer)
        i2 = order.index(end_layer)
        lo, hi = (i1, i2) if i1 <= i2 else (i2, i1)
        return set(order[lo : hi + 1])


def require_copper_layer_count(count: int) -> int:
    """Validate and return supported copper layer count (2, 4, or 6)."""
    return _validate_copper_count(count)


def validate_positive_thickness(thickness_mm: float) -> float:
    """Validate positive stackup thickness."""
    return require_positive(thickness_mm, "thickness_mm")
