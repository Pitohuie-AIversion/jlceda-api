"""Schematic Electrical Rule Check (ERC) engine implementing ERC001-ERC008."""

from __future__ import annotations

from collections.abc import Sequence
from enum import Enum

import networkx as nx
from pydantic import Field

from jlceda.core.errors import NotFoundError, RuleCheckError
from jlceda.core.geometry import (
    Point2D,
    distance_point_to_point,
    distance_point_to_segment,
)
from jlceda.core.models import JlcBaseModel
from jlceda.lib.models import PinElectricalType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.sch.document import SCH_Document
from jlceda.sch.netlist import (
    CONNECTIVITY_TOL_MM,
    NetlistData,
    SCH_Netlist,
    build_connectivity_graph,
    normalize_documents,
)
from jlceda.sch.primitives import (
    SCH_PrimitiveComponent,
    SCH_PrimitiveJunction,
    SCH_PrimitiveNetFlag,
    SCH_PrimitiveNetPort,
    SCH_PrimitiveWire,
)


class ErcSeverity(str, Enum):
    """Severity levels for schematic ERC violations."""

    ERROR = "ERROR"
    WARNING = "WARNING"
    INFO = "INFO"


class ErcViolation(JlcBaseModel):
    """Individual schematic ERC rule violation."""

    rule_id: str
    severity: ErcSeverity
    message: str
    sheet_name: str = ""
    primitive_uuids: list[str] = Field(default_factory=list)
    designators: list[str] = Field(default_factory=list)
    net_name: str | None = None


class ErcReport(JlcBaseModel):
    """Aggregated schematic ERC check report."""

    passed: bool
    error_count: int
    warning_count: int
    info_count: int = 0
    violations: list[ErcViolation] = Field(default_factory=list)


class SCH_DRC:
    """Schematic Electrical Rule Check (ERC) runner."""

    def check(
        self,
        documents: SCH_Document | Sequence[SCH_Document],
        lib_registry: LIB_LibrariesList | None = None,
        netlist: NetlistData | None = None,
        raise_on_error: bool = False,
    ) -> ErcReport:
        """Execute ERC001-ERC008 across one or more schematic sheets."""
        docs = normalize_documents(documents)
        netlist_data = (
            netlist
            if netlist is not None
            else SCH_Netlist().extract(docs, lib_registry=lib_registry)
        )
        _, full_graph = build_connectivity_graph(docs, tol=CONNECTIVITY_TOL_MM)

        violations: list[ErcViolation] = []

        # Collect all components across sheets for ERC001, ERC002, ERC007
        designator_groups: dict[str, list[tuple[str, SCH_PrimitiveComponent]]] = {}
        for doc in docs:
            for prim in doc.list_primitives("component"):
                assert isinstance(prim, SCH_PrimitiveComponent)
                # ERC002: unannotated '?' designator
                if "?" in prim.designator:
                    violations.append(
                        ErcViolation(
                            rule_id="ERC002",
                            severity=ErcSeverity.ERROR,
                            message=f"Unannotated component designator {prim.designator!r} on sheet {doc.name!r}",
                            sheet_name=doc.name,
                            primitive_uuids=[prim.uuid],
                            designators=[prim.designator],
                        )
                    )
                elif not prim.is_virtual:
                    designator_groups.setdefault(prim.designator, []).append((doc.name, prim))

        # ERC001: duplicate designators across physical components
        for designator, entries in sorted(designator_groups.items()):
            if len(entries) > 1:
                violations.append(
                    ErcViolation(
                        rule_id="ERC001",
                        severity=ErcSeverity.ERROR,
                        message=f"Duplicate component designator {designator!r} ({len(entries)} instances)",
                        sheet_name=entries[0][0],
                        primitive_uuids=[comp.uuid for _, comp in entries],
                        designators=[designator],
                    )
                )

        # ERC003: net name conflicts
        for conflict in netlist_data.conflicts:
            violations.append(
                ErcViolation(
                    rule_id="ERC003",
                    severity=ErcSeverity.ERROR,
                    message=f"Net name conflict on sheet {conflict.sheet_name!r}: {', '.join(conflict.names)}",
                    sheet_name=conflict.sheet_name,
                    primitive_uuids=list(conflict.primitive_uuids),
                    net_name=", ".join(conflict.names),
                )
            )

        # ERC004: electrical pin type conflicts (OUTPUT/POWER_OUT drivers shorted)
        for net in netlist_data.nets:
            drivers = [
                node
                for node in net.nodes
                if node.electrical_type in (PinElectricalType.OUTPUT, PinElectricalType.POWER_OUT)
            ]
            if len(drivers) >= 2:
                driver_desc = ", ".join(
                    f"{d.designator}.{d.pin_number}({d.electrical_type.value})" for d in drivers
                )
                violations.append(
                    ErcViolation(
                        rule_id="ERC004",
                        severity=ErcSeverity.ERROR,
                        message=f"Multiple output drivers on net {net.net_name!r}: {driver_desc}",
                        sheet_name=drivers[0].sheet_name,
                        primitive_uuids=sorted({d.component_uuid for d in drivers}),
                        designators=sorted({d.designator for d in drivers}),
                        net_name=net.net_name,
                    )
                )

        # ERC005: unconnected POWER_IN (ERROR) or INPUT (WARNING)
        erc005_flagged_pins: set[tuple[str, str]] = set()
        for nid, attrs in full_graph.nodes(data=True):
            if attrs.get("kind") != "pin":
                continue
            comp: SCH_PrimitiveComponent = attrs["component"]
            pin = attrs["pin"]
            sheet_name: str = attrs["sheet_name"]
            if comp.is_virtual or pin.electrical_type == PinElectricalType.NC:
                continue
            if pin.electrical_type not in (PinElectricalType.POWER_IN, PinElectricalType.INPUT):
                continue

            comp_nodes = nx.node_connected_component(full_graph, nid)
            has_connection = bool(pin.net_override) or any(
                other != nid and full_graph.nodes[other].get("kind") in ("pin", "flag", "port")
                for other in comp_nodes
            )
            if not has_connection:
                severity = (
                    ErcSeverity.ERROR
                    if pin.electrical_type == PinElectricalType.POWER_IN
                    else ErcSeverity.WARNING
                )
                erc005_flagged_pins.add((comp.uuid, pin.pin_number))
                violations.append(
                    ErcViolation(
                        rule_id="ERC005",
                        severity=severity,
                        message=(
                            f"Unconnected {pin.electrical_type.value} pin "
                            f"{comp.designator}.{pin.pin_number} ({pin.pin_name})"
                        ),
                        sheet_name=sheet_name,
                        primitive_uuids=[comp.uuid],
                        designators=[comp.designator],
                    )
                )

        # ERC006: single-node net (WARNING), excluding NC, virtual power, and power nets
        for net in netlist_data.nets:
            if net.is_power:
                continue
            non_nc_nodes = [
                n for n in net.nodes if n.electrical_type != PinElectricalType.NC
            ]
            if len(non_nc_nodes) == 1:
                only = non_nc_nodes[0]
                if (only.component_uuid, only.pin_number) in erc005_flagged_pins:
                    continue
                violations.append(
                    ErcViolation(
                        rule_id="ERC006",
                        severity=ErcSeverity.WARNING,
                        message=(
                            f"Single-node net {net.net_name!r} connected only to "
                            f"{only.designator}.{only.pin_number}"
                        ),
                        sheet_name=only.sheet_name,
                        primitive_uuids=[only.component_uuid],
                        designators=[only.designator],
                        net_name=net.net_name,
                    )
                )

        # ERC007: missing or invalid footprint / pin mapping (exempting virtual components)
        for doc in docs:
            for prim in doc.list_primitives("component"):
                assert isinstance(prim, SCH_PrimitiveComponent)
                if prim.is_virtual:
                    continue
                if not prim.footprint_uuid:
                    violations.append(
                        ErcViolation(
                            rule_id="ERC007",
                            severity=ErcSeverity.ERROR,
                            message=f"Component {prim.designator!r} is missing footprint_uuid",
                            sheet_name=doc.name,
                            primitive_uuids=[prim.uuid],
                            designators=[prim.designator],
                        )
                    )
                elif lib_registry is not None:
                    fp_issues: list[str] = []
                    try:
                        fp = lib_registry.get_footprint(prim.footprint_uuid)
                    except NotFoundError:
                        fp = None
                        fp_issues.append(
                            f"Footprint {prim.footprint_uuid!r} is not registered in library"
                        )
                    dev = None
                    try:
                        dev = lib_registry.get_device(prim.device_uuid)
                    except NotFoundError:
                        dev = None
                    if dev is not None and prim.footprint_uuid == dev.footprint_uuid:
                        fp_issues.extend(lib_registry.validate_device_mapping(dev.uuid))
                    elif fp is not None:
                        pad_nums = {pad.pad_number for pad in fp.pads}
                        pin_map = dev.pin_map if dev is not None else {}
                        for pin in prim.pins:
                            mapped_pad = pin_map.get(pin.pin_number, pin.pin_number)
                            if mapped_pad not in pad_nums:
                                if mapped_pad != pin.pin_number:
                                    fp_issues.append(
                                        f"Pin {pin.pin_number!r} (mapped to pad {mapped_pad!r}) "
                                        f"has no matching pad in footprint {fp.name!r}"
                                    )
                                else:
                                    fp_issues.append(
                                        f"Pin {pin.pin_number!r} has no matching pad in footprint {fp.name!r}"
                                    )
                    if fp_issues:
                        violations.append(
                            ErcViolation(
                                rule_id="ERC007",
                                severity=ErcSeverity.ERROR,
                                message=(
                                    f"Invalid footprint/pin mapping for {prim.designator!r}: "
                                    f"{'; '.join(fp_issues)}"
                                ),
                                sheet_name=doc.name,
                                primitive_uuids=[prim.uuid],
                                designators=[prim.designator],
                            )
                        )

        # ERC008: dangling wire endpoints (WARNING)
        for doc in docs:
            wires: list[SCH_PrimitiveWire] = [
                p for p in doc.list_primitives("wire") if isinstance(p, SCH_PrimitiveWire)
            ]
            if not wires:
                continue
            anchor_points: list[Point2D] = []
            for prim in doc.list_primitives():
                if isinstance(prim, SCH_PrimitiveComponent):
                    for pin in prim.pins:
                        anchor_points.append(prim.world_pin_position(pin.pin_number))
                elif isinstance(prim, (SCH_PrimitiveNetFlag, SCH_PrimitiveNetPort, SCH_PrimitiveJunction)):
                    anchor_points.append(Point2D(x=prim.x, y=prim.y))

            for wire in wires:
                dangling_ends: list[Point2D] = []
                for end_pt in (wire.points[0], wire.points[-1]):
                    connected = any(
                        distance_point_to_point(end_pt, anchor) <= CONNECTIVITY_TOL_MM
                        for anchor in anchor_points
                    )
                    if not connected:
                        for other_wire in wires:
                            if other_wire.uuid == wire.uuid:
                                continue
                            for idx in range(len(other_wire.points) - 1):
                                if (
                                    distance_point_to_segment(
                                        end_pt,
                                        other_wire.points[idx],
                                        other_wire.points[idx + 1],
                                    )
                                    <= CONNECTIVITY_TOL_MM
                                ):
                                    connected = True
                                    break
                            if connected:
                                break
                    if not connected:
                        dangling_ends.append(end_pt)
                if dangling_ends:
                    pts_desc = ", ".join(f"({p.x:.3f}, {p.y:.3f})" for p in dangling_ends)
                    violations.append(
                        ErcViolation(
                            rule_id="ERC008",
                            severity=ErcSeverity.WARNING,
                            message=f"Dangling wire endpoint(s) at {pts_desc} on sheet {doc.name!r}",
                            sheet_name=doc.name,
                            primitive_uuids=[wire.uuid],
                        )
                    )

        error_count = sum(1 for v in violations if v.severity == ErcSeverity.ERROR)
        warning_count = sum(1 for v in violations if v.severity == ErcSeverity.WARNING)
        info_count = sum(1 for v in violations if v.severity == ErcSeverity.INFO)
        report = ErcReport(
            passed=(error_count == 0),
            error_count=error_count,
            warning_count=warning_count,
            info_count=info_count,
            violations=violations,
        )
        if raise_on_error and error_count > 0:
            raise RuleCheckError(
                f"Schematic ERC failed with {error_count} error(s)",
                details={"report": report.model_dump(mode="json")},
            )
        return report
