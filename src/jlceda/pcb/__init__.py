"""PCB domain: stackup layers, primitives, board document, ECO sync, DRC, and manufacturing."""

from jlceda.pcb.controls import PCB_SelectControl
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.drc import DrcReport, DrcRules, DrcSeverity, DrcViolation, PCB_DRC
from jlceda.pcb.layers import PCB_Layer, PCB_LayerDef, PCB_LayerId
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.pcb.net import PCB_Net
from jlceda.pcb.primitives import (
    PCB_PrimitiveArc,
    PCB_PrimitiveComponent,
    PCB_PrimitiveHole,
    PCB_PrimitiveLine,
    PCB_PrimitivePad,
    PCB_PrimitivePour,
    PCB_PrimitiveRegion,
    PCB_PrimitiveText,
    PCB_PrimitiveVia,
)

__all__ = [
    "DrcReport",
    "DrcRules",
    "DrcSeverity",
    "DrcViolation",
    "PCB_DRC",
    "PCB_Document",
    "PCB_Layer",
    "PCB_LayerDef",
    "PCB_LayerId",
    "PCB_ManufactureData",
    "PCB_Net",
    "PCB_PrimitiveArc",
    "PCB_PrimitiveComponent",
    "PCB_PrimitiveHole",
    "PCB_PrimitiveLine",
    "PCB_PrimitivePad",
    "PCB_PrimitivePour",
    "PCB_PrimitiveRegion",
    "PCB_PrimitiveText",
    "PCB_PrimitiveVia",
    "PCB_SelectControl",
]
