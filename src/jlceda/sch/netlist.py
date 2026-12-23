"""Schematic connectivity graph builder, netlist extraction, and JSON/SPICE export."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

import networkx as nx
from pydantic import Field

from jlceda.core.errors import NotFoundError, ValidationError
from jlceda.core.geometry import (
    Point2D,
    distance_point_to_point,
    distance_point_to_segment,
)
from jlceda.core.models import JlcBaseModel
from jlceda.lib.models import PinElectricalType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.sch.document import SCH_Document
from jlceda.sch.primitives import (
    SCH_PrimitiveBus,
    SCH_PrimitiveComponent,
    SCH_PrimitiveJunction,
    SCH_PrimitiveNetFlag,
    SCH_PrimitiveNetPort,
    SCH_PrimitivePin,
    SCH_PrimitiveWire,
)

CONNECTIVITY_TOL_MM = 1e-3

_POWER_RAIL_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?V\d*$")


def _is_power_net_name(name: str) -> bool:
    """Return True if a net name matches standard power/ground rail conventions."""
    upper = name.strip().upper()
    if not upper:
        return False
    if "GND" in upper or upper == "0":
        return True
    if upper.startswith(("VCC", "VDD", "VSS", "VBUS", "VBAT")):
        return True
    return bool(_POWER_RAIL_RE.match(upper))


class NetNode(JlcBaseModel):
    """Single component pin endpoint belonging to an electrical net."""

    designator: str
    pin_number: str
    pin_name: str
    pad_number: str
    electrical_type: PinElectricalType
    component_uuid: str
    sheet_name: str


class NetEntry(JlcBaseModel):
    """Resolved electrical net containing connected pin nodes."""

    net_name: str
    nodes: list[NetNode] = Field(default_factory=list)
    is_power: bool = False


class NetlistConflict(JlcBaseModel):
    """Conflicting net names merged onto the same electrical net."""

    names: list[str]
    sheet_name: str
    primitive_uuids: list[str]


class NetlistData(JlcBaseModel):
    """Complete extracted schematic netlist."""

    schematic_name: str
    nets: list[NetEntry] = Field(default_factory=list)
    components: list[dict[str, Any]] = Field(default_factory=list)
    conflicts: list[NetlistConflict] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def normalize_documents(documents: SCH_Document | Sequence[SCH_Document]) -> list[SCH_Document]:
    """Normalize a single SCH_Document or sequence of SCH_Documents into a list."""
    if isinstance(documents, SCH_Document):
        return [documents]
    if isinstance(documents, Sequence) and not isinstance(documents, (str, bytes)):
        docs = list(documents)
        for doc in docs:
            if not isinstance(doc, SCH_Document):
                raise ValidationError(
                    f"Expected SCH_Document instances, got {type(doc).__name__}"
                )
        return docs
    raise ValidationError(
        f"Expected SCH_Document or sequence of SCH_Document, got {type(documents).__name__}"
    )


def build_connectivity_graph(
    docs: Sequence[SCH_Document],
    tol: float = CONNECTIVITY_TOL_MM,
) -> tuple[nx.Graph, nx.Graph]:
    """Build geometric-only and full (label/port-merged) connectivity graphs across sheets.

    Returns:
        (geometric_graph, full_graph)
    """
    geom = nx.Graph()

    for sheet_idx, doc in enumerate(docs):
        point_nodes: list[tuple[Any, Point2D, str | None]] = []
        segments: list[tuple[Any, Point2D, Point2D, str]] = []
        buses: list[SCH_PrimitiveBus] = []

        for prim in doc.list_primitives():
            if isinstance(prim, SCH_PrimitiveBus):
                buses.append(prim)
            elif isinstance(prim, SCH_PrimitiveComponent):
                for pin in prim.pins:
                    pos = prim.world_pin_position(pin.pin_number)
                    nid = ("pin", sheet_idx, prim.uuid, pin.uuid)
                    geom.add_node(
                        nid,
                        kind="pin",
                        sheet_idx=sheet_idx,
                        sheet_name=doc.name,
                        pos=pos,
                        component=prim,
                        pin=pin,
                    )
                    point_nodes.append((nid, pos, None))
            elif isinstance(prim, SCH_PrimitiveWire):
                for pt_idx, pt in enumerate(prim.points):
                    nid = ("wire_pt", sheet_idx, prim.uuid, pt_idx)
                    geom.add_node(
                        nid,
                        kind="wire_pt",
                        sheet_idx=sheet_idx,
                        sheet_name=doc.name,
                        pos=pt,
                        wire=prim,
                        pt_idx=pt_idx,
                    )
                    point_nodes.append((nid, pt, prim.uuid))
                    if pt_idx > 0:
                        prev_nid = ("wire_pt", sheet_idx, prim.uuid, pt_idx - 1)
                        geom.add_edge(prev_nid, nid)
                        segments.append((prev_nid, prim.points[pt_idx - 1], pt, prim.uuid))
            elif isinstance(prim, SCH_PrimitiveNetFlag):
                pos = Point2D(x=prim.x, y=prim.y)
                nid = ("flag", sheet_idx, prim.uuid)
                geom.add_node(
                    nid,
                    kind="flag",
                    sheet_idx=sheet_idx,
                    sheet_name=doc.name,
                    pos=pos,
                    flag=prim,
                )
                point_nodes.append((nid, pos, None))
            elif isinstance(prim, SCH_PrimitiveNetPort):
                pos = Point2D(x=prim.x, y=prim.y)
                nid = ("port", sheet_idx, prim.uuid)
                geom.add_node(
                    nid,
                    kind="port",
                    sheet_idx=sheet_idx,
                    sheet_name=doc.name,
                    pos=pos,
                    port=prim,
                )
                point_nodes.append((nid, pos, None))
            elif isinstance(prim, SCH_PrimitiveJunction):
                pos = Point2D(x=prim.x, y=prim.y)
                nid = ("junction", sheet_idx, prim.uuid)
                geom.add_node(
                    nid,
                    kind="junction",
                    sheet_idx=sheet_idx,
                    sheet_name=doc.name,
                    pos=pos,
                    junction=prim,
                )
                point_nodes.append((nid, pos, None))

        # Point-to-point coincidence on the same sheet
        count = len(point_nodes)
        for i in range(count):
            u, pos_u, wire_u = point_nodes[i]
            for j in range(i + 1, count):
                v, pos_v, wire_v = point_nodes[j]
                if wire_u is not None and wire_u == wire_v:
                    continue
                if distance_point_to_point(pos_u, pos_v) <= tol:
                    geom.add_edge(u, v)

        # T-junctions: point/vertex touching a wire segment (crossing interior segments never connect)
        for u, pos_u, wire_u in point_nodes:
            for seg_node, seg_a, seg_b, seg_wire_uuid in segments:
                if wire_u is not None and wire_u == seg_wire_uuid:
                    continue
                if distance_point_to_segment(pos_u, seg_a, seg_b) <= tol:
                    geom.add_edge(u, seg_node)

        # Store bus taps on sheet for member-scoped bus connectivity (never shorts distinct members)
        for bus in buses:
            allowed_members = set(bus.members) if bus.members else None
            bus_segs = [
                (bus.points[i - 1], bus.points[i]) for i in range(1, len(bus.points))
            ]
            for u, pos_u, _ in point_nodes:
                touches_bus = any(
                    distance_point_to_segment(pos_u, ba, bb) <= tol for ba, bb in bus_segs
                )
                if not touches_bus:
                    continue
                attrs = geom.nodes[u]
                tap_name: str | None = None
                if attrs["kind"] == "flag":
                    tap_name = attrs["flag"].net_name
                elif attrs["kind"] == "wire_pt" and attrs["wire"].net_name:
                    tap_name = attrs["wire"].net_name
                if tap_name is not None and (
                    allowed_members is None or tap_name in allowed_members
                ):
                    bnode = ("bus_member", sheet_idx, bus.bus_name, tap_name)
                    geom.add_node(
                        bnode,
                        kind="virtual_net",
                        sheet_idx=sheet_idx,
                        net_name=tap_name,
                        is_power=False,
                    )
                    geom.add_edge(u, bnode)

    full = geom.copy()
    global_names_on_sheet: dict[int, set[str]] = {}
    local_labels_on_sheet: dict[int, set[str]] = {}

    for nid, attrs in list(geom.nodes(data=True)):
        kind = attrs["kind"]
        sheet_idx = attrs["sheet_idx"]
        if kind == "flag":
            flag: SCH_PrimitiveNetFlag = attrs["flag"]
            if flag.flag_type in ("POWER", "GND"):
                gnode = ("global_net", flag.net_name)
                full.add_node(gnode, kind="virtual_net", net_name=flag.net_name, is_power=True)
                full.add_edge(nid, gnode)
                global_names_on_sheet.setdefault(sheet_idx, set()).add(flag.net_name)
            else:
                lnode = ("local_label", sheet_idx, flag.net_name)
                full.add_node(lnode, kind="virtual_net", net_name=flag.net_name, is_power=False)
                full.add_edge(nid, lnode)
                local_labels_on_sheet.setdefault(sheet_idx, set()).add(flag.net_name)
        elif kind == "port":
            port: SCH_PrimitiveNetPort = attrs["port"]
            gnode = ("global_net", port.net_name)
            full.add_node(gnode, kind="virtual_net", net_name=port.net_name, is_power=False)
            full.add_edge(nid, gnode)
            global_names_on_sheet.setdefault(sheet_idx, set()).add(port.net_name)
        elif kind == "wire_pt" and attrs["pt_idx"] == 0:
            wire: SCH_PrimitiveWire = attrs["wire"]
            if wire.net_name:
                lnode = ("local_label", sheet_idx, wire.net_name)
                full.add_node(lnode, kind="virtual_net", net_name=wire.net_name, is_power=False)
                full.add_edge(nid, lnode)
                local_labels_on_sheet.setdefault(sheet_idx, set()).add(wire.net_name)
        elif kind == "pin":
            pin: SCH_PrimitivePin = attrs["pin"]
            comp: SCH_PrimitiveComponent = attrs["component"]
            if pin.net_override:
                gnode = ("global_net", pin.net_override)
                full.add_node(
                    gnode,
                    kind="virtual_net",
                    net_name=pin.net_override,
                    is_power=comp.is_virtual,
                )
                full.add_edge(nid, gnode)
                global_names_on_sheet.setdefault(sheet_idx, set()).add(pin.net_override)

    # Connect same-sheet local labels to global nets of the identical name on the same sheet
    for sheet_idx, local_names in local_labels_on_sheet.items():
        global_names = global_names_on_sheet.get(sheet_idx, set())
        for name in local_names & global_names:
            full.add_edge(("local_label", sheet_idx, name), ("global_net", name))

    return geom, full


class SCH_Netlist:
    """Schematic netlist extractor and JSON/SPICE formatter."""

    def extract(
        self,
        documents: SCH_Document | Sequence[SCH_Document],
        lib_registry: LIB_LibrariesList | None = None,
        schematic_name: str = "Schematic",
    ) -> NetlistData:
        """Extract electrical nets, components, and naming conflicts across schematic sheets."""
        docs = normalize_documents(documents)
        _, full_graph = build_connectivity_graph(docs, tol=CONNECTIVITY_TOL_MM)

        components_out: list[dict[str, Any]] = []
        for doc in docs:
            for prim in doc.list_primitives("component"):
                assert isinstance(prim, SCH_PrimitiveComponent)
                lcsc_part = prim.attributes.get("lcsc_part")
                if not lcsc_part and lib_registry is not None:
                    try:
                        dev = lib_registry.get_device(prim.device_uuid)
                        lcsc_part = dev.lcsc_part
                    except NotFoundError:
                        lcsc_part = None
                components_out.append(
                    {
                        "uuid": prim.uuid,
                        "designator": prim.designator,
                        "name": prim.name,
                        "value": prim.value,
                        "device_uuid": prim.device_uuid,
                        "symbol_uuid": prim.symbol_uuid,
                        "footprint_uuid": prim.footprint_uuid,
                        "is_virtual": prim.is_virtual,
                        "lcsc_part": lcsc_part,
                        "sheet_name": doc.name,
                        "attributes": dict(prim.attributes),
                        "bom_exclude": prim.bom_exclude,
                        "pins": [p.pin_number for p in prim.pins],
                    }
                )

        nets: list[NetEntry] = []
        conflicts: list[NetlistConflict] = []
        warnings: list[str] = []

        for component_nodes in nx.connected_components(full_graph):
            explicit_names: set[str] = set()
            name_sources: list[str] = []
            sheet_names: set[str] = set()
            is_power = False
            physical_nodes: list[NetNode] = []

            for nid in component_nodes:
                attrs = full_graph.nodes[nid]
                kind = attrs.get("kind")
                if "sheet_name" in attrs:
                    sheet_names.add(attrs["sheet_name"])

                if kind == "flag":
                    flag: SCH_PrimitiveNetFlag = attrs["flag"]
                    explicit_names.add(flag.net_name)
                    name_sources.append(flag.uuid)
                    if flag.flag_type in ("POWER", "GND"):
                        is_power = True
                elif kind == "port":
                    port: SCH_PrimitiveNetPort = attrs["port"]
                    explicit_names.add(port.net_name)
                    name_sources.append(port.uuid)
                elif kind == "wire_pt":
                    wire: SCH_PrimitiveWire = attrs["wire"]
                    if wire.net_name:
                        explicit_names.add(wire.net_name)
                        if wire.uuid not in name_sources:
                            name_sources.append(wire.uuid)
                elif kind == "pin":
                    comp: SCH_PrimitiveComponent = attrs["component"]
                    pin: SCH_PrimitivePin = attrs["pin"]
                    sheet_name: str = attrs["sheet_name"]
                    if pin.net_override:
                        explicit_names.add(pin.net_override)
                        name_sources.append(pin.uuid)
                        if comp.is_virtual:
                            is_power = True
                    if comp.is_virtual:
                        is_power = True
                        continue

                    pad_number = pin.pin_number
                    if lib_registry is not None:
                        try:
                            dev = lib_registry.get_device(comp.device_uuid)
                            pad_number = dev.pin_map.get(pin.pin_number, pin.pin_number)
                        except NotFoundError:
                            pad_number = pin.pin_number

                    physical_nodes.append(
                        NetNode(
                            designator=comp.designator,
                            pin_number=pin.pin_number,
                            pin_name=pin.pin_name,
                            pad_number=pad_number,
                            electrical_type=pin.electrical_type,
                            component_uuid=comp.uuid,
                            sheet_name=sheet_name,
                        )
                    )

            sorted_names = sorted(explicit_names)
            sorted_nodes = sorted(
                physical_nodes,
                key=lambda n: (n.sheet_name, n.designator, n.pin_number),
            )

            if len(sorted_names) > 1:
                conflicts.append(
                    NetlistConflict(
                        names=sorted_names,
                        sheet_name=sorted(sheet_names)[0] if sheet_names else "",
                        primitive_uuids=sorted(set(name_sources)),
                    )
                )

            if not sorted_nodes:
                continue

            if sorted_names:
                resolved_name = sorted_names[0]
            else:
                first = sorted_nodes[0]
                resolved_name = f"NET_{first.designator}_{first.pin_number}"

            if _is_power_net_name(resolved_name):
                is_power = True

            nets.append(
                NetEntry(
                    net_name=resolved_name,
                    nodes=sorted_nodes,
                    is_power=is_power,
                )
            )

        nets.sort(key=lambda entry: entry.net_name)
        return NetlistData(
            schematic_name=schematic_name,
            nets=nets,
            components=components_out,
            conflicts=conflicts,
            warnings=warnings,
        )

    def to_json(self, netlist: NetlistData) -> str:
        """Serialize NetlistData to formatted UTF-8 JSON text."""
        if not isinstance(netlist, NetlistData):
            raise ValidationError("netlist must be a NetlistData instance")
        return json.dumps(
            netlist.model_dump(mode="json"),
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )

    def to_spice(
        self,
        netlist: NetlistData,
        lib_registry: LIB_LibrariesList | None = None,
    ) -> str:
        """Format NetlistData as a SPICE netlist string mapping GND/0 to reference node 0."""
        if not isinstance(netlist, NetlistData):
            raise ValidationError("netlist must be a NetlistData instance")

        def _spice_node(name: str) -> str:
            cleaned = name.strip()
            if cleaned.upper() in {"GND", "0"}:
                return "0"
            return cleaned.replace(" ", "_")

        pin_net_map: dict[tuple[str, str], str] = {}
        for net in netlist.nets:
            s_node = _spice_node(net.net_name)
            for node in net.nodes:
                pin_net_map[(node.component_uuid, node.pin_number)] = s_node

        lines: list[str] = [f"* {netlist.schematic_name}"]
        emitted_models: set[str] = set()
        card_lines: list[str] = []

        for comp in netlist.components:
            if comp.get("is_virtual", False):
                continue

            designator = str(comp["designator"])
            comp_uuid = str(comp["uuid"])
            pin_numbers = [str(p) for p in comp.get("pins", [])]
            sim_model = None

            if lib_registry is not None:
                try:
                    dev = lib_registry.get_device(str(comp["device_uuid"]))
                    if dev.simulation_model_uuid:
                        sim_model = lib_registry.get_simulation_model(dev.simulation_model_uuid)
                        if sim_model.uuid not in emitted_models:
                            emitted_models.add(sim_model.uuid)
                            if sim_model.model_type == "IBIS":
                                lines.append(f"* IBIS model omitted: {sim_model.name}")
                            else:
                                lines.append(sim_model.spice_text.strip())
                except NotFoundError:
                    sim_model = None

            ordered_pins = (
                list(sim_model.pin_order)
                if sim_model is not None and sim_model.pin_order
                else pin_numbers
            )
            node_tokens = [
                pin_net_map.get((comp_uuid, pnum), f"NC_{designator}_{pnum}")
                for pnum in ordered_pins
            ]
            value_or_name = str(comp.get("value") or comp.get("name") or "VAL").replace(" ", "_")

            if sim_model is not None and sim_model.model_type == "SPICE_SUBCKT":
                ref = designator if designator.upper().startswith("X") else f"X_{designator}"
                card_lines.append(f"{ref} {' '.join(node_tokens)} {sim_model.name}")
            elif sim_model is not None and sim_model.model_type == "SPICE_MODEL":
                card_lines.append(f"{designator} {' '.join(node_tokens)} {sim_model.name}")
            elif designator.upper().startswith(("R", "C", "L", "D")):
                card_lines.append(f"{designator} {' '.join(node_tokens)} {value_or_name}")
            else:
                ref = designator if designator.upper().startswith("X") else f"X_{designator}"
                card_lines.append(f"{ref} {' '.join(node_tokens)} {value_or_name}")

        lines.extend(card_lines)
        lines.append(".END")
        return "\n".join(lines) + "\n"
