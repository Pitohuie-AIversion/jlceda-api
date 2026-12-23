"""Live schematic proxy client over the EasyEDA Pro reverse-canvas bridge."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from jlceda.core.errors import (
    BridgeError,
    ExportError,
    NotFoundError,
    RuleCheckError,
    ValidationError,
)
from jlceda.core.geometry import Point2D
from jlceda.core.validation import (
    require_finite,
    require_non_empty_str,
    require_non_negative,
    require_positive,
)
from jlceda.live.models import (
    LiveDrcReport,
    LiveDrcViolation,
    LiveExportFile,
    LiveSchComponent,
    LiveSchShape,
    LiveSchText,
    LiveSchWire,
    LiveSelectedPrimitive,
    mm_to_sch_coord,
    sch_coord_to_mm,
)
from jlceda.live.transport import LiveTransport

_VALID_COORD_UNITS = frozenset({"mm", "native"})
_VALID_NET_FLAGS = frozenset({"Power", "Ground", "AnalogGround", "ProtectGround"})
_VALID_NET_PORTS = frozenset({"IN", "OUT", "BI"})
_ALL_COMPONENT_TYPES = (
    "part",
    "sheet",
    "netflag",
    "netport",
    "nonElectrical_symbol",
    "short_symbol",
    "offPageConnector",
    "diffPairsFlag",
    "block_symbol",
)
_VALID_COMPONENT_TYPES = frozenset(_ALL_COMPONENT_TYPES)
_SHAPE_API_MAP: dict[str, str] = {
    "rectangle": "sch_PrimitiveRectangle",
    "circle": "sch_PrimitiveCircle",
    "arc": "sch_PrimitiveArc",
    "polygon": "sch_PrimitivePolygon",
    "bus": "sch_PrimitiveBus",
}
_PRIMITIVE_TYPE_TO_API: dict[str, tuple[str, str]] = {
    "component": ("component", "sch_PrimitiveComponent"),
    "wire": ("wire", "sch_PrimitiveWire"),
    "text": ("text", "sch_PrimitiveText"),
    "rectangle": ("rectangle", "sch_PrimitiveRectangle"),
    "circle": ("circle", "sch_PrimitiveCircle"),
    "arc": ("arc", "sch_PrimitiveArc"),
    "polygon": ("polygon", "sch_PrimitivePolygon"),
    "bus": ("bus", "sch_PrimitiveBus"),
}
_ORTHO_TOL = 1e-6


def _validate_coord_unit(coord_unit: str) -> Literal["mm", "native"]:
    if coord_unit not in _VALID_COORD_UNITS:
        raise ValidationError(
            f"Unsupported coord_unit {coord_unit!r}; expected 'mm' or 'native'",
            details={"coord_unit": coord_unit},
        )
    return coord_unit  # type: ignore[return-value]


def _coerce_point(pt: Point2D | tuple[float, float]) -> Point2D:
    if isinstance(pt, Point2D):
        return pt
    if isinstance(pt, (tuple, list)) and len(pt) == 2:
        return Point2D(x=pt[0], y=pt[1])
    raise ValidationError(
        f"Expected Point2D or (x, y) tuple, got {pt!r}",
        details={"point": repr(pt)},
    )


def _orthogonalize_points(points: Sequence[Point2D]) -> list[Point2D]:
    """Convert a polyline into strictly horizontal/vertical Manhattan segments."""
    if len(points) < 2:
        raise ValidationError(
            "Wire/bus path requires at least 2 points",
            details={"count": len(points)},
        )
    deduped: list[Point2D] = [points[0]]
    for pt in points[1:]:
        prev = deduped[-1]
        if abs(pt.x - prev.x) > _ORTHO_TOL or abs(pt.y - prev.y) > _ORTHO_TOL:
            deduped.append(pt)
    if len(deduped) < 2:
        return list(points)

    ortho: list[Point2D] = [deduped[0]]
    for pt in deduped[1:]:
        prev = ortho[-1]
        dx = abs(pt.x - prev.x)
        dy = abs(pt.y - prev.y)
        if dx > _ORTHO_TOL and dy > _ORTHO_TOL:
            ortho.append(Point2D(x=pt.x, y=prev.y))
        ortho.append(pt)
    return ortho


def _normalize_id_list(primitive_ids: str | Sequence[str]) -> list[str]:
    if isinstance(primitive_ids, str):
        return [require_non_empty_str(primitive_ids, "primitive_ids")]
    if isinstance(primitive_ids, Sequence):
        ids = [require_non_empty_str(pid, "primitive_ids") for pid in primitive_ids]
        if not ids:
            raise ValidationError("primitive_ids must not be empty")
        return ids
    raise ValidationError(
        f"primitive_ids must be a str or sequence of str, got {type(primitive_ids).__name__}",
        details={"type": type(primitive_ids).__name__},
    )


def _trim_trailing_none(args: list[Any]) -> list[Any]:
    end = len(args)
    while end > 0 and args[end - 1] is None:
        end -= 1
    return args[:end]


def _validate_sch_line_width(line_width: int | float | None) -> int | float | None:
    if line_width is None:
        return None
    val = require_positive(line_width, "line_width")
    if val < 1 or val > 10:
        raise ValidationError(
            f"Schematic line_width must be in 1..10 (dimensionless stroke index), got {val}",
            details={"line_width": val},
        )
    return int(val) if isinstance(line_width, int) else val


def _shift_flat_or_nested_line(raw_line: Any, cdx: float, cdy: float) -> Any:
    if not isinstance(raw_line, list) or not raw_line:
        raise BridgeError(
            "Cannot move wire/polygon with empty or malformed line coordinates",
            details={"line": raw_line},
        )
    if isinstance(raw_line[0], list):
        shifted_segments: list[list[float]] = []
        for seg in raw_line:
            if not isinstance(seg, list) or len(seg) % 2 != 0:
                raise BridgeError(
                    "Malformed nested line segment coordinates",
                    details={"segment": seg},
                )
            shifted_seg: list[float] = []
            for idx in range(0, len(seg), 2):
                shifted_seg.append(float(seg[idx]) + cdx)
                shifted_seg.append(float(seg[idx + 1]) + cdy)
            shifted_segments.append(shifted_seg)
        return shifted_segments
    if len(raw_line) % 2 != 0:
        raise BridgeError(
            "Malformed flat line coordinates",
            details={"line": raw_line},
        )
    shifted_flat: list[float] = []
    for idx in range(0, len(raw_line), 2):
        shifted_flat.append(float(raw_line[idx]) + cdx)
        shifted_flat.append(float(raw_line[idx + 1]) + cdy)
    return shifted_flat


def _decode_export_file(
    raw: Any,
    output_path: Path | str | None,
    *,
    default_name: str,
    default_mime: str,
) -> LiveExportFile:
    if not isinstance(raw, dict) or raw.get("__jlceda_file__") is not True:
        raise BridgeError(
            "Bridge export_file action did not return a serialized __jlceda_file__ payload",
            details={"result": raw},
        )
    b64_payload = raw.get("base64")
    if not isinstance(b64_payload, str):
        raise BridgeError(
            "Serialized export payload is missing base64 data",
            details={"payload_keys": sorted(raw.keys())},
        )
    try:
        data = base64.b64decode(b64_payload, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise ExportError(
            f"Failed to decode exported base64 payload: {exc}",
            details={"name": raw.get("name")},
        ) from exc

    name = str(raw.get("name") or default_name)
    mime_type = str(raw.get("mimeType") or default_mime)
    saved_path: str | None = None
    if output_path is not None:
        raw_path = str(output_path)
        if "\x00" in raw_path:
            raise ValidationError("output_path must not contain null bytes")
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        saved_path = str(dest)

    return LiveExportFile(
        name=name,
        mime_type=mime_type,
        size=len(data),
        data=data,
        saved_path=saved_path,
    )


class LiveSchClient:
    """Strongly-typed real-time schematic proxy operating over ``LiveTransport``."""

    def __init__(
        self,
        transport: LiveTransport,
        *,
        coord_unit: Literal["mm", "native"] = "mm",
    ) -> None:
        if not hasattr(transport, "execute"):
            raise ValidationError(
                f"transport must be a LiveTransport instance, got {type(transport).__name__}",
                details={"field": "transport"},
            )
        self._transport = transport
        self._coord_unit: Literal["mm", "native"] = _validate_coord_unit(coord_unit)

    @property
    def transport(self) -> LiveTransport:
        """Underlying live bridge transport."""
        return self._transport

    @property
    def coord_unit(self) -> Literal["mm", "native"]:
        """Coordinate unit exposed by this proxy ('mm' or 'native' 0.01 inch)."""
        return self._coord_unit

    def _invoke(self, api_path: str, *args: Any, timeout: float | None = None) -> Any:
        return self._transport.execute(
            "invoke_api",
            {"api_path": api_path, "args": list(args)},
            timeout=timeout,
        )

    def _export(
        self,
        api_path: str,
        args: list[Any],
        output_path: Path | str | None,
        *,
        default_name: str,
        default_mime: str,
        timeout: float | None = None,
    ) -> LiveExportFile:
        raw = self._transport.execute(
            "export_file",
            {"api_path": api_path, "args": args},
            timeout=timeout,
        )
        return _decode_export_file(
            raw,
            output_path,
            default_name=default_name,
            default_mime=default_mime,
        )

    def _to_canvas(self, value: float, name: str = "value") -> float:
        numeric = require_finite(value, name)
        if self._coord_unit == "mm":
            return mm_to_sch_coord(numeric)
        return numeric

    def _from_canvas(self, value: Any, default: float = 0.0) -> float:
        if value is None:
            numeric = default
        else:
            numeric = require_finite(value, "value")
        if self._coord_unit == "mm":
            return sch_coord_to_mm(numeric)
        return numeric

    def _points_to_canvas_flat(self, points: Sequence[Point2D]) -> list[float]:
        coords: list[float] = []
        for pt in points:
            coords.append(self._to_canvas(pt.x, "x"))
            coords.append(self._to_canvas(pt.y, "y"))
        return coords

    def _parse_sch_line(self, raw_line: Any) -> tuple[list[Point2D], list[list[float]]]:
        if not isinstance(raw_line, list) or not raw_line:
            return ([], [])
        if isinstance(raw_line[0], list):
            segments: list[list[float]] = []
            points: list[Point2D] = []
            for seg in raw_line:
                if not isinstance(seg, list):
                    continue
                converted_seg: list[float] = []
                for idx in range(0, len(seg) - 1, 2):
                    px = self._from_canvas(seg[idx])
                    py = self._from_canvas(seg[idx + 1])
                    converted_seg.extend([px, py])
                    pt = Point2D(x=px, y=py)
                    if not points or (
                        abs(points[-1].x - pt.x) > 1e-9 or abs(points[-1].y - pt.y) > 1e-9
                    ):
                        points.append(pt)
                if converted_seg:
                    segments.append(converted_seg)
            return (points, segments)

        flat_converted: list[float] = []
        points = []
        for idx in range(0, len(raw_line) - 1, 2):
            px = self._from_canvas(raw_line[idx])
            py = self._from_canvas(raw_line[idx + 1])
            flat_converted.extend([px, py])
            points.append(Point2D(x=px, y=py))
        return (points, [flat_converted] if flat_converted else [])

    def _parse_component(self, raw: dict[str, Any]) -> LiveSchComponent:
        other_prop = raw.get("otherProperty")
        other_dict = dict(other_prop) if isinstance(other_prop, dict) else {}
        comp_meta = raw.get("component") if isinstance(raw.get("component"), dict) else {}
        raw_val = raw.get("value")
        if raw_val is None:
            raw_val = other_dict.get("Value", other_dict.get("value", ""))
        add_bom = raw.get("addIntoBom")
        add_pcb = raw.get("addIntoPcb")
        return LiveSchComponent(
            primitive_id=str(raw.get("primitiveId") or ""),
            designator=str(raw.get("designator") or ""),
            name=str(raw.get("name") or comp_meta.get("name") or ""),
            value=str(raw_val or ""),
            component_type=str(raw.get("componentType") or "part"),
            x=self._from_canvas(raw.get("x", 0.0)),
            y=self._from_canvas(raw.get("y", 0.0)),
            rotation=float(raw.get("rotation") or 0.0),
            mirror=bool(raw.get("mirror", False)),
            net=str(raw.get("net") or ""),
            add_into_bom=True if add_bom is None else bool(add_bom),
            add_into_pcb=True if add_pcb is None else bool(add_pcb),
            supplier_id=raw.get("supplierId"),
            other_property=other_dict,
        )

    def _parse_wire(self, raw: dict[str, Any]) -> LiveSchWire:
        points, segments = self._parse_sch_line(raw.get("line"))
        raw_lw = raw.get("lineWidth")
        return LiveSchWire(
            primitive_id=str(raw.get("primitiveId") or ""),
            points=points,
            segments=segments,
            net=str(raw.get("net") or ""),
            color=raw.get("color"),
            line_width=float(raw_lw) if raw_lw is not None else None,
        )

    def _parse_text(self, raw: dict[str, Any]) -> LiveSchText:
        raw_fs = raw.get("fontSize")
        color = raw.get("textColor") if raw.get("textColor") is not None else raw.get("color")
        return LiveSchText(
            primitive_id=str(raw.get("primitiveId") or ""),
            text=str(raw.get("content") if raw.get("content") is not None else raw.get("text", "")),
            x=self._from_canvas(raw.get("x", 0.0)),
            y=self._from_canvas(raw.get("y", 0.0)),
            rotation=float(raw.get("rotation") or 0.0),
            font_size=self._from_canvas(raw_fs) if raw_fs is not None else None,
            color=color,
        )

    def _convert_shape_dict(self, kind: str, raw: dict[str, Any]) -> dict[str, Any]:
        data = dict(raw)
        coord_keys = {
            "topLeftX",
            "topLeftY",
            "width",
            "height",
            "cornerRadius",
            "centerX",
            "centerY",
            "radius",
            "startX",
            "startY",
            "referenceX",
            "referenceY",
            "endX",
            "endY",
            "x",
            "y",
            "fontSize",
        }
        for key in coord_keys:
            if key in data and data[key] is not None:
                data[key] = self._from_canvas(data[key])
        if "line" in data and data["line"] is not None:
            points, segments = self._parse_sch_line(data["line"])
            data["points"] = [pt.model_dump() for pt in points]
            if isinstance(data["line"], list) and data["line"] and isinstance(data["line"][0], list):
                data["line"] = segments
            elif segments:
                data["line"] = segments[0]
            else:
                data["line"] = []
        data.setdefault("kind", kind)
        return data

    def _parse_shape(self, kind: str, raw: dict[str, Any]) -> LiveSchShape:
        return LiveSchShape(
            primitive_id=str(raw.get("primitiveId") or ""),
            kind=kind,
            data=self._convert_shape_dict(kind, raw),
        )

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def get_components(
        self,
        component_type: str | None = None,
        all_pages: bool = False,
    ) -> list[LiveSchComponent]:
        """List schematic components on the active sheet (or all loaded sheets)."""
        mapped_type: str | None = None
        if component_type is not None:
            if component_type.lower() == "component":
                mapped_type = "part"
            elif component_type in _VALID_COMPONENT_TYPES:
                mapped_type = component_type
            else:
                raise ValidationError(
                    f"Unsupported schematic component_type {component_type!r}",
                    details={
                        "component_type": component_type,
                        "supported": sorted(_VALID_COMPONENT_TYPES),
                    },
                )

        if mapped_type is None and not all_pages:
            raw_list = self._invoke("sch_PrimitiveComponent.getAll")
        elif mapped_type is not None and not all_pages:
            raw_list = self._invoke("sch_PrimitiveComponent.getAll", mapped_type)
        elif mapped_type is not None:
            raw_list = self._invoke("sch_PrimitiveComponent.getAll", mapped_type, True)
        else:
            seen_ids: set[str] = set()
            merged: list[LiveSchComponent] = []
            for ctype in _ALL_COMPONENT_TYPES:
                chunk = self._invoke("sch_PrimitiveComponent.getAll", ctype, True)
                if not isinstance(chunk, list):
                    continue
                for item in chunk:
                    if not isinstance(item, dict):
                        continue
                    comp = self._parse_component(item)
                    if comp.primitive_id:
                        if comp.primitive_id in seen_ids:
                            continue
                        seen_ids.add(comp.primitive_id)
                    merged.append(comp)
            return merged

        if not isinstance(raw_list, list):
            return []
        return [self._parse_component(item) for item in raw_list if isinstance(item, dict)]

    def get_wires(self, net: str | None = None) -> list[LiveSchWire]:
        """List schematic wires on the active sheet, optionally filtered by net."""
        if net is None:
            raw_list = self._invoke("sch_PrimitiveWire.getAll")
        else:
            raw_list = self._invoke("sch_PrimitiveWire.getAll", net)
        if not isinstance(raw_list, list):
            return []
        return [self._parse_wire(item) for item in raw_list if isinstance(item, dict)]

    def get_texts(self) -> list[LiveSchText]:
        """List standalone schematic text primitives on the active sheet."""
        raw_list = self._invoke("sch_PrimitiveText.getAll")
        if not isinstance(raw_list, list):
            return []
        return [self._parse_text(item) for item in raw_list if isinstance(item, dict)]

    def get_shapes(self, kind: str | None = None) -> list[LiveSchShape]:
        """List schematic graphic shapes (rectangle, circle, arc, polygon, bus)."""
        if kind is not None:
            clean_kind = kind.lower()
            if clean_kind not in _SHAPE_API_MAP:
                raise ValidationError(
                    f"Unsupported schematic shape kind {kind!r}",
                    details={"kind": kind, "supported": sorted(_SHAPE_API_MAP)},
                )
            targets = [clean_kind]
        else:
            targets = list(_SHAPE_API_MAP.keys())

        shapes: list[LiveSchShape] = []
        for target_kind in targets:
            api_cls = _SHAPE_API_MAP[target_kind]
            raw_list = self._invoke(f"{api_cls}.getAll")
            if isinstance(raw_list, list):
                for item in raw_list:
                    if isinstance(item, dict):
                        shapes.append(self._parse_shape(target_kind, item))
        return shapes

    def get_primitives(self, kind: str | None = None) -> dict[str, list[Any]]:
        """Read schematic primitives grouped by category (optionally filtered by kind)."""
        if kind is None:
            return {
                "components": self.get_components(),
                "wires": self.get_wires(),
                "texts": self.get_texts(),
                "shapes": self.get_shapes(),
            }
        clean = kind.lower()
        if clean == "component":
            return {"components": self.get_components()}
        if clean == "wire":
            return {"wires": self.get_wires()}
        if clean == "text":
            return {"texts": self.get_texts()}
        if clean == "shape":
            return {"shapes": self.get_shapes()}
        if clean in _SHAPE_API_MAP:
            return {clean: self.get_shapes(clean)}
        raise ValidationError(
            f"Unsupported schematic primitive kind {kind!r}",
            details={"kind": kind},
        )

    def get_netlist(self, netlist_type: str = "JLCEDA") -> str:
        """Retrieve the live schematic netlist text in the requested format."""
        clean_type = require_non_empty_str(netlist_type, "netlist_type")
        result = self._invoke("sch_Netlist.getNetlist", clean_type)
        if result is None:
            return ""
        return str(result)

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------

    def place_component(
        self,
        component: dict[str, Any],
        x: float,
        y: float,
        *,
        designator: str | None = None,
        value: str | None = None,
        sub_part_name: str | None = None,
        rotation: float = 0.0,
        mirror: bool = False,
        add_into_bom: bool = True,
        add_into_pcb: bool = True,
    ) -> LiveSchComponent:
        """Place a schematic component from a device/symbol reference dict."""
        if not isinstance(component, dict) or not component.get("uuid"):
            raise ValidationError(
                "component must be a dict containing a non-empty 'uuid'",
                details={"component": component},
            )
        comp_ref = dict(component)
        if not comp_ref.get("libraryUuid"):
            sys_lib_uuid = self._invoke("lib_LibrariesList.getSystemLibraryUuid")
            if not isinstance(sys_lib_uuid, str) or not sys_lib_uuid.strip():
                raise BridgeError(
                    "Unable to resolve system libraryUuid via lib_LibrariesList.getSystemLibraryUuid()",
                    details={"libraryUuid": sys_lib_uuid},
                )
            comp_ref["libraryUuid"] = sys_lib_uuid

        cx = self._to_canvas(x, "x")
        cy = self._to_canvas(y, "y")
        rot = require_finite(rotation, "rotation")

        created = self._invoke(
            "sch_PrimitiveComponent.create",
            comp_ref,
            cx,
            cy,
            sub_part_name,
            rot,
            bool(mirror),
            bool(add_into_bom),
            bool(add_into_pcb),
        )
        if not isinstance(created, dict) or not created.get("primitiveId"):
            raise BridgeError(
                "sch_PrimitiveComponent.create returned empty or invalid component",
                details={"result": created},
            )

        prim_id = str(created["primitiveId"])
        if designator is not None or value is not None:
            modify_props: dict[str, Any] = {}
            if designator is not None:
                modify_props["designator"] = designator
            if value is not None:
                modify_props["otherProperty"] = {"Value": value}
            self._invoke("sch_PrimitiveComponent.modify", prim_id, modify_props)
            refreshed = self._invoke("sch_PrimitiveComponent.get", prim_id)
            if isinstance(refreshed, dict):
                created = refreshed

        return self._parse_component(created)

    def create_net_flag(
        self,
        identification: Literal["Power", "Ground", "AnalogGround", "ProtectGround"],
        net: str,
        x: float,
        y: float,
        *,
        rotation: float = 0.0,
        mirror: bool = False,
    ) -> LiveSchComponent:
        """Place a schematic power/ground net flag."""
        if identification not in _VALID_NET_FLAGS:
            raise ValidationError(
                f"Unsupported net flag identification {identification!r}",
                details={"identification": identification, "supported": sorted(_VALID_NET_FLAGS)},
            )
        clean_net = require_non_empty_str(net, "net")
        cx = self._to_canvas(x, "x")
        cy = self._to_canvas(y, "y")
        rot = require_finite(rotation, "rotation")
        created = self._invoke(
            "sch_PrimitiveComponent.createNetFlag",
            identification,
            clean_net,
            cx,
            cy,
            rot,
            bool(mirror),
        )
        if not isinstance(created, dict):
            raise BridgeError(
                "sch_PrimitiveComponent.createNetFlag returned empty result",
                details={"identification": identification, "net": clean_net},
            )
        return self._parse_component(created)

    def create_net_label(self, net: str, x: float, y: float) -> dict[str, Any]:
        """Create an electrical net label at (x, y) via ``sch_PrimitiveAttribute.createNetLabel``."""
        clean_net = require_non_empty_str(net, "net")
        cx = self._to_canvas(x, "x")
        cy = self._to_canvas(y, "y")
        created = self._invoke("sch_PrimitiveAttribute.createNetLabel", cx, cy, clean_net)
        if not isinstance(created, dict):
            raise BridgeError(
                "sch_PrimitiveAttribute.createNetLabel returned empty result",
                details={"net": clean_net},
            )
        return self._convert_shape_dict("netlabel", created)

    def create_net_port(
        self,
        direction: Literal["IN", "OUT", "BI"],
        net: str,
        x: float,
        y: float,
        *,
        rotation: float = 0.0,
        mirror: bool = False,
    ) -> LiveSchComponent:
        """Place a schematic net port ('IN', 'OUT', or 'BI')."""
        if direction not in _VALID_NET_PORTS:
            raise ValidationError(
                f"Unsupported net port direction {direction!r}",
                details={"direction": direction, "supported": sorted(_VALID_NET_PORTS)},
            )
        clean_net = require_non_empty_str(net, "net")
        cx = self._to_canvas(x, "x")
        cy = self._to_canvas(y, "y")
        rot = require_finite(rotation, "rotation")
        created = self._invoke(
            "sch_PrimitiveComponent.createNetPort",
            direction,
            clean_net,
            cx,
            cy,
            rot,
            bool(mirror),
        )
        if not isinstance(created, dict):
            raise BridgeError(
                "sch_PrimitiveComponent.createNetPort returned empty result",
                details={"direction": direction, "net": clean_net},
            )
        return self._parse_component(created)

    def create_wire(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        *,
        net: str | None = None,
        color: str | None = None,
        line_width: int | None = None,
        line_type: int | None = None,
        orthogonalize: bool = True,
    ) -> LiveSchWire:
        """Create a schematic wire, auto-routing diagonal segments into Manhattan L-bends."""
        coerced = [_coerce_point(pt) for pt in points]
        if len(coerced) < 2:
            raise ValidationError("create_wire requires at least 2 points")
        routed = _orthogonalize_points(coerced) if orthogonalize else coerced
        validated_lw = _validate_sch_line_width(line_width)
        flat_line = self._points_to_canvas_flat(routed)
        args = _trim_trailing_none([flat_line, net, color, validated_lw, line_type])
        created = self._invoke("sch_PrimitiveWire.create", *args)
        if not isinstance(created, dict):
            raise BridgeError(
                "sch_PrimitiveWire.create returned empty result",
                details={"points": len(routed), "net": net},
            )
        return self._parse_wire(created)

    def create_bus(
        self,
        bus_name: str,
        points: Sequence[Point2D | tuple[float, float]],
        *,
        color: str | None = None,
        line_width: int | None = None,
    ) -> LiveSchShape:
        """Create a schematic bus along orthogonalized points."""
        clean_name = require_non_empty_str(bus_name, "bus_name")
        coerced = [_coerce_point(pt) for pt in points]
        routed = _orthogonalize_points(coerced)
        validated_lw = _validate_sch_line_width(line_width)
        flat_line = self._points_to_canvas_flat(routed)
        args = _trim_trailing_none([clean_name, flat_line, color, validated_lw])
        created = self._invoke("sch_PrimitiveBus.create", *args)
        if not isinstance(created, dict):
            raise BridgeError(
                "sch_PrimitiveBus.create returned empty result",
                details={"bus_name": clean_name},
            )
        return self._parse_shape("bus", created)

    def create_text(
        self,
        text: str,
        x: float,
        y: float,
        *,
        rotation: float = 0.0,
        color: str | None = None,
        font_name: str | None = None,
        font_size: float | None = None,
        bold: bool = False,
    ) -> LiveSchText:
        """Create a schematic graphic text primitive."""
        if not isinstance(text, str):
            raise ValidationError(
                f"text must be a str, got {type(text).__name__}",
                details={"field": "text"},
            )
        cx = self._to_canvas(x, "x")
        cy = self._to_canvas(y, "y")
        rot = require_finite(rotation, "rotation")
        fs = (
            self._to_canvas(require_positive(font_size, "font_size"), "font_size")
            if font_size is not None
            else None
        )
        args = _trim_trailing_none(
            [cx, cy, text, rot, color, font_name, fs, True if bold else None]
        )
        created = self._invoke("sch_PrimitiveText.create", *args)
        if not isinstance(created, dict):
            raise BridgeError("sch_PrimitiveText.create returned empty result")
        return self._parse_text(created)

    def create_rectangle(
        self,
        x: float,
        y: float,
        width: float,
        height: float,
        *,
        corner_radius: float = 0.0,
        color: str | None = None,
        fill_color: str | None = None,
        line_width: float | None = None,
    ) -> LiveSchShape:
        """Create a schematic graphic rectangle."""
        w = require_positive(width, "width")
        h = require_positive(height, "height")
        cr = require_non_negative(corner_radius, "corner_radius")
        validated_lw = _validate_sch_line_width(line_width)
        cx = self._to_canvas(x, "x")
        cy = self._to_canvas(y, "y")
        cw = self._to_canvas(w, "width")
        ch = self._to_canvas(h, "height")
        ccr = self._to_canvas(cr, "corner_radius")
        args = _trim_trailing_none([cx, cy, cw, ch, ccr, 0, color, fill_color, validated_lw])
        created = self._invoke("sch_PrimitiveRectangle.create", *args)
        if not isinstance(created, dict):
            raise BridgeError("sch_PrimitiveRectangle.create returned empty result")
        return self._parse_shape("rectangle", created)

    def create_circle(
        self,
        cx: float,
        cy: float,
        radius: float,
        *,
        color: str | None = None,
        fill_color: str | None = None,
        line_width: float | None = None,
    ) -> LiveSchShape:
        """Create a schematic graphic circle."""
        r = require_positive(radius, "radius")
        validated_lw = _validate_sch_line_width(line_width)
        ccx = self._to_canvas(cx, "cx")
        ccy = self._to_canvas(cy, "cy")
        cr = self._to_canvas(r, "radius")
        args = _trim_trailing_none([ccx, ccy, cr, color, fill_color, validated_lw])
        created = self._invoke("sch_PrimitiveCircle.create", *args)
        if not isinstance(created, dict):
            raise BridgeError("sch_PrimitiveCircle.create returned empty result")
        return self._parse_shape("circle", created)

    def create_arc(
        self,
        start: Point2D | tuple[float, float],
        reference: Point2D | tuple[float, float],
        end: Point2D | tuple[float, float],
        *,
        color: str | None = None,
        line_width: float | None = None,
    ) -> LiveSchShape:
        """Create a 3-point schematic arc (start, reference, end)."""
        p_start = _coerce_point(start)
        p_ref = _coerce_point(reference)
        p_end = _coerce_point(end)
        validated_lw = _validate_sch_line_width(line_width)
        args = _trim_trailing_none(
            [
                self._to_canvas(p_start.x, "start.x"),
                self._to_canvas(p_start.y, "start.y"),
                self._to_canvas(p_ref.x, "reference.x"),
                self._to_canvas(p_ref.y, "reference.y"),
                self._to_canvas(p_end.x, "end.x"),
                self._to_canvas(p_end.y, "end.y"),
                color,
                None if validated_lw is None else None,
                validated_lw,
            ]
        )
        created = self._invoke("sch_PrimitiveArc.create", *args)
        if not isinstance(created, dict):
            raise BridgeError("sch_PrimitiveArc.create returned empty result")
        return self._parse_shape("arc", created)

    def create_polygon(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        *,
        color: str | None = None,
        fill_color: str | None = None,
        line_width: float | None = None,
    ) -> LiveSchShape:
        """Create a schematic graphic polygon/polyline."""
        coerced = [_coerce_point(pt) for pt in points]
        if len(coerced) < 3:
            raise ValidationError(
                "create_polygon requires at least 3 points",
                details={"count": len(coerced)},
            )
        validated_lw = _validate_sch_line_width(line_width)
        flat_line = self._points_to_canvas_flat(coerced)
        args = _trim_trailing_none([flat_line, color, fill_color, validated_lw])
        created = self._invoke("sch_PrimitivePolygon.create", *args)
        if not isinstance(created, dict):
            raise BridgeError("sch_PrimitivePolygon.create returned empty result")
        return self._parse_shape("polygon", created)

    # ------------------------------------------------------------------
    # Move & Delete
    # ------------------------------------------------------------------

    def _resolve_primitive_api(self, primitive_id: str, primitive_type: str | None) -> tuple[str, str]:
        raw_type = primitive_type
        if raw_type is None:
            raw_type = self._invoke("sch_Primitive.getPrimitiveTypeByPrimitiveId", primitive_id)
            if not isinstance(raw_type, str) or not raw_type.strip():
                raise NotFoundError(
                    f"Schematic primitive {primitive_id!r} not found",
                    details={"primitive_id": primitive_id},
                )
        key = raw_type.strip().lower()
        if key not in _PRIMITIVE_TYPE_TO_API:
            raise ValidationError(
                f"Unsupported schematic primitive_type {raw_type!r}",
                details={"primitive_type": raw_type},
            )
        return _PRIMITIVE_TYPE_TO_API[key]

    def _move_raw(
        self,
        primitive_id: str,
        *,
        x: float | None = None,
        y: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
        rotation: float | None = None,
        primitive_type: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        clean_id = require_non_empty_str(primitive_id, "primitive_id")
        if x is None and y is None and dx is None and dy is None and rotation is None:
            raise ValidationError("At least one of x, y, dx, dy, rotation must be provided")

        kind, api_cls = self._resolve_primitive_api(clean_id, primitive_type)
        current = self._invoke(f"{api_cls}.get", clean_id)
        if not isinstance(current, dict):
            raise NotFoundError(
                f"Schematic {kind} primitive {clean_id!r} not found",
                details={"primitive_id": clean_id, "primitive_type": kind},
            )

        cdx = self._to_canvas(dx, "dx") if dx is not None else 0.0
        cdy = self._to_canvas(dy, "dy") if dy is not None else 0.0
        patch: dict[str, Any] = {}

        if kind in ("component", "text"):
            if x is not None:
                patch["x"] = self._to_canvas(x, "x")
            elif dx is not None:
                patch["x"] = float(current.get("x", 0.0)) + cdx
            if y is not None:
                patch["y"] = self._to_canvas(y, "y")
            elif dy is not None:
                patch["y"] = float(current.get("y", 0.0)) + cdy
            if rotation is not None:
                patch["rotation"] = require_finite(rotation, "rotation")
        elif kind == "rectangle":
            if x is not None:
                patch["topLeftX"] = self._to_canvas(x, "x")
            elif dx is not None:
                patch["topLeftX"] = float(current.get("topLeftX", 0.0)) + cdx
            if y is not None:
                patch["topLeftY"] = self._to_canvas(y, "y")
            elif dy is not None:
                patch["topLeftY"] = float(current.get("topLeftY", 0.0)) + cdy
            if rotation is not None:
                patch["rotation"] = require_finite(rotation, "rotation")
        elif kind == "circle":
            if x is not None:
                patch["centerX"] = self._to_canvas(x, "x")
            elif dx is not None:
                patch["centerX"] = float(current.get("centerX", 0.0)) + cdx
            if y is not None:
                patch["centerY"] = self._to_canvas(y, "y")
            elif dy is not None:
                patch["centerY"] = float(current.get("centerY", 0.0)) + cdy
        elif kind == "arc":
            if dx is not None or dy is not None:
                patch["startX"] = float(current.get("startX", 0.0)) + cdx
                patch["startY"] = float(current.get("startY", 0.0)) + cdy
                patch["referenceX"] = float(current.get("referenceX", 0.0)) + cdx
                patch["referenceY"] = float(current.get("referenceY", 0.0)) + cdy
                patch["endX"] = float(current.get("endX", 0.0)) + cdx
                patch["endY"] = float(current.get("endY", 0.0)) + cdy
        elif kind in ("wire", "bus", "polygon"):
            if dx is not None or dy is not None:
                patch["line"] = _shift_flat_or_nested_line(current.get("line"), cdx, cdy)
            elif x is not None or y is not None:
                raw_line = current.get("line")
                first_pt = (
                    raw_line[0][:2]
                    if isinstance(raw_line, list) and raw_line and isinstance(raw_line[0], list)
                    else raw_line[:2]
                    if isinstance(raw_line, list)
                    else [0.0, 0.0]
                )
                shift_x = (
                    self._to_canvas(x, "x") - float(first_pt[0]) if x is not None else 0.0
                )
                shift_y = (
                    self._to_canvas(y, "y") - float(first_pt[1]) if y is not None else 0.0
                )
                patch["line"] = _shift_flat_or_nested_line(raw_line, shift_x, shift_y)

        if not patch:
            raise ValidationError(
                f"No applicable move fields for schematic primitive type {kind!r}",
                details={"primitive_id": clean_id, "primitive_type": kind},
            )

        self._invoke(f"{api_cls}.modify", clean_id, patch)
        refreshed = self._invoke(f"{api_cls}.get", clean_id)
        if not isinstance(refreshed, dict):
            raise BridgeError(
                f"Failed to re-read schematic primitive {clean_id!r} after modify",
                details={"primitive_id": clean_id, "primitive_type": kind},
            )
        return (kind, refreshed)

    def move_primitive(
        self,
        primitive_id: str,
        *,
        x: float | None = None,
        y: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
        rotation: float | None = None,
        primitive_type: str | None = None,
    ) -> dict[str, Any]:
        """Move or rotate a schematic primitive and re-read its refreshed state."""
        kind, refreshed = self._move_raw(
            primitive_id,
            x=x,
            y=y,
            dx=dx,
            dy=dy,
            rotation=rotation,
            primitive_type=primitive_type,
        )
        return self._convert_shape_dict(kind, refreshed)

    def move_component(
        self,
        primitive_id: str,
        *,
        x: float | None = None,
        y: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
        rotation: float | None = None,
    ) -> LiveSchComponent:
        """Move or rotate a schematic component and return its refreshed DTO."""
        _, refreshed = self._move_raw(
            primitive_id,
            x=x,
            y=y,
            dx=dx,
            dy=dy,
            rotation=rotation,
            primitive_type="component",
        )
        return self._parse_component(refreshed)

    def move_text(
        self,
        primitive_id: str,
        *,
        x: float | None = None,
        y: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
        rotation: float | None = None,
    ) -> LiveSchText:
        """Move or rotate a schematic text primitive and return its refreshed DTO."""
        _, refreshed = self._move_raw(
            primitive_id,
            x=x,
            y=y,
            dx=dx,
            dy=dy,
            rotation=rotation,
            primitive_type="text",
        )
        return self._parse_text(refreshed)

    def move_wire(
        self,
        primitive_id: str,
        *,
        dx: float = 0.0,
        dy: float = 0.0,
    ) -> LiveSchWire:
        """Translate a schematic wire by (dx, dy) and return its refreshed DTO."""
        _, refreshed = self._move_raw(
            primitive_id,
            dx=require_finite(dx, "dx"),
            dy=require_finite(dy, "dy"),
            primitive_type="wire",
        )
        return self._parse_wire(refreshed)

    def delete_primitives(
        self,
        primitive_ids: str | Sequence[str],
        *,
        primitive_type: str,
    ) -> bool:
        """Delete one or more schematic primitives of a given primitive_type."""
        ids = _normalize_id_list(primitive_ids)
        key = require_non_empty_str(primitive_type, "primitive_type").strip().lower()
        if key not in _PRIMITIVE_TYPE_TO_API:
            raise ValidationError(
                f"Unsupported schematic primitive_type {primitive_type!r}",
                details={"primitive_type": primitive_type},
            )
        _, api_cls = _PRIMITIVE_TYPE_TO_API[key]
        return bool(self._invoke(f"{api_cls}.delete", ids))

    # ------------------------------------------------------------------
    # Selection & Highlight
    # ------------------------------------------------------------------

    def get_selected(self) -> list[LiveSelectedPrimitive]:
        """Return currently selected schematic primitives."""
        raw_list = self._invoke("sch_SelectControl.getAllSelectedPrimitives")
        if not isinstance(raw_list, list):
            return []
        selected: list[LiveSelectedPrimitive] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            selected.append(
                LiveSelectedPrimitive(
                    primitive_id=str(item.get("primitiveId") or ""),
                    primitive_type=str(item.get("primitiveType") or "Unknown"),
                    layer=None,
                    raw=item,
                )
            )
        return selected

    def get_selected_ids(self) -> list[str]:
        """Return primitive IDs of currently selected schematic primitives."""
        raw_list = self._invoke("sch_SelectControl.getAllSelectedPrimitives_PrimitiveId")
        if not isinstance(raw_list, list):
            return []
        return [str(item) for item in raw_list]

    def select(self, primitive_ids: str | Sequence[str]) -> bool:
        """Select one or more schematic primitives by ID."""
        ids = _normalize_id_list(primitive_ids)
        return bool(self._invoke("sch_SelectControl.doSelectPrimitives", ids))

    def clear_selection(self) -> bool:
        """Clear the current schematic selection."""
        return bool(self._invoke("sch_SelectControl.clearSelected"))

    def cross_probe(
        self,
        components: Sequence[str] | None = None,
        pins: Sequence[str] | None = None,
        nets: Sequence[str] | None = None,
        *,
        highlight: bool = True,
        select: bool = True,
    ) -> bool:
        """Cross-probe components, pins ('U1_1'), and/or nets on the schematic canvas."""
        return bool(
            self._invoke(
                "sch_SelectControl.doCrossProbeSelect",
                list(components) if components is not None else None,
                list(pins) if pins is not None else None,
                list(nets) if nets is not None else None,
                bool(highlight),
                bool(select),
            )
        )

    # ------------------------------------------------------------------
    # DRC & Export & Save/Viewport
    # ------------------------------------------------------------------

    def check_drc(
        self,
        *,
        strict: bool = True,
        show_ui: bool = False,
        raise_on_error: bool = False,
    ) -> LiveDrcReport:
        """Run schematic ERC/DRC in verbose mode and normalize errors vs warnings."""
        raw_entries = self._invoke("sch_Drc.check", True, bool(show_ui), True)
        entries = raw_entries if isinstance(raw_entries, list) else []
        violations: list[LiveDrcViolation] = []
        error_count = 0
        warning_count = 0

        for entry in entries:
            if isinstance(entry, str):
                error_count += 1
                violations.append(LiveDrcViolation(severity="ERROR", rule="ERC", message=entry))
                continue
            if not isinstance(entry, dict):
                continue
            raw_type = str(entry.get("type") or entry.get("severity") or "error").lower()
            if raw_type in ("warn", "warning"):
                severity = "WARNING"
                warning_count += 1
            elif raw_type == "info":
                severity = "INFO"
            else:
                severity = "ERROR"
                error_count += 1
            raw_prims = entry.get("primitives")
            prims = (
                [p for p in raw_prims if isinstance(p, dict)]
                if isinstance(raw_prims, list)
                else []
            )
            rule = str(entry.get("rule") or "ERC")
            net_val = entry.get("net")
            msg = str(entry.get("message") or f"{rule} violation")
            violations.append(
                LiveDrcViolation(
                    severity=severity,
                    rule=rule,
                    message=msg,
                    net=str(net_val) if net_val is not None else None,
                    primitives=prims,
                )
            )

        passed = error_count == 0 if not strict else (error_count == 0)
        strict_passed = error_count == 0 and warning_count == 0
        report = LiveDrcReport(
            domain="sch",
            passed=passed,
            strict_passed=strict_passed,
            error_count=error_count,
            warning_count=warning_count,
            violations=violations,
            raw_groups=list(entries),
        )
        if raise_on_error and error_count > 0:
            raise RuleCheckError(
                f"Schematic DRC failed with {error_count} error(s) and {warning_count} warning(s)",
                details={
                    "domain": "sch",
                    "error_count": error_count,
                    "warning_count": warning_count,
                },
            )
        return report

    def export_bom(
        self,
        output_path: Path | str | None = None,
        *,
        file_name: str = "SCH_BOM",
        file_type: Literal["xlsx", "csv"] = "xlsx",
    ) -> LiveExportFile:
        """Export schematic BOM via ``sch_ManufactureData.getBomFile``."""
        if file_type not in ("xlsx", "csv"):
            raise ValidationError(
                f"Unsupported BOM file_type {file_type!r}; expected 'xlsx' or 'csv'",
                details={"file_type": file_type},
            )
        clean_name = require_non_empty_str(file_name, "file_name")
        default_mime = (
            "text/csv"
            if file_type == "csv"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        return self._export(
            "sch_ManufactureData.getBomFile",
            [clean_name, file_type],
            output_path,
            default_name=f"{clean_name}.{file_type}",
            default_mime=default_mime,
        )

    def export_netlist(
        self,
        output_path: Path | str | None = None,
        *,
        file_name: str = "Netlist",
        netlist_type: str = "JLCEDA",
    ) -> LiveExportFile:
        """Export schematic netlist file via ``sch_ManufactureData.getNetlistFile``."""
        clean_name = require_non_empty_str(file_name, "file_name")
        clean_type = require_non_empty_str(netlist_type, "netlist_type")
        return self._export(
            "sch_ManufactureData.getNetlistFile",
            [clean_name, clean_type],
            output_path,
            default_name=f"{clean_name}.net",
            default_mime="text/plain",
        )

    def export_png(
        self,
        output_path: Path | str | None = None,
        *,
        file_name: str = "Schematic",
        width: int | None = None,
        height: int | None = None,
    ) -> LiveExportFile:
        """Export schematic PNG (or multi-page ZIP) via ``sch_ManufactureData.getPngFile``."""
        clean_name = require_non_empty_str(file_name, "file_name")
        args: list[Any] = [clean_name]
        if width is not None or height is not None:
            res: dict[str, int] = {}
            if width is not None:
                res["width"] = int(require_positive(width, "width"))
            if height is not None:
                res["height"] = int(require_positive(height, "height"))
            args.append(res)
        return self._export(
            "sch_ManufactureData.getPngFile",
            args,
            output_path,
            default_name=f"{clean_name}.png",
            default_mime="image/png",
        )

    def export_svg(
        self,
        output_path: Path | str | None = None,
        *,
        file_name: str = "Schematic",
    ) -> LiveExportFile:
        """Export schematic SVG (or multi-page ZIP) via ``sch_ManufactureData.getSvgFile``."""
        clean_name = require_non_empty_str(file_name, "file_name")
        return self._export(
            "sch_ManufactureData.getSvgFile",
            [clean_name],
            output_path,
            default_name=f"{clean_name}.svg",
            default_mime="image/svg+xml",
        )

    def export_pdf(
        self,
        output_path: Path | str | None = None,
        *,
        file_name: str = "Schematic",
    ) -> LiveExportFile:
        """Export schematic PDF via deprecated ``sch_ManufactureData.getExportDocumentFile``."""
        clean_name = require_non_empty_str(file_name, "file_name")
        try:
            return self._export(
                "sch_ManufactureData.getExportDocumentFile",
                [clean_name, "PDF", None, "Current Schematic Page"],
                output_path,
                default_name=f"{clean_name}.pdf",
                default_mime="application/pdf",
            )
        except BridgeError as exc:
            raise BridgeError(
                "Schematic PDF export via sch_ManufactureData.getExportDocumentFile "
                f"is unsupported or failed on the connected EasyEDA Pro build: {exc.message}",
                code=exc.code,
                details={**exc.details, "api_path": "sch_ManufactureData.getExportDocumentFile"},
            ) from exc

    def navigate_to(self, x: float, y: float) -> bool:
        """Center the schematic canvas viewport on (x, y)."""
        cx = self._to_canvas(x, "x")
        cy = self._to_canvas(y, "y")
        return bool(self._invoke("sch_Document.navigateToCoordinates", cx, cy))

    def save(self) -> bool:
        """Save the currently active schematic document."""
        return bool(self._invoke("sch_Document.save"))
