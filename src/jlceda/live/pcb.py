"""Live PCB proxy client over the EasyEDA Pro reverse-canvas bridge."""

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
    LiveLayerInfo,
    LivePcbArc,
    LivePcbComponent,
    LivePcbNet,
    LivePcbPad,
    LivePcbPolyline,
    LivePcbPour,
    LivePcbRegion,
    LivePcbText,
    LivePcbTrack,
    LivePcbVia,
    LiveSelectedPrimitive,
    mm_to_pcb_mil,
    pcb_mil_to_mm,
)
from jlceda.live.transport import LiveTransport
from jlceda.pcb.layers import PCB_LayerId, _coerce_layer_id

_VALID_COORD_UNITS = frozenset({"mm", "native"})
_VALID_PAD_SHAPES = frozenset({"ELLIPSE", "RECT", "OVAL", "POLYGON"})
_COPPER_LAYER_IDS = frozenset({1, 2} | set(range(15, 45)))
_REGION_ALLOWED_LAYER_IDS = frozenset({1, 2, 12} | set(range(15, 45)))
_PAD_ALLOWED_LAYER_IDS = frozenset(
    {int(PCB_LayerId.TOP_LAYER), int(PCB_LayerId.BOTTOM_LAYER), int(PCB_LayerId.MULTI_LAYER)}
)
_COMPONENT_ALLOWED_LAYER_IDS = frozenset(
    {int(PCB_LayerId.TOP_LAYER), int(PCB_LayerId.BOTTOM_LAYER)}
)

_PRIMITIVE_TYPE_TO_API: dict[str, tuple[str, str]] = {
    "component": ("component", "pcb_PrimitiveComponent"),
    "pad": ("pad", "pcb_PrimitivePad"),
    "line": ("line", "pcb_PrimitiveLine"),
    "track": ("line", "pcb_PrimitiveLine"),
    "arc": ("arc", "pcb_PrimitiveArc"),
    "via": ("via", "pcb_PrimitiveVia"),
    "polyline": ("polyline", "pcb_PrimitivePolyline"),
    "pour": ("pour", "pcb_PrimitivePour"),
    "region": ("region", "pcb_PrimitiveRegion"),
    "string": ("string", "pcb_PrimitiveString"),
    "text": ("string", "pcb_PrimitiveString"),
}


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


def _validate_live_copper_count(count: int) -> int:
    if isinstance(count, bool) or not isinstance(count, int) or count < 2 or count > 32 or count % 2 != 0:
        raise ValidationError(
            f"Copper layer count must be an even integer in 2..32, got {count!r}",
            details={"count": count},
        )
    return count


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


def _extract_polygon_source(raw: dict[str, Any]) -> list[Any]:
    for key in ("source", "polygonSource", "complexSource"):
        candidate = raw.get(key)
        if isinstance(candidate, list):
            return candidate
    for key in ("polygon", "complexPolygon"):
        nested = raw.get(key)
        if isinstance(nested, dict):
            for sub_key in (
                "source",
                "polygonSource",
                "complexSource",
                "polygon",
                "complexPolygon",
            ):
                candidate = nested.get(sub_key)
                if isinstance(candidate, list):
                    return candidate
        elif isinstance(nested, list):
            return nested
    return []


def _shift_polygon_source(source: list[Any], cdx: float, cdy: float) -> list[Any]:
    """Translate all XY coordinate pairs in a TPCB_PolygonSourceArray by (cdx, cdy)."""
    if not source:
        return []
    if isinstance(source[0], list):
        return [_shift_polygon_source(sub, cdx, cdy) for sub in source if isinstance(sub, list)]

    out: list[Any] = []
    i = 0
    mode = "L"
    while i < len(source):
        token = source[i]
        if isinstance(token, str):
            mode = token
            out.append(token)
            i += 1
            if mode in ("ARC", "CARC") and i + 2 < len(source):
                out.append(source[i])
                out.append(float(source[i + 1]) + cdx)
                out.append(float(source[i + 2]) + cdy)
                i += 3
            elif mode == "R" and i + 5 < len(source):
                out.append(float(source[i]) + cdx)
                out.append(float(source[i + 1]) + cdy)
                out.extend(source[i + 2 : i + 6])
                i += 6
            elif mode == "CIRCLE" and i + 2 < len(source):
                out.append(float(source[i]) + cdx)
                out.append(float(source[i + 1]) + cdy)
                out.append(source[i + 2])
                i += 3
            continue
        if i + 1 < len(source) and not isinstance(source[i + 1], str):
            out.append(float(token) + cdx)
            out.append(float(source[i + 1]) + cdy)
            i += 2
        else:
            out.append(token)
            i += 1
    return out


def _flatten_pcb_drc_entries(
    entries: list[Any],
    parent_rule: str = "",
) -> list[LiveDrcViolation]:
    violations: list[LiveDrcViolation] = []
    for entry in entries:
        if isinstance(entry, str):
            violations.append(
                LiveDrcViolation(severity="ERROR", rule=parent_rule or "DRC", message=entry)
            )
            continue
        if not isinstance(entry, dict):
            continue

        group_label = str(
            entry.get("rule")
            or entry.get("ruleName")
            or entry.get("name")
            or entry.get("title")
            or entry.get("category")
            or parent_rule
            or ""
        )

        nested_children: list[Any] | None = None
        for child_key in ("list", "children", "items", "violations", "errors"):
            candidate = entry.get(child_key)
            if isinstance(candidate, list):
                nested_children = candidate
                break

        if nested_children is not None:
            violations.extend(_flatten_pcb_drc_entries(nested_children, parent_rule=group_label))
            continue

        raw_sev = str(
            entry.get("type") or entry.get("severity") or entry.get("level") or "error"
        ).lower()
        if raw_sev in ("warn", "warning"):
            severity = "WARNING"
        elif raw_sev == "info":
            severity = "INFO"
        else:
            severity = "ERROR"

        rule = group_label or "DRC"
        message = str(
            entry.get("message")
            or entry.get("explanation")
            or entry.get("description")
            or entry.get("text")
            or f"{rule} violation"
        )
        net_val = entry.get("net")
        raw_prims = entry.get("primitives")
        if isinstance(raw_prims, list):
            prims = [p for p in raw_prims if isinstance(p, dict)]
        elif entry.get("globalIndex") or entry.get("primitiveId"):
            prims = [
                {
                    k: v
                    for k, v in entry.items()
                    if k in ("primitiveId", "globalIndex", "name", "designator", "layer")
                }
            ]
        else:
            prims = []

        violations.append(
            LiveDrcViolation(
                severity=severity,
                rule=rule,
                message=message,
                net=str(net_val) if net_val is not None else None,
                primitives=prims,
            )
        )
    return violations


class LivePcbClient:
    """Strongly-typed real-time PCB proxy operating over ``LiveTransport``."""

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
        """Coordinate unit exposed by this proxy ('mm' or 'native' mil)."""
        return self._coord_unit

    def _invoke(self, api_path: str, *args: Any, timeout: float | None = None) -> Any:
        return self._transport.execute(
            "invoke_api",
            {"api_path": api_path, "args": list(args)},
            timeout=timeout,
        )

    def _create_polygon_primitive(
        self,
        api_path: str,
        polygon_source: list[Any],
        *,
        complex_poly: bool = False,
        args_before: list[Any] | None = None,
        args_after: list[Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        return self._transport.execute(
            "create_polygon_primitive",
            {
                "api_path": api_path,
                "polygon_source": polygon_source,
                "complex": complex_poly,
                "args_before": args_before or [],
                "args_after": args_after or [],
            },
            timeout=timeout,
        )

    def _modify_polygon_primitive(
        self,
        api_path: str,
        primitive_id: str,
        property_patch: dict[str, Any],
        *,
        polygon_field: str = "polygon",
        polygon_source: list[Any] | None = None,
        complex_poly: bool = False,
        timeout: float | None = None,
    ) -> Any:
        params: dict[str, Any] = {
            "api_path": api_path,
            "primitive_id": primitive_id,
            "property": property_patch,
            "polygon_field": polygon_field,
            "complex": complex_poly,
        }
        if polygon_source is not None:
            params["polygon_source"] = polygon_source
        return self._transport.execute("modify_polygon_primitive", params, timeout=timeout)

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
            return mm_to_pcb_mil(numeric)
        return numeric

    def _from_canvas(self, value: Any, default: float = 0.0) -> float:
        if value is None:
            numeric = default
        else:
            numeric = require_finite(value, "value")
        if self._coord_unit == "mm":
            return pcb_mil_to_mm(numeric)
        return numeric

    def _points_to_polygon_source(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        *,
        close: bool,
    ) -> list[Any]:
        coerced = [_coerce_point(pt) for pt in points]
        if close:
            if len(coerced) < 3:
                raise ValidationError(
                    "Closed polygon requires at least 3 points",
                    details={"count": len(coerced)},
                )
            first = coerced[0]
            last = coerced[-1]
            if abs(first.x - last.x) > 1e-9 or abs(first.y - last.y) > 1e-9:
                coerced.append(first)
        elif len(coerced) < 2:
            raise ValidationError(
                "Polyline requires at least 2 points",
                details={"count": len(coerced)},
            )

        src: list[Any] = [
            self._to_canvas(coerced[0].x, "points[0].x"),
            self._to_canvas(coerced[0].y, "points[0].y"),
            "L",
        ]
        for idx, pt in enumerate(coerced[1:], start=1):
            src.append(self._to_canvas(pt.x, f"points[{idx}].x"))
            src.append(self._to_canvas(pt.y, f"points[{idx}].y"))
        return src

    def _convert_polygon_source_from_canvas(self, source: list[Any]) -> list[Any]:
        if not source:
            return []
        if isinstance(source[0], list):
            return [
                self._convert_polygon_source_from_canvas(sub)
                for sub in source
                if isinstance(sub, list)
            ]
        out: list[Any] = []
        i = 0
        mode = "L"
        while i < len(source):
            token = source[i]
            if isinstance(token, str):
                mode = token
                out.append(token)
                i += 1
                if mode in ("ARC", "CARC") and i + 2 < len(source):
                    out.append(float(source[i]))  # arcAngle in degrees
                    out.append(self._from_canvas(source[i + 1]))
                    out.append(self._from_canvas(source[i + 2]))
                    i += 3
                elif mode == "R" and i + 5 < len(source):
                    out.append(self._from_canvas(source[i]))
                    out.append(self._from_canvas(source[i + 1]))
                    out.append(self._from_canvas(source[i + 2]))
                    out.append(self._from_canvas(source[i + 3]))
                    out.append(float(source[i + 4]))  # rotation in degrees
                    out.append(self._from_canvas(source[i + 5]))
                    i += 6
                elif mode == "CIRCLE" and i + 2 < len(source):
                    out.append(self._from_canvas(source[i]))
                    out.append(self._from_canvas(source[i + 1]))
                    out.append(self._from_canvas(source[i + 2]))
                    i += 3
                continue
            if i + 1 < len(source) and not isinstance(source[i + 1], str):
                out.append(self._from_canvas(token))
                out.append(self._from_canvas(source[i + 1]))
                i += 2
            else:
                out.append(token)
                i += 1
        return out

    def _extract_points_from_source(self, converted_source: list[Any]) -> list[Point2D]:
        if not converted_source:
            return []
        if isinstance(converted_source[0], list):
            return self._extract_points_from_source(converted_source[0])
        pts: list[Point2D] = []
        i = 0
        while i < len(converted_source):
            token = converted_source[i]
            if isinstance(token, str):
                i += 1
                if token in ("ARC", "CARC") and i + 2 < len(converted_source):
                    pts.append(
                        Point2D(
                            x=float(converted_source[i + 1]),
                            y=float(converted_source[i + 2]),
                        )
                    )
                    i += 3
                elif token == "R" and i + 5 < len(converted_source):
                    rx = float(converted_source[i])
                    ry = float(converted_source[i + 1])
                    rw = float(converted_source[i + 2])
                    rh = float(converted_source[i + 3])
                    pts.extend(
                        [
                            Point2D(x=rx, y=ry),
                            Point2D(x=rx + rw, y=ry),
                            Point2D(x=rx + rw, y=ry - rh),
                            Point2D(x=rx, y=ry - rh),
                        ]
                    )
                    i += 6
                elif token == "CIRCLE" and i + 2 < len(converted_source):
                    pts.append(
                        Point2D(
                            x=float(converted_source[i]),
                            y=float(converted_source[i + 1]),
                        )
                    )
                    i += 3
                continue
            if i + 1 < len(converted_source) and not isinstance(converted_source[i + 1], str):
                pts.append(Point2D(x=float(token), y=float(converted_source[i + 1])))
                i += 2
            else:
                i += 1
        return pts

    def _convert_pad_shape_from_canvas(self, raw_shape: Any) -> Any:
        if not isinstance(raw_shape, list) or not raw_shape:
            return raw_shape
        kind = raw_shape[0]
        if kind in ("ELLIPSE", "OVAL") and len(raw_shape) >= 3:
            return [kind, self._from_canvas(raw_shape[1]), self._from_canvas(raw_shape[2])]
        if kind == "RECT" and len(raw_shape) >= 4:
            return [
                "RECT",
                self._from_canvas(raw_shape[1]),
                self._from_canvas(raw_shape[2]),
                float(raw_shape[3]),
            ]
        if kind == "NGON" and len(raw_shape) >= 3:
            return ["NGON", self._from_canvas(raw_shape[1]), int(raw_shape[2])]
        if kind == "POLYGON" and len(raw_shape) >= 2 and isinstance(raw_shape[1], list):
            return ["POLYGON", self._convert_polygon_source_from_canvas(raw_shape[1])]
        return raw_shape

    def _convert_pad_hole_from_canvas(self, raw_hole: Any) -> Any:
        if not isinstance(raw_hole, list) or not raw_hole:
            return raw_hole
        kind = raw_hole[0]
        converted: list[Any] = [kind]
        for elem in raw_hole[1:]:
            if isinstance(elem, (int, float)) and not isinstance(elem, bool):
                converted.append(self._from_canvas(elem))
            else:
                converted.append(elem)
        return converted

    def _parse_component(self, raw: dict[str, Any]) -> LivePcbComponent:
        other_prop = raw.get("otherProperty")
        other_dict = dict(other_prop) if isinstance(other_prop, dict) else {}
        comp_meta = raw.get("component") if isinstance(raw.get("component"), dict) else {}
        fp_meta = raw.get("footprint") if isinstance(raw.get("footprint"), dict) else {}
        raw_val = raw.get("value")
        if raw_val is None:
            raw_val = other_dict.get("Value", other_dict.get("value", ""))
        add_bom = raw.get("addIntoBom")
        raw_pads = raw.get("pads")
        pads_list = [p for p in raw_pads if isinstance(p, dict)] if isinstance(raw_pads, list) else []
        return LivePcbComponent(
            primitive_id=str(raw.get("primitiveId") or ""),
            designator=str(raw.get("designator") or ""),
            name=str(raw.get("name") or comp_meta.get("name") or ""),
            value=str(raw_val or ""),
            footprint_name=str(raw.get("footprintName") or fp_meta.get("name") or ""),
            layer=int(raw.get("layer") or PCB_LayerId.TOP_LAYER),
            x=self._from_canvas(raw.get("x", 0.0)),
            y=self._from_canvas(raw.get("y", 0.0)),
            rotation=float(raw.get("rotation") or 0.0),
            locked=bool(raw.get("primitiveLock", raw.get("locked", False))),
            add_into_bom=True if add_bom is None else bool(add_bom),
            supplier_id=raw.get("supplierId"),
            pads=pads_list,
            other_property=other_dict,
        )

    def _parse_pad(self, raw: dict[str, Any]) -> LivePcbPad:
        return LivePcbPad(
            primitive_id=str(raw.get("primitiveId") or ""),
            pad_number=str(raw.get("padNumber") or ""),
            layer=int(raw.get("layer") or PCB_LayerId.TOP_LAYER),
            x=self._from_canvas(raw.get("x", 0.0)),
            y=self._from_canvas(raw.get("y", 0.0)),
            rotation=float(raw.get("rotation") or 0.0),
            net=str(raw.get("net") or ""),
            shape=self._convert_pad_shape_from_canvas(raw.get("pad", raw.get("shape"))),
            hole=self._convert_pad_hole_from_canvas(raw.get("hole")),
            parent_component_id=raw.get("parentComponentPrimitiveId") or raw.get("parentComponentId"),
            locked=bool(raw.get("primitiveLock", raw.get("locked", False))),
        )

    def _parse_track(self, raw: dict[str, Any]) -> LivePcbTrack:
        return LivePcbTrack(
            primitive_id=str(raw.get("primitiveId") or ""),
            layer=int(raw.get("layer") or PCB_LayerId.TOP_LAYER),
            start=Point2D(
                x=self._from_canvas(raw.get("startX", 0.0)),
                y=self._from_canvas(raw.get("startY", 0.0)),
            ),
            end=Point2D(
                x=self._from_canvas(raw.get("endX", 0.0)),
                y=self._from_canvas(raw.get("endY", 0.0)),
            ),
            width=self._from_canvas(raw.get("lineWidth", 10.0)),
            net=str(raw.get("net") or ""),
            locked=bool(raw.get("primitiveLock", raw.get("locked", False))),
        )

    def _parse_arc(self, raw: dict[str, Any]) -> LivePcbArc:
        return LivePcbArc(
            primitive_id=str(raw.get("primitiveId") or ""),
            layer=int(raw.get("layer") or PCB_LayerId.TOP_LAYER),
            start=Point2D(
                x=self._from_canvas(raw.get("startX", 0.0)),
                y=self._from_canvas(raw.get("startY", 0.0)),
            ),
            end=Point2D(
                x=self._from_canvas(raw.get("endX", 0.0)),
                y=self._from_canvas(raw.get("endY", 0.0)),
            ),
            arc_angle=float(raw.get("arcAngle") or 90.0),
            width=self._from_canvas(raw.get("lineWidth", 10.0)),
            net=str(raw.get("net") or ""),
            locked=bool(raw.get("primitiveLock", raw.get("locked", False))),
        )

    def _parse_via(self, raw: dict[str, Any]) -> LivePcbVia:
        return LivePcbVia(
            primitive_id=str(raw.get("primitiveId") or ""),
            x=self._from_canvas(raw.get("x", 0.0)),
            y=self._from_canvas(raw.get("y", 0.0)),
            diameter=self._from_canvas(raw.get("diameter", 24.0)),
            hole_diameter=self._from_canvas(raw.get("holeDiameter", 12.0)),
            via_type=int(raw.get("viaType") or 0),
            net=str(raw.get("net") or ""),
            locked=bool(raw.get("primitiveLock", raw.get("locked", False))),
        )

    def _parse_polyline(self, raw: dict[str, Any]) -> LivePcbPolyline:
        raw_src = _extract_polygon_source(raw)
        converted_src = self._convert_polygon_source_from_canvas(raw_src)
        return LivePcbPolyline(
            primitive_id=str(raw.get("primitiveId") or ""),
            layer=int(raw.get("layer") or PCB_LayerId.TOP_LAYER),
            source=converted_src,
            points=self._extract_points_from_source(converted_src),
            width=self._from_canvas(raw.get("lineWidth", 10.0)),
            net=str(raw.get("net") or ""),
            locked=bool(raw.get("primitiveLock", raw.get("locked", False))),
        )

    def _parse_pour(self, raw: dict[str, Any]) -> LivePcbPour:
        raw_src = _extract_polygon_source(raw)
        converted_src = self._convert_polygon_source_from_canvas(raw_src)
        return LivePcbPour(
            primitive_id=str(raw.get("primitiveId") or ""),
            layer=int(raw.get("layer") or PCB_LayerId.TOP_LAYER),
            net=str(raw.get("net") or ""),
            pour_name=str(raw.get("pourName") or ""),
            fill_method=str(raw.get("pourFillMethod") or "solid"),
            priority=int(raw.get("pourPriority") or 0),
            width=self._from_canvas(raw.get("lineWidth", 10.0)),
            source=converted_src,
            locked=bool(raw.get("primitiveLock", raw.get("locked", False))),
        )

    def _parse_region(self, raw: dict[str, Any]) -> LivePcbRegion:
        raw_src = _extract_polygon_source(raw)
        converted_src = self._convert_polygon_source_from_canvas(raw_src)
        raw_rules = raw.get("ruleType")
        rules = [int(r) for r in raw_rules] if isinstance(raw_rules, list) else []
        return LivePcbRegion(
            primitive_id=str(raw.get("primitiveId") or ""),
            layer=int(raw.get("layer") or PCB_LayerId.MULTI_LAYER),
            region_name=str(raw.get("regionName") or ""),
            rule_type=rules,
            width=self._from_canvas(raw.get("lineWidth", 10.0)),
            source=converted_src,
            locked=bool(raw.get("primitiveLock", raw.get("locked", False))),
        )

    def _parse_text(self, raw: dict[str, Any]) -> LivePcbText:
        return LivePcbText(
            primitive_id=str(raw.get("primitiveId") or ""),
            layer=int(raw.get("layer") or PCB_LayerId.TOP_SILK),
            text=str(raw.get("text") or ""),
            x=self._from_canvas(raw.get("x", 0.0)),
            y=self._from_canvas(raw.get("y", 0.0)),
            font_size=self._from_canvas(raw.get("fontSize", 45.0)),
            line_width=self._from_canvas(raw.get("lineWidth", 6.0)),
            rotation=float(raw.get("rotation") or 0.0),
            mirror=bool(raw.get("mirror", False)),
            locked=bool(raw.get("primitiveLock", raw.get("locked", False))),
        )

    def _parse_layer(self, raw: dict[str, Any]) -> LiveLayerInfo:
        return LiveLayerInfo(
            id=int(raw["id"]),
            name=str(raw.get("name") or f"Layer{raw['id']}"),
            type=str(raw.get("type") or "OTHER"),
            color=str(raw.get("color") or ""),
            layer_status=int(raw.get("layerStatus") if raw.get("layerStatus") is not None else 1),
            locked=bool(raw.get("locked", False)),
            transparency=float(raw.get("transparency") or 0.0),
        )

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def get_components(
        self,
        layer: int | PCB_LayerId | None = None,
    ) -> list[LivePcbComponent]:
        """List PCB components, optionally filtered by layer."""
        if layer is None:
            raw_list = self._invoke("pcb_PrimitiveComponent.getAll")
        else:
            raw_list = self._invoke("pcb_PrimitiveComponent.getAll", _coerce_layer_id(layer))
        if not isinstance(raw_list, list):
            return []
        return [self._parse_component(item) for item in raw_list if isinstance(item, dict)]

    def get_tracks(
        self,
        net: str | None = None,
        layer: int | PCB_LayerId | None = None,
    ) -> list[LivePcbTrack]:
        """List PCB straight track/line primitives."""
        target_layer = _coerce_layer_id(layer) if layer is not None else None
        if net is None:
            raw_list = self._invoke("pcb_PrimitiveLine.getAll")
        elif target_layer is None:
            raw_list = self._invoke("pcb_PrimitiveLine.getAll", net)
        else:
            raw_list = self._invoke("pcb_PrimitiveLine.getAll", net, target_layer)
        if not isinstance(raw_list, list):
            return []
        tracks = [self._parse_track(item) for item in raw_list if isinstance(item, dict)]
        if net is None and target_layer is not None:
            tracks = [t for t in tracks if t.layer == target_layer]
        return tracks

    def get_arcs(
        self,
        net: str | None = None,
        layer: int | PCB_LayerId | None = None,
    ) -> list[LivePcbArc]:
        """List PCB circular arc primitives."""
        target_layer = _coerce_layer_id(layer) if layer is not None else None
        if net is None:
            raw_list = self._invoke("pcb_PrimitiveArc.getAll")
        elif target_layer is None:
            raw_list = self._invoke("pcb_PrimitiveArc.getAll", net)
        else:
            raw_list = self._invoke("pcb_PrimitiveArc.getAll", net, target_layer)
        if not isinstance(raw_list, list):
            return []
        arcs = [self._parse_arc(item) for item in raw_list if isinstance(item, dict)]
        if net is None and target_layer is not None:
            arcs = [a for a in arcs if a.layer == target_layer]
        return arcs

    def get_pads(
        self,
        layer: int | PCB_LayerId | None = None,
        net: str | None = None,
    ) -> list[LivePcbPad]:
        """List standalone PCB pad primitives."""
        target_layer = _coerce_layer_id(layer) if layer is not None else None
        if target_layer is None:
            raw_list = self._invoke("pcb_PrimitivePad.getAll")
        elif net is None:
            raw_list = self._invoke("pcb_PrimitivePad.getAll", target_layer)
        else:
            raw_list = self._invoke("pcb_PrimitivePad.getAll", target_layer, net)
        if not isinstance(raw_list, list):
            return []
        pads = [self._parse_pad(item) for item in raw_list if isinstance(item, dict)]
        if target_layer is None and net is not None:
            pads = [p for p in pads if p.net == net]
        return pads

    def get_vias(self, net: str | None = None) -> list[LivePcbVia]:
        """List PCB via primitives."""
        if net is None:
            raw_list = self._invoke("pcb_PrimitiveVia.getAll")
        else:
            raw_list = self._invoke("pcb_PrimitiveVia.getAll", net)
        if not isinstance(raw_list, list):
            return []
        return [self._parse_via(item) for item in raw_list if isinstance(item, dict)]

    def get_pours(
        self,
        net: str | None = None,
        layer: int | PCB_LayerId | None = None,
    ) -> list[LivePcbPour]:
        """List PCB copper pour primitives."""
        target_layer = _coerce_layer_id(layer) if layer is not None else None
        if net is None:
            raw_list = self._invoke("pcb_PrimitivePour.getAll")
        elif target_layer is None:
            raw_list = self._invoke("pcb_PrimitivePour.getAll", net)
        else:
            raw_list = self._invoke("pcb_PrimitivePour.getAll", net, target_layer)
        if not isinstance(raw_list, list):
            return []
        pours = [self._parse_pour(item) for item in raw_list if isinstance(item, dict)]
        if net is None and target_layer is not None:
            pours = [p for p in pours if p.layer == target_layer]
        return pours

    def get_regions(self, layer: int | PCB_LayerId | None = None) -> list[LivePcbRegion]:
        """List PCB rule/keepout region primitives."""
        if layer is None:
            raw_list = self._invoke("pcb_PrimitiveRegion.getAll")
        else:
            raw_list = self._invoke("pcb_PrimitiveRegion.getAll", _coerce_layer_id(layer))
        if not isinstance(raw_list, list):
            return []
        return [self._parse_region(item) for item in raw_list if isinstance(item, dict)]

    def get_texts(self, layer: int | PCB_LayerId | None = None) -> list[LivePcbText]:
        """List PCB string/silkscreen text primitives."""
        if layer is None:
            raw_list = self._invoke("pcb_PrimitiveString.getAll")
        else:
            raw_list = self._invoke("pcb_PrimitiveString.getAll", _coerce_layer_id(layer))
        if not isinstance(raw_list, list):
            return []
        return [self._parse_text(item) for item in raw_list if isinstance(item, dict)]

    def get_polylines(
        self,
        net: str | None = None,
        layer: int | PCB_LayerId | None = None,
    ) -> list[LivePcbPolyline]:
        """List PCB polyline primitives."""
        target_layer = _coerce_layer_id(layer) if layer is not None else None
        if net is None:
            raw_list = self._invoke("pcb_PrimitivePolyline.getAll")
        elif target_layer is None:
            raw_list = self._invoke("pcb_PrimitivePolyline.getAll", net)
        else:
            raw_list = self._invoke("pcb_PrimitivePolyline.getAll", net, target_layer)
        if not isinstance(raw_list, list):
            return []
        polylines = [self._parse_polyline(item) for item in raw_list if isinstance(item, dict)]
        if net is None and target_layer is not None:
            polylines = [pl for pl in polylines if pl.layer == target_layer]
        return polylines

    def get_board_outline(self) -> list[LivePcbPolyline]:
        """List polylines on ``PCB_LayerId.BOARD_OUTLINE`` (11)."""
        return self.get_polylines(layer=PCB_LayerId.BOARD_OUTLINE)

    def get_nets(self) -> list[LivePcbNet]:
        """List all PCB nets with color and routed length."""
        raw_list = self._invoke("pcb_Net.getAllNets")
        if not isinstance(raw_list, list):
            return []
        nets: list[LivePcbNet] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            color = item.get("color")
            nets.append(
                LivePcbNet(
                    net=str(item.get("net") or ""),
                    color=dict(color) if isinstance(color, dict) else None,
                    length=self._from_canvas(item.get("length", 0.0)),
                )
            )
        return nets

    def get_primitives(
        self,
        kind: str | None = None,
        layer: int | PCB_LayerId | None = None,
        net: str | None = None,
    ) -> dict[str, list[Any]]:
        """Read PCB primitives grouped by category (optionally filtered by kind/layer/net)."""
        if kind is None:
            return {
                "components": self.get_components(layer=layer),
                "tracks": self.get_tracks(net=net, layer=layer),
                "arcs": self.get_arcs(net=net, layer=layer),
                "pads": self.get_pads(layer=layer, net=net),
                "vias": self.get_vias(net=net),
                "pours": self.get_pours(net=net, layer=layer),
                "regions": self.get_regions(layer=layer),
                "texts": self.get_texts(layer=layer),
                "polylines": self.get_polylines(net=net, layer=layer),
            }
        clean = kind.lower()
        if clean == "component":
            return {"components": self.get_components(layer=layer)}
        if clean in ("track", "line"):
            return {"tracks": self.get_tracks(net=net, layer=layer)}
        if clean == "arc":
            return {"arcs": self.get_arcs(net=net, layer=layer)}
        if clean == "pad":
            return {"pads": self.get_pads(layer=layer, net=net)}
        if clean == "via":
            return {"vias": self.get_vias(net=net)}
        if clean == "pour":
            return {"pours": self.get_pours(net=net, layer=layer)}
        if clean == "region":
            return {"regions": self.get_regions(layer=layer)}
        if clean in ("text", "string"):
            return {"texts": self.get_texts(layer=layer)}
        if clean == "polyline":
            return {"polylines": self.get_polylines(net=net, layer=layer)}
        raise ValidationError(
            f"Unsupported PCB primitive kind {kind!r}",
            details={"kind": kind},
        )

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------

    def place_component(
        self,
        component: dict[str, Any],
        x: float,
        y: float,
        *,
        layer: int | PCB_LayerId = PCB_LayerId.TOP_LAYER,
        rotation: float = 0.0,
        locked: bool = False,
        designator: str | None = None,
        value: str | None = None,
    ) -> LivePcbComponent:
        """Place a PCB footprint/device component onto the live board."""
        if not isinstance(component, dict) or not component.get("uuid"):
            raise ValidationError(
                "component must be a dict containing a non-empty 'uuid'",
                details={"component": component},
            )
        lid = _coerce_layer_id(layer)
        if lid not in _COMPONENT_ALLOWED_LAYER_IDS:
            raise ValidationError(
                f"PCB component layer must be TOP (1) or BOTTOM (2), got {lid}",
                details={"layer": lid},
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
            "pcb_PrimitiveComponent.create",
            comp_ref,
            lid,
            cx,
            cy,
            rot,
            bool(locked),
        )
        if not isinstance(created, dict) or not created.get("primitiveId"):
            raise BridgeError(
                "pcb_PrimitiveComponent.create returned empty or invalid component",
                details={"result": created},
            )

        prim_id = str(created["primitiveId"])
        if designator is not None or value is not None:
            modify_props: dict[str, Any] = {}
            if designator is not None:
                modify_props["designator"] = designator
            if value is not None:
                modify_props["otherProperty"] = {"Value": value}
            self._invoke("pcb_PrimitiveComponent.modify", prim_id, modify_props)
            refreshed = self._invoke("pcb_PrimitiveComponent.get", prim_id)
            if isinstance(refreshed, dict):
                created = refreshed

        return self._parse_component(created)

    def create_track(
        self,
        start: Point2D | tuple[float, float],
        end: Point2D | tuple[float, float],
        *,
        width: float = 0.25,
        layer: int | PCB_LayerId = PCB_LayerId.TOP_LAYER,
        net: str = "",
        locked: bool = False,
    ) -> LivePcbTrack:
        """Create a straight PCB track/line segment."""
        p_start = _coerce_point(start)
        p_end = _coerce_point(end)
        w = require_positive(width, "width")
        lid = _coerce_layer_id(layer)
        created = self._invoke(
            "pcb_PrimitiveLine.create",
            net,
            lid,
            self._to_canvas(p_start.x, "start.x"),
            self._to_canvas(p_start.y, "start.y"),
            self._to_canvas(p_end.x, "end.x"),
            self._to_canvas(p_end.y, "end.y"),
            self._to_canvas(w, "width"),
            bool(locked),
        )
        if not isinstance(created, dict):
            raise BridgeError("pcb_PrimitiveLine.create returned empty result")
        return self._parse_track(created)

    def create_arc(
        self,
        start: Point2D | tuple[float, float],
        end: Point2D | tuple[float, float],
        arc_angle: float,
        *,
        width: float = 0.25,
        layer: int | PCB_LayerId = PCB_LayerId.TOP_LAYER,
        net: str = "",
        locked: bool = False,
    ) -> LivePcbArc:
        """Create a two-point PCB arc with ``0 < abs(arc_angle) < 360``."""
        p_start = _coerce_point(start)
        p_end = _coerce_point(end)
        angle = require_finite(arc_angle, "arc_angle")
        if abs(angle) <= 0.0 or abs(angle) >= 360.0:
            raise ValidationError(
                f"PCB arc_angle must satisfy 0 < abs(arc_angle) < 360, got {angle}",
                details={"arc_angle": angle},
            )
        w = require_positive(width, "width")
        lid = _coerce_layer_id(layer)
        created = self._invoke(
            "pcb_PrimitiveArc.create",
            net,
            lid,
            self._to_canvas(p_start.x, "start.x"),
            self._to_canvas(p_start.y, "start.y"),
            self._to_canvas(p_end.x, "end.x"),
            self._to_canvas(p_end.y, "end.y"),
            angle,
            self._to_canvas(w, "width"),
            1,
            bool(locked),
        )
        if not isinstance(created, dict):
            raise BridgeError("pcb_PrimitiveArc.create returned empty result")
        return self._parse_arc(created)

    def create_pad(
        self,
        pad_number: str,
        x: float,
        y: float,
        *,
        layer: int | PCB_LayerId = PCB_LayerId.TOP_LAYER,
        shape: Literal["ELLIPSE", "RECT", "OVAL", "POLYGON"] = "RECT",
        width: float = 1.0,
        height: float = 1.0,
        drill_diameter: float = 0.0,
        rotation: float = 0.0,
        net: str = "",
        plated: bool = True,
        locked: bool = False,
    ) -> LivePcbPad:
        """Create a standalone SMD or through-hole PCB pad."""
        if not isinstance(pad_number, str):
            raise ValidationError("pad_number must be a string")
        if shape not in _VALID_PAD_SHAPES:
            raise ValidationError(
                f"Unsupported pad shape {shape!r}; expected one of {sorted(_VALID_PAD_SHAPES)}",
                details={"shape": shape},
            )
        w = require_positive(width, "width")
        h = require_positive(height, "height")
        drill = require_non_negative(drill_diameter, "drill_diameter")
        rot = require_finite(rotation, "rotation")

        cw = self._to_canvas(w, "width")
        ch = self._to_canvas(h, "height")
        if shape == "RECT":
            pad_shape: list[Any] = ["RECT", cw, ch, 0]
        elif shape in ("ELLIPSE", "OVAL"):
            pad_shape = [shape, cw, ch]
        else:
            pad_shape = ["POLYGON", [["R", -cw * 0.5, ch * 0.5, cw, ch, 0, 0]]]

        if drill > 0.0:
            hole: list[Any] | None = ["ROUND", self._to_canvas(drill, "drill_diameter")]
            lid = int(PCB_LayerId.MULTI_LAYER)
        else:
            hole = None
            lid = _coerce_layer_id(layer)
            if lid not in _PAD_ALLOWED_LAYER_IDS:
                raise ValidationError(
                    f"Pad layer must be TOP (1), BOTTOM (2), or MULTI (12), got {lid}",
                    details={"layer": lid},
                )

        cx = self._to_canvas(x, "x")
        cy = self._to_canvas(y, "y")
        args: list[Any] = [
            lid,
            pad_number,
            cx,
            cy,
            rot,
            pad_shape,
            net,
            hole,
            0,
            0,
            0,
            bool(plated),
            0,
        ]
        if locked:
            args.extend([None, None, None, True])

        created = self._invoke("pcb_PrimitivePad.create", *args)
        if not isinstance(created, dict):
            raise BridgeError("pcb_PrimitivePad.create returned empty result")
        return self._parse_pad(created)

    def create_via(
        self,
        x: float,
        y: float,
        *,
        diameter: float = 0.6,
        hole_diameter: float = 0.3,
        net: str = "",
        via_type: int = 0,
        locked: bool = False,
    ) -> LivePcbVia:
        """Create a PCB via (validating ``diameter > hole_diameter > 0``)."""
        d = require_positive(diameter, "diameter")
        hd = require_positive(hole_diameter, "hole_diameter")
        if d <= hd:
            raise ValidationError(
                f"Via diameter ({d}) must be strictly greater than hole_diameter ({hd})",
                details={"diameter": d, "hole_diameter": hd},
            )
        if isinstance(via_type, bool) or not isinstance(via_type, int):
            raise ValidationError("via_type must be an integer")
        cx = self._to_canvas(x, "x")
        cy = self._to_canvas(y, "y")
        cd = self._to_canvas(d, "diameter")
        chd = self._to_canvas(hd, "hole_diameter")
        args: list[Any] = [net, cx, cy, chd, cd, via_type]
        if locked:
            args.extend([None, None, True])
        created = self._invoke("pcb_PrimitiveVia.create", *args)
        if not isinstance(created, dict):
            raise BridgeError("pcb_PrimitiveVia.create returned empty result")
        return self._parse_via(created)

    def create_polyline(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        *,
        layer: int | PCB_LayerId = PCB_LayerId.TOP_LAYER,
        width: float = 0.25,
        net: str = "",
        close: bool = False,
        locked: bool = False,
    ) -> LivePcbPolyline:
        """Create a polygon-backed PCB polyline via ``create_polygon_primitive``."""
        lid = _coerce_layer_id(layer)
        w = require_positive(width, "width")
        cw = self._to_canvas(w, "width")
        polygon_source = self._points_to_polygon_source(points, close=close)
        created = self._create_polygon_primitive(
            "pcb_PrimitivePolyline.create",
            polygon_source,
            complex_poly=False,
            args_before=[net, lid],
            args_after=[cw, bool(locked)],
        )
        if not isinstance(created, dict):
            raise BridgeError("pcb_PrimitivePolyline.create returned empty result")
        return self._parse_polyline(created)

    def set_board_outline(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        *,
        width: float = 0.25,
        replace: bool = True,
    ) -> LivePcbPolyline:
        """Set or append the board outline on ``PCB_LayerId.BOARD_OUTLINE`` (11)."""
        if replace:
            existing = self.get_board_outline()
            if existing:
                ids = [item.primitive_id for item in existing if item.primitive_id]
                if ids:
                    self.delete_primitives(ids, primitive_type="Polyline")
        return self.create_polyline(
            points,
            layer=PCB_LayerId.BOARD_OUTLINE,
            width=width,
            net="",
            close=True,
            locked=False,
        )

    def create_pour(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        net: str,
        *,
        layer: int | PCB_LayerId = PCB_LayerId.TOP_LAYER,
        fill_method: str = "solid",
        preserve_silos: bool = False,
        pour_name: str = "",
        priority: int = 0,
        width: float = 0.25,
        locked: bool = False,
    ) -> LivePcbPour:
        """Create a PCB copper pour zone on a copper layer."""
        clean_net = require_non_empty_str(net, "net")
        lid = _coerce_layer_id(layer)
        if lid not in _COPPER_LAYER_IDS:
            raise ValidationError(
                f"Copper pour layer must be a copper signal layer, got {lid}",
                details={"layer": lid},
            )
        w = require_positive(width, "width")
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValidationError("priority must be an integer")
        cw = self._to_canvas(w, "width")
        polygon_source = self._points_to_polygon_source(points, close=True)
        created = self._create_polygon_primitive(
            "pcb_PrimitivePour.create",
            polygon_source,
            complex_poly=False,
            args_before=[clean_net, lid],
            args_after=[
                fill_method,
                bool(preserve_silos),
                pour_name,
                priority,
                cw,
                bool(locked),
            ],
        )
        if not isinstance(created, dict):
            raise BridgeError("pcb_PrimitivePour.create returned empty result")
        return self._parse_pour(created)

    def create_region(
        self,
        points: Sequence[Point2D | tuple[float, float]],
        *,
        layer: int | PCB_LayerId = PCB_LayerId.MULTI_LAYER,
        rule_type: Sequence[int] = (2, 5),
        region_name: str = "",
        width: float = 0.25,
        locked: bool = False,
    ) -> LivePcbRegion:
        """Create a PCB keepout/constraint region (validating ``TPCB_LayersOfRegion``)."""
        lid = _coerce_layer_id(layer)
        if lid not in _REGION_ALLOWED_LAYER_IDS:
            raise ValidationError(
                f"PCB region layer {lid} is not permitted by TPCB_LayersOfRegion "
                "(only copper layers 1, 2, 15..44 or MULTI_LAYER 12 are allowed; HOLE 47 is invalid)",
                details={"layer": lid},
            )
        w = require_positive(width, "width")
        cw = self._to_canvas(w, "width")
        rules = [int(r) for r in rule_type]
        polygon_source = self._points_to_polygon_source(points, close=True)
        created = self._create_polygon_primitive(
            "pcb_PrimitiveRegion.create",
            polygon_source,
            complex_poly=False,
            args_before=[lid],
            args_after=[rules, region_name, cw, bool(locked)],
        )
        if not isinstance(created, dict):
            raise BridgeError("pcb_PrimitiveRegion.create returned empty result")
        return self._parse_region(created)

    def create_text(
        self,
        text: str,
        x: float,
        y: float,
        *,
        layer: int | PCB_LayerId = PCB_LayerId.TOP_SILK,
        font_size: float = 1.2,
        line_width: float = 0.15,
        rotation: float = 0.0,
        mirror: bool = False,
        align_mode: int = 3,
        locked: bool = False,
    ) -> LivePcbText:
        """Create a PCB string/silkscreen text primitive."""
        if not isinstance(text, str):
            raise ValidationError(f"text must be a str, got {type(text).__name__}")
        lid = _coerce_layer_id(layer)
        fs = require_positive(font_size, "font_size")
        lw = require_positive(line_width, "line_width")
        rot = require_finite(rotation, "rotation")
        cx = self._to_canvas(x, "x")
        cy = self._to_canvas(y, "y")
        cfs = self._to_canvas(fs, "font_size")
        clw = self._to_canvas(lw, "line_width")
        created = self._invoke(
            "pcb_PrimitiveString.create",
            lid,
            cx,
            cy,
            text,
            "default",
            cfs,
            clw,
            int(align_mode),
            rot,
            False,
            0,
            bool(mirror),
            bool(locked),
        )
        if not isinstance(created, dict):
            raise BridgeError("pcb_PrimitiveString.create returned empty result")
        return self._parse_text(created)

    # ------------------------------------------------------------------
    # Move & Delete
    # ------------------------------------------------------------------

    def _resolve_primitive_api(self, primitive_id: str, primitive_type: str | None) -> tuple[str, str]:
        raw_type = primitive_type
        if raw_type is None:
            raw_type = self._invoke("pcb_Primitive.getPrimitiveTypeByPrimitiveId", primitive_id)
            if not isinstance(raw_type, str) or not raw_type.strip():
                raise NotFoundError(
                    f"PCB primitive {primitive_id!r} not found",
                    details={"primitive_id": primitive_id},
                )
        key = raw_type.strip().lower()
        if key not in _PRIMITIVE_TYPE_TO_API:
            raise ValidationError(
                f"Unsupported PCB primitive_type {raw_type!r}",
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
        layer: int | PCB_LayerId | None = None,
        primitive_type: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        clean_id = require_non_empty_str(primitive_id, "primitive_id")
        if (
            x is None
            and y is None
            and dx is None
            and dy is None
            and rotation is None
            and layer is None
        ):
            raise ValidationError(
                "At least one of x, y, dx, dy, rotation, layer must be provided"
            )

        kind, api_cls = self._resolve_primitive_api(clean_id, primitive_type)
        current = self._invoke(f"{api_cls}.get", clean_id)
        if not isinstance(current, dict):
            raise NotFoundError(
                f"PCB {kind} primitive {clean_id!r} not found",
                details={"primitive_id": clean_id, "primitive_type": kind},
            )

        cdx = self._to_canvas(dx, "dx") if dx is not None else 0.0
        cdy = self._to_canvas(dy, "dy") if dy is not None else 0.0
        patch: dict[str, Any] = {}

        if layer is not None and kind != "via":
            patch["layer"] = _coerce_layer_id(layer)

        if kind in ("component", "via", "pad", "string"):
            if x is not None:
                patch["x"] = self._to_canvas(x, "x")
            elif dx is not None:
                patch["x"] = float(current.get("x", 0.0)) + cdx
            if y is not None:
                patch["y"] = self._to_canvas(y, "y")
            elif dy is not None:
                patch["y"] = float(current.get("y", 0.0)) + cdy
            if rotation is not None and kind in ("component", "pad", "string"):
                patch["rotation"] = require_finite(rotation, "rotation")
        elif kind in ("line", "arc"):
            if dx is not None or dy is not None:
                patch["startX"] = float(current.get("startX", 0.0)) + cdx
                patch["startY"] = float(current.get("startY", 0.0)) + cdy
                patch["endX"] = float(current.get("endX", 0.0)) + cdx
                patch["endY"] = float(current.get("endY", 0.0)) + cdy
        elif kind in ("polyline", "pour", "region"):
            polygon_field = "polygon" if kind == "polyline" else "complexPolygon"
            poly_source: list[Any] | None = None
            if dx is not None or dy is not None:
                raw_src = _extract_polygon_source(current)
                poly_source = _shift_polygon_source(raw_src, cdx, cdy)
            if not patch and poly_source is None:
                raise ValidationError(
                    f"No applicable move fields for PCB primitive type {kind!r}",
                    details={"primitive_id": clean_id, "primitive_type": kind},
                )
            is_complex = bool(poly_source and isinstance(poly_source[0], list))
            self._modify_polygon_primitive(
                f"{api_cls}.modify",
                clean_id,
                patch,
                polygon_field=polygon_field,
                polygon_source=poly_source,
                complex_poly=is_complex,
            )
            refreshed = self._invoke(f"{api_cls}.get", clean_id)
            if not isinstance(refreshed, dict):
                raise BridgeError(
                    f"Failed to re-read PCB primitive {clean_id!r} after modify",
                    details={"primitive_id": clean_id, "primitive_type": kind},
                )
            return (kind, refreshed)

        if not patch:
            raise ValidationError(
                f"No applicable move fields for PCB primitive type {kind!r}",
                details={"primitive_id": clean_id, "primitive_type": kind},
            )

        self._invoke(f"{api_cls}.modify", clean_id, patch)
        refreshed = self._invoke(f"{api_cls}.get", clean_id)
        if not isinstance(refreshed, dict):
            raise BridgeError(
                f"Failed to re-read PCB primitive {clean_id!r} after modify",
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
        layer: int | PCB_LayerId | None = None,
        primitive_type: str | None = None,
    ) -> dict[str, Any]:
        """Move/rotate/change layer on any PCB primitive and re-read fresh state."""
        kind, refreshed = self._move_raw(
            primitive_id,
            x=x,
            y=y,
            dx=dx,
            dy=dy,
            rotation=rotation,
            layer=layer,
            primitive_type=primitive_type,
        )
        if kind == "component":
            return self._parse_component(refreshed).model_dump()
        if kind == "via":
            return self._parse_via(refreshed).model_dump()
        if kind == "pad":
            return self._parse_pad(refreshed).model_dump()
        if kind == "string":
            return self._parse_text(refreshed).model_dump()
        if kind == "line":
            return self._parse_track(refreshed).model_dump()
        if kind == "arc":
            return self._parse_arc(refreshed).model_dump()
        if kind == "polyline":
            return self._parse_polyline(refreshed).model_dump()
        if kind == "pour":
            return self._parse_pour(refreshed).model_dump()
        if kind == "region":
            return self._parse_region(refreshed).model_dump()
        return refreshed

    def move_component(
        self,
        primitive_id: str,
        *,
        x: float | None = None,
        y: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
        rotation: float | None = None,
        layer: int | PCB_LayerId | None = None,
    ) -> LivePcbComponent:
        """Move/rotate/flip a PCB component and return its refreshed DTO."""
        _, refreshed = self._move_raw(
            primitive_id,
            x=x,
            y=y,
            dx=dx,
            dy=dy,
            rotation=rotation,
            layer=layer,
            primitive_type="component",
        )
        return self._parse_component(refreshed)

    def move_via(
        self,
        primitive_id: str,
        *,
        x: float | None = None,
        y: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
    ) -> LivePcbVia:
        """Move a PCB via and return its refreshed DTO."""
        _, refreshed = self._move_raw(
            primitive_id,
            x=x,
            y=y,
            dx=dx,
            dy=dy,
            primitive_type="via",
        )
        return self._parse_via(refreshed)

    def move_pad(
        self,
        primitive_id: str,
        *,
        x: float | None = None,
        y: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
        rotation: float | None = None,
        layer: int | PCB_LayerId | None = None,
    ) -> LivePcbPad:
        """Move or rotate a standalone PCB pad and return its refreshed DTO."""
        _, refreshed = self._move_raw(
            primitive_id,
            x=x,
            y=y,
            dx=dx,
            dy=dy,
            rotation=rotation,
            layer=layer,
            primitive_type="pad",
        )
        return self._parse_pad(refreshed)

    def move_text(
        self,
        primitive_id: str,
        *,
        x: float | None = None,
        y: float | None = None,
        dx: float | None = None,
        dy: float | None = None,
        rotation: float | None = None,
        layer: int | PCB_LayerId | None = None,
    ) -> LivePcbText:
        """Move or rotate a PCB text primitive and return its refreshed DTO."""
        _, refreshed = self._move_raw(
            primitive_id,
            x=x,
            y=y,
            dx=dx,
            dy=dy,
            rotation=rotation,
            layer=layer,
            primitive_type="string",
        )
        return self._parse_text(refreshed)

    def move_track(
        self,
        primitive_id: str,
        *,
        start: Point2D | tuple[float, float] | None = None,
        end: Point2D | tuple[float, float] | None = None,
        dx: float | None = None,
        dy: float | None = None,
    ) -> LivePcbTrack:
        """Move endpoints or translate a PCB track and return its refreshed DTO."""
        clean_id = require_non_empty_str(primitive_id, "primitive_id")
        if start is None and end is None and dx is None and dy is None:
            raise ValidationError("At least one of start, end, dx, dy must be provided")
        current = self._invoke("pcb_PrimitiveLine.get", clean_id)
        if not isinstance(current, dict):
            raise NotFoundError(
                f"PCB track primitive {clean_id!r} not found",
                details={"primitive_id": clean_id},
            )
        cdx = self._to_canvas(dx, "dx") if dx is not None else 0.0
        cdy = self._to_canvas(dy, "dy") if dy is not None else 0.0
        patch: dict[str, Any] = {}
        if start is not None:
            p_start = _coerce_point(start)
            patch["startX"] = self._to_canvas(p_start.x, "start.x")
            patch["startY"] = self._to_canvas(p_start.y, "start.y")
        elif dx is not None or dy is not None:
            patch["startX"] = float(current.get("startX", 0.0)) + cdx
            patch["startY"] = float(current.get("startY", 0.0)) + cdy

        if end is not None:
            p_end = _coerce_point(end)
            patch["endX"] = self._to_canvas(p_end.x, "end.x")
            patch["endY"] = self._to_canvas(p_end.y, "end.y")
        elif dx is not None or dy is not None:
            patch["endX"] = float(current.get("endX", 0.0)) + cdx
            patch["endY"] = float(current.get("endY", 0.0)) + cdy

        self._invoke("pcb_PrimitiveLine.modify", clean_id, patch)
        refreshed = self._invoke("pcb_PrimitiveLine.get", clean_id)
        if not isinstance(refreshed, dict):
            raise BridgeError(
                f"Failed to re-read PCB track {clean_id!r} after modify",
                details={"primitive_id": clean_id},
            )
        return self._parse_track(refreshed)

    def delete_primitives(
        self,
        primitive_ids: str | Sequence[str],
        *,
        primitive_type: str,
    ) -> bool:
        """Delete one or more PCB primitives of a given primitive_type."""
        ids = _normalize_id_list(primitive_ids)
        key = require_non_empty_str(primitive_type, "primitive_type").strip().lower()
        if key not in _PRIMITIVE_TYPE_TO_API:
            raise ValidationError(
                f"Unsupported PCB primitive_type {primitive_type!r}",
                details={"primitive_type": primitive_type},
            )
        _, api_cls = _PRIMITIVE_TYPE_TO_API[key]
        return bool(self._invoke(f"{api_cls}.delete", ids))

    # ------------------------------------------------------------------
    # Layer Switching & Stackup
    # ------------------------------------------------------------------

    def get_layers(
        self,
        *,
        copper_only: bool = False,
        enabled_only: bool = True,
    ) -> list[LiveLayerInfo]:
        """List PCB layers from ``pcb_Layer.getAllLayers``."""
        raw_list = self._invoke("pcb_Layer.getAllLayers")
        if not isinstance(raw_list, list):
            return []
        layers: list[LiveLayerInfo] = []
        for item in raw_list:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            info = self._parse_layer(item)
            if enabled_only and info.layer_status == 0:
                continue
            if copper_only and info.type != "SIGNAL" and info.id not in _COPPER_LAYER_IDS:
                continue
            layers.append(info)
        return layers

    def get_current_layer(self) -> LiveLayerInfo | None:
        """Return the currently active PCB layer descriptor."""
        raw = self._invoke("pcb_Layer.getCurrentLayer")
        if not isinstance(raw, dict) or raw.get("id") is None:
            return None
        return self._parse_layer(raw)

    def select_layer(self, layer: int | PCB_LayerId) -> bool:
        """Switch the active PCB working layer."""
        lid = _coerce_layer_id(layer)
        return bool(self._invoke("pcb_Layer.selectLayer", lid))

    def set_layer_visible(
        self,
        layer: int | PCB_LayerId,
        *,
        visible: bool = True,
        solo: bool = False,
    ) -> bool:
        """Show or hide a PCB layer (optionally soloing/unsoloing other layers)."""
        lid = _coerce_layer_id(layer)
        if visible:
            return bool(self._invoke("pcb_Layer.setLayerVisible", lid, bool(solo)))
        return bool(self._invoke("pcb_Layer.setLayerInvisible", lid, bool(solo)))

    def set_copper_layers(self, count: int) -> bool:
        """Update the PCB copper layer count (even integer in 2..32)."""
        valid_count = _validate_live_copper_count(count)
        return bool(self._invoke("pcb_Layer.setTheNumberOfCopperLayers", valid_count))

    # ------------------------------------------------------------------
    # Selection & Highlight
    # ------------------------------------------------------------------

    def get_selected(self) -> list[LiveSelectedPrimitive]:
        """Return currently selected PCB primitives."""
        raw_list = self._invoke("pcb_SelectControl.getAllSelectedPrimitives")
        if not isinstance(raw_list, list):
            return []
        selected: list[LiveSelectedPrimitive] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            raw_layer = item.get("layer")
            selected.append(
                LiveSelectedPrimitive(
                    primitive_id=str(item.get("primitiveId") or ""),
                    primitive_type=str(item.get("primitiveType") or "Unknown"),
                    layer=int(raw_layer) if raw_layer is not None else None,
                    raw=item,
                )
            )
        return selected

    def get_selected_ids(self) -> list[str]:
        """Return primitive IDs of currently selected PCB primitives."""
        raw_list = self._invoke("pcb_SelectControl.getAllSelectedPrimitives_PrimitiveId")
        if not isinstance(raw_list, list):
            return []
        return [str(item) for item in raw_list]

    def select(self, primitive_ids: str | Sequence[str]) -> bool:
        """Select one or more PCB primitives by ID."""
        ids = _normalize_id_list(primitive_ids)
        return bool(self._invoke("pcb_SelectControl.doSelectPrimitives", ids))

    def clear_selection(self) -> bool:
        """Clear the current PCB selection."""
        return bool(self._invoke("pcb_SelectControl.clearSelected"))

    def select_net(self, net_name: str) -> bool:
        """Select all PCB primitives belonging to ``net_name``."""
        clean_net = require_non_empty_str(net_name, "net_name")
        return bool(self._invoke("pcb_Net.selectNet", clean_net))

    def unselect_net(self, net_name: str) -> bool:
        """Unselect all PCB primitives belonging to ``net_name``."""
        clean_net = require_non_empty_str(net_name, "net_name")
        return bool(self._invoke("pcb_Net.unselectNet", clean_net))

    def unselect_all_nets(self) -> bool:
        """Unselect all selected PCB nets."""
        return bool(self._invoke("pcb_Net.unselectAllNets"))

    def highlight_net(self, net_name: str) -> bool:
        """Highlight ``net_name`` on the PCB canvas."""
        clean_net = require_non_empty_str(net_name, "net_name")
        return bool(self._invoke("pcb_Net.highlightNet", clean_net))

    def unhighlight_net(self, net_name: str) -> bool:
        """Remove canvas highlight from ``net_name``."""
        clean_net = require_non_empty_str(net_name, "net_name")
        return bool(self._invoke("pcb_Net.unhighlightNet", clean_net))

    def unhighlight_all_nets(self) -> bool:
        """Clear all highlighted PCB nets."""
        return bool(self._invoke("pcb_Net.unhighlightAllNets"))

    def cross_probe(
        self,
        components: Sequence[str] | None = None,
        pins: Sequence[str] | None = None,
        nets: Sequence[str] | None = None,
        *,
        highlight: bool = True,
        select: bool = True,
    ) -> bool:
        """Cross-probe components, pins ('U1_1'), and/or nets on the PCB canvas."""
        return bool(
            self._invoke(
                "pcb_SelectControl.doCrossProbeSelect",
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
        """Run PCB DRC in verbose mode, flattening grouped trees into ``LiveDrcReport``."""
        raw_groups = self._invoke("pcb_Drc.check", True, bool(show_ui), True)
        groups = raw_groups if isinstance(raw_groups, list) else []
        violations = _flatten_pcb_drc_entries(groups)
        error_count = sum(1 for v in violations if v.severity == "ERROR")
        warning_count = sum(1 for v in violations if v.severity == "WARNING")
        passed = error_count == 0 if not strict else (error_count == 0)
        strict_passed = error_count == 0 and warning_count == 0
        report = LiveDrcReport(
            domain="pcb",
            passed=passed,
            strict_passed=strict_passed,
            error_count=error_count,
            warning_count=warning_count,
            violations=violations,
            raw_groups=list(groups),
        )
        if raise_on_error and error_count > 0:
            raise RuleCheckError(
                f"PCB DRC failed with {error_count} error(s) and {warning_count} warning(s)",
                details={
                    "domain": "pcb",
                    "error_count": error_count,
                    "warning_count": warning_count,
                },
            )
        return report

    def export_gerber(
        self,
        output_path: Path | str | None = None,
        *,
        file_name: str = "Gerber",
        color_silkscreen: bool = False,
        unit: Literal["mm", "inch"] = "mm",
    ) -> LiveExportFile:
        """Export Gerber fabrication ZIP via ``pcb_ManufactureData.getGerberFile``."""
        if unit not in ("mm", "inch"):
            raise ValidationError(
                f"Unsupported Gerber unit {unit!r}; expected 'mm' or 'inch'",
                details={"unit": unit},
            )
        clean_name = require_non_empty_str(file_name, "file_name")
        return self._export(
            "pcb_ManufactureData.getGerberFile",
            [clean_name, bool(color_silkscreen), unit],
            output_path,
            default_name=f"{clean_name}.zip",
            default_mime="application/zip",
        )

    def export_bom(
        self,
        output_path: Path | str | None = None,
        *,
        file_name: str = "BOM",
        file_type: Literal["xlsx", "csv"] = "xlsx",
    ) -> LiveExportFile:
        """Export PCB BOM via ``pcb_ManufactureData.getBomFile``."""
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
            "pcb_ManufactureData.getBomFile",
            [clean_name, file_type],
            output_path,
            default_name=f"{clean_name}.{file_type}",
            default_mime=default_mime,
        )

    def export_pick_and_place(
        self,
        output_path: Path | str | None = None,
        *,
        file_name: str = "PickAndPlace",
        file_type: Literal["xlsx", "csv"] = "xlsx",
        unit: Literal["mm", "mil"] = "mm",
    ) -> LiveExportFile:
        """Export PCB PickAndPlace CPL file via ``pcb_ManufactureData.getPickAndPlaceFile``."""
        if file_type not in ("xlsx", "csv"):
            raise ValidationError(
                f"Unsupported PickAndPlace file_type {file_type!r}; expected 'xlsx' or 'csv'",
                details={"file_type": file_type},
            )
        if unit not in ("mm", "mil"):
            raise ValidationError(
                f"Unsupported PickAndPlace unit {unit!r}; expected 'mm' or 'mil'",
                details={"unit": unit},
            )
        clean_name = require_non_empty_str(file_name, "file_name")
        default_mime = (
            "text/csv"
            if file_type == "csv"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        return self._export(
            "pcb_ManufactureData.getPickAndPlaceFile",
            [clean_name, file_type, unit],
            output_path,
            default_name=f"{clean_name}.{file_type}",
            default_mime=default_mime,
        )

    def export_pdf(
        self,
        output_path: Path | str | None = None,
        *,
        file_name: str = "PCB_Doc",
        output_method: Literal["paged", "separated", "merged"] = "paged",
    ) -> LiveExportFile:
        """Export PCB PDF (or ZIP of layer PDFs) via ``pcb_ManufactureData.getPdfFile``."""
        if output_method not in ("paged", "separated", "merged"):
            raise ValidationError(
                f"Unsupported PDF output_method {output_method!r}; "
                "expected 'paged', 'separated', or 'merged'",
                details={"output_method": output_method},
            )
        clean_name = require_non_empty_str(file_name, "file_name")
        default_ext = "pdf" if output_method == "paged" else "zip"
        default_mime = "application/pdf" if output_method == "paged" else "application/zip"
        return self._export(
            "pcb_ManufactureData.getPdfFile",
            [clean_name, output_method],
            output_path,
            default_name=f"{clean_name}.{default_ext}",
            default_mime=default_mime,
        )

    def export_ipc_netlist(
        self,
        output_path: Path | str | None = None,
        *,
        file_name: str = "IPC_D356A",
    ) -> LiveExportFile:
        """Export IPC-D-356A test netlist via ``pcb_ManufactureData.getIpcD356AFile``."""
        clean_name = require_non_empty_str(file_name, "file_name")
        return self._export(
            "pcb_ManufactureData.getIpcD356AFile",
            [clean_name],
            output_path,
            default_name=f"{clean_name}.ipc",
            default_mime="text/plain",
        )

    def export_dxf(
        self,
        output_path: Path | str | None = None,
        *,
        file_name: str = "Board.dxf",
    ) -> LiveExportFile:
        """Export PCB DXF via ``pcb_ManufactureData.getDxfFile``."""
        clean_name = require_non_empty_str(file_name, "file_name")
        return self._export(
            "pcb_ManufactureData.getDxfFile",
            [clean_name],
            output_path,
            default_name=clean_name if clean_name.lower().endswith(".dxf") else f"{clean_name}.dxf",
            default_mime="application/dxf",
        )

    def export_step(
        self,
        output_path: Path | str | None = None,
        *,
        file_name: str = "Board_3D",
    ) -> LiveExportFile:
        """Export 3D STEP model via ``pcb_ManufactureData.get3DFile``."""
        clean_name = require_non_empty_str(file_name, "file_name")
        return self._export(
            "pcb_ManufactureData.get3DFile",
            [clean_name, "step"],
            output_path,
            default_name=f"{clean_name}.step",
            default_mime="application/step",
        )

    def navigate_to(self, x: float, y: float) -> bool:
        """Center the PCB canvas viewport on (x, y)."""
        cx = self._to_canvas(x, "x")
        cy = self._to_canvas(y, "y")
        return bool(self._invoke("pcb_Document.navigateToCoordinates", cx, cy))

    def save(self) -> bool:
        """Save the currently active PCB document."""
        return bool(self._invoke("pcb_Document.save"))
