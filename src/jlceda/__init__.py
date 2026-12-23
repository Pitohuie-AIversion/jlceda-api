"""嘉立创EDA (EasyEDA Pro) Core Design Interfaces (`jlceda`)."""

from __future__ import annotations

from jlceda._version import __api_level__, __version__
from jlceda.catalog import (
    INTERFACE_CATALOG,
    CatalogEntry,
    get_interface_catalog,
    verify_manifest,
)
from jlceda.core import (
    BBox,
    BridgeError,
    ConflictError,
    ExportError,
    JlcBaseModel,
    JlcEdaError,
    NotFoundError,
    Point2D,
    RuleCheckError,
    SecurityError,
    StateError,
    Unit,
    ValidationError,
)
from jlceda.eda import EdaAPI, eda
from jlceda.live import LiveEdaClient

__all__ = [
    "BBox",
    "BridgeError",
    "CatalogEntry",
    "ConflictError",
    "EdaAPI",
    "ExportError",
    "INTERFACE_CATALOG",
    "JlcBaseModel",
    "JlcEdaError",
    "LiveEdaClient",
    "NotFoundError",
    "Point2D",
    "RuleCheckError",
    "SecurityError",
    "StateError",
    "Unit",
    "ValidationError",
    "__api_level__",
    "__version__",
    "eda",
    "get_interface_catalog",
    "verify_manifest",
]
