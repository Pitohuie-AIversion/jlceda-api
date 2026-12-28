"""Schematic domain exports for jlceda."""

from jlceda.sch.controls import SCH_SelectControl
from jlceda.sch.document import SCH_Document
from jlceda.sch.erc import ErcReport, ErcSeverity, ErcViolation, SCH_DRC
from jlceda.sch.manufacture import SCH_ManufactureData
from jlceda.sch.netlist import (
    NetEntry,
    NetlistConflict,
    NetlistData,
    NetNode,
    SCH_Netlist,
)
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
from jlceda.sch.spice import (
    GroundTieMode,
    SpiceExportOptions,
    SpiceValidationIssue,
    SpiceValidationReport,
    export_spice_netlist,
    normalize_spice_value,
    validate_spice_netlist,
)
from jlceda.sch.viewer import (
    SchematicViewerOptions,
    SchematicViewerPageSummary,
    SchematicViewerSummary,
    build_schematic_viewer_data,
    export_schematic_viewer,
)

__all__ = [
    "ErcReport",
    "ErcSeverity",
    "ErcViolation",
    "GroundTieMode",
    "NetEntry",
    "NetNode",
    "NetlistConflict",
    "NetlistData",
    "SCH_DRC",
    "SCH_Document",
    "SCH_ManufactureData",
    "SCH_Netlist",
    "SCH_PrimitiveArc",
    "SCH_PrimitiveBus",
    "SCH_PrimitiveCircle",
    "SCH_PrimitiveComponent",
    "SCH_PrimitiveJunction",
    "SCH_PrimitiveLine",
    "SCH_PrimitiveNetFlag",
    "SCH_PrimitiveNetPort",
    "SCH_PrimitivePin",
    "SCH_PrimitivePolygon",
    "SCH_PrimitiveRectangle",
    "SCH_PrimitiveText",
    "SCH_PrimitiveWire",
    "SCH_SelectControl",
    "SchematicViewerOptions",
    "SchematicViewerPageSummary",
    "SchematicViewerSummary",
    "SpiceExportOptions",
    "SpiceValidationIssue",
    "SpiceValidationReport",
    "build_schematic_viewer_data",
    "export_schematic_viewer",
    "export_spice_netlist",
    "normalize_spice_value",
    "validate_spice_netlist",
]
