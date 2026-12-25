"""Online unauthenticated LCSC / EasyEDA catalog, pricing, symbol, and footprint client."""

from __future__ import annotations

import hashlib
import http.client
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import Field, field_validator

from jlceda.core.errors import NotFoundError, OnlineFetchError, ValidationError
from jlceda.core.geometry import BBox
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import (
    require_non_empty_str,
    require_non_negative,
    require_positive,
    require_uuid,
)
from jlceda.lib.lcsc_pricing import LcscPartQuote, LcscPriceTier
from jlceda.lib.models import (
    LIB_Classification,
    LIB_Device,
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_Symbol,
    LIB_SymbolPin,
    PadShape,
    PadType,
    PinElectricalType,
)

_LCSC_PART_RE = re.compile(r"^C[0-9]{1,12}$")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SAFE_UUID_CHAR_RE = re.compile(r"[^A-Za-z0-9_-]+")
_MAX_HTTP_BYTES = 16 * 1024 * 1024
_MIL10_TO_MM = 0.254
_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
_VIRTUAL_SYMBOL_TYPES = frozenset({18, 19, 20, 21, 22, 25, 31})
_ATTRIBUTION = "嘉立创EDA/EasyEDA官方库 (https://lceda.cn/ , https://easyeda.com)"

_WMSC_DETAIL_URL = "https://wmsc.lcsc.com/ftps/wm/product/detail?productCode={code}"
_EASYEDA_COMPONENT_URL = "https://easyeda.com/api/products/{code}/components?version=6.5.51"
_PRO_LCEDA_SEARCH_URL = "https://pro.lceda.cn/api/v2/eda/product/search"


def normalize_lcsc_part(lcsc_part: str) -> str:
    """Normalize and strictly validate an LCSC part code (`C` + 1..12 digits)."""
    if not isinstance(lcsc_part, str):
        raise ValidationError(
            "lcsc_part must be a string",
            code="INVALID_LCSC_PART",
            details={"lcsc_part": repr(lcsc_part)},
        )
    cleaned = lcsc_part.strip().upper()
    if not cleaned or not _LCSC_PART_RE.fullmatch(cleaned):
        raise ValidationError(
            f"Invalid LCSC part code {lcsc_part!r}; expected format 'C<digits>'",
            code="INVALID_LCSC_PART",
            details={"lcsc_part": lcsc_part},
        )
    return cleaned


def sanitize_uuid(raw: str) -> str:
    """Return a deterministic identifier guaranteed to satisfy `require_uuid()`."""
    text = str(raw or "").strip()
    cleaned = _SAFE_UUID_CHAR_RE.sub("_", text).strip("_")
    if not cleaned:
        cleaned = hashlib.sha1(text.encode("utf-8")).hexdigest()[:24]
    if len(cleaned) > 128:
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
        cleaned = f"{cleaned[:111]}_{digest}"
    return require_uuid(cleaned)


def _clean_asset_name(raw: str, fallback: str = "") -> str:
    text = _SAFE_NAME_RE.sub("_", str(raw or "").strip()).strip("_.")
    if len(text) > 64:
        text = text[:64].rstrip("_.")
    return text or fallback


def _require_strict_int(value: Any, name: str, minimum: int, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"{name} must be an integer, got {type(value).__name__}",
            details={"field": name, "value": repr(value)},
        )
    if value < minimum:
        raise ValidationError(
            f"{name} must be >= {minimum}, got {value}",
            details={"field": name, "value": value, "minimum": minimum},
        )
    if maximum is not None and value > maximum:
        raise ValidationError(
            f"{name} must be <= {maximum}, got {value}",
            details={"field": name, "value": value, "maximum": maximum},
        )
    return int(value)


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return default
    return default


def _to_mm_x(raw_x: float, ox: float) -> float:
    return round((raw_x - ox) * _MIL10_TO_MM, 4)


def _to_mm_y(raw_y: float, oy: float) -> float:
    return round(-(raw_y - oy) * _MIL10_TO_MM, 4)


def _to_mm_len(raw_val: float) -> float:
    return round(abs(raw_val) * _MIL10_TO_MM, 4)


def _rot_ccw(raw_rot: float) -> float:
    if not math.isfinite(raw_rot):
        return 0.0
    angle = (-raw_rot) % 360.0
    return 0.0 if abs(angle) < 1e-9 or abs(angle - 360.0) < 1e-9 else round(angle, 4)


class HttpResponse(JlcBaseModel):
    """HTTP response envelope returned by `HttpTransportFn`."""

    status: int
    headers: dict[str, str] = Field(default_factory=dict)
    body: bytes = b""

    @field_validator("status", mode="before")
    @classmethod
    def _validate_status(cls, value: Any) -> int:
        return _require_strict_int(value, "status", 100, 599)

    @field_validator("headers", mode="before")
    @classmethod
    def _validate_headers(cls, value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValidationError("headers must be a mapping")
        return {str(k).lower(): str(v) for k, v in value.items()}


HttpTransportFn = Callable[[str, str, Mapping[str, str], bytes | None, float], HttpResponse]


def _read_bounded_stream(stream: Any, url: str) -> bytes:
    data = stream.read(_MAX_HTTP_BYTES + 1)
    if len(data) > _MAX_HTTP_BYTES:
        raise OnlineFetchError(
            f"HTTP response from {url} exceeded {_MAX_HTTP_BYTES} byte limit",
            code="MALFORMED_PAYLOAD",
            details={"url": url, "max_bytes": _MAX_HTTP_BYTES},
        )
    return bytes(data)


def default_http_request(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout: float,
) -> HttpResponse:
    """Perform a bounded stdlib HTTP request using `urllib.request`."""
    if os.environ.get("JLCEDA_LCSC_OFFLINE") == "1":
        raise OnlineFetchError(
            "Offline mode enforced by JLCEDA_LCSC_OFFLINE=1",
            code="NETWORK_ERROR",
            details={"url": url},
        )

    req = urllib.request.Request(
        url,
        data=body,
        headers=dict(headers),
        method=method.upper(),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = _read_bounded_stream(resp, url)
            resp_headers = (
                {str(k).lower(): str(v) for k, v in resp.headers.items()}
                if resp.headers is not None
                else {}
            )
            return HttpResponse(status=int(resp.status), headers=resp_headers, body=raw_bytes)
    except urllib.error.HTTPError as exc:
        try:
            err_bytes = _read_bounded_stream(exc, url)
        except OnlineFetchError:
            err_bytes = b""
        resp_headers = (
            {str(k).lower(): str(v) for k, v in exc.headers.items()}
            if exc.headers is not None
            else {}
        )
        return HttpResponse(status=int(exc.code), headers=resp_headers, body=err_bytes)
    except TimeoutError as exc:
        raise OnlineFetchError(
            f"Request timed out after {timeout}s for {url}",
            code="NETWORK_TIMEOUT",
            details={"url": url, "timeout": timeout},
        ) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise OnlineFetchError(
                f"Request timed out after {timeout}s for {url}",
                code="NETWORK_TIMEOUT",
                details={"url": url, "timeout": timeout},
            ) from exc
        raise OnlineFetchError(
            f"Network error requesting {url}: {exc.reason}",
            code="NETWORK_ERROR",
            details={"url": url, "reason": str(exc.reason)},
        ) from exc
    except (http.client.HTTPException, OSError) as exc:
        raise OnlineFetchError(
            f"HTTP connection error requesting {url}: {exc}",
            code="NETWORK_ERROR",
            details={"url": url, "error": str(exc)},
        ) from exc


class LcscSearchHit(JlcBaseModel):
    """Single part search result returned from online LCSC/EasyEDA search."""

    lcsc_part: str
    mpn: str = ""
    manufacturer: str = ""
    description: str = ""
    package: str = ""
    category: str = ""
    stock: int = 0
    price_cny: float | None = None
    jlcpcb_part_class: str = ""
    datasheet_url: str = ""
    has_device: bool = False

    @field_validator("lcsc_part")
    @classmethod
    def _validate_lcsc_part(cls, value: str) -> str:
        return normalize_lcsc_part(value)

    @field_validator("stock", mode="before")
    @classmethod
    def _validate_stock(cls, value: Any) -> int:
        return _require_strict_int(value, "stock", 0)

    @field_validator("price_cny", mode="before")
    @classmethod
    def _validate_price_cny(cls, value: Any) -> float | None:
        if value is None:
            return None
        return require_non_negative(value, "price_cny")


class LcscComponentBundle(JlcBaseModel):
    """Resolved online component containing symbol, optional footprint, device, and quote."""

    lcsc_part: str
    title: str = ""
    mpn: str = ""
    manufacturer: str = ""
    description: str = ""
    package: str = ""
    classification: LIB_Classification = LIB_Classification.OTHER
    jlcpcb_part_class: str = ""
    datasheet_url: str = ""
    product_url: str = ""
    uuid_3d: str | None = None
    symbol: LIB_Symbol
    footprint: LIB_Footprint | None = None
    device: LIB_Device
    quote: LcscPartQuote | None = None
    warnings: list[str] = Field(default_factory=list)
    source: str = "easyeda_online"

    @field_validator("lcsc_part")
    @classmethod
    def _validate_lcsc_part(cls, value: str) -> str:
        return normalize_lcsc_part(value)


def _parse_svg_pin_length(path_section: str) -> float:
    """Extract EasyEDA Std pin length in mm from an SVG path string (e.g., 'M 380 290 h 10')."""
    path_str = path_section.split("~", 1)[0].strip()
    if not path_str:
        return 2.54
    match_hv = re.search(r"\b([hvHV])\s*([+-]?\d+(?:\.\d+)?)", path_str)
    if match_hv:
        delta = abs(_safe_float(match_hv.group(2), 0.0))
        if delta > 0.0:
            return round(delta * _MIL10_TO_MM, 4)
    match_ml = re.search(
        r"[Mm]\s*([+-]?\d+(?:\.\d+)?)[,\s]+([+-]?\d+(?:\.\d+)?)\s*[Ll]\s*([+-]?\d+(?:\.\d+)?)[,\s]+([+-]?\d+(?:\.\d+)?)",
        path_str,
    )
    if match_ml:
        x1 = _safe_float(match_ml.group(1), 0.0)
        y1 = _safe_float(match_ml.group(2), 0.0)
        x2 = _safe_float(match_ml.group(3), 0.0)
        y2 = _safe_float(match_ml.group(4), 0.0)
        dist = math.hypot(x2 - x1, y2 - y1)
        if dist > 0.0:
            return round(dist * _MIL10_TO_MM, 4)
    return 2.54


def _map_easyeda_pin_elec(c_elec: str, prefix: str) -> PinElectricalType:
    code = str(c_elec or "").strip()
    if code == "0":
        return PinElectricalType.PASSIVE
    if code == "1":
        if prefix.upper() in {"R", "C", "L", "FB", "RN"}:
            return PinElectricalType.PASSIVE
        return PinElectricalType.INPUT
    if code == "2":
        return PinElectricalType.OUTPUT
    if code == "3":
        return PinElectricalType.BIDIRECTIONAL
    if code == "4":
        return PinElectricalType.POWER_IN
    return PinElectricalType.PASSIVE


def _parse_point_pairs(raw_points: str, ox: float, oy: float) -> list[list[float]]:
    tokens = [tok for tok in re.split(r"[\s,]+", str(raw_points or "").strip()) if tok]
    coords: list[float] = []
    for tok in tokens:
        try:
            num = float(tok)
        except ValueError:
            continue
        if math.isfinite(num):
            coords.append(num)
    pts: list[list[float]] = []
    for idx in range(0, len(coords) - 1, 2):
        pts.append([_to_mm_x(coords[idx], ox), _to_mm_y(coords[idx + 1], oy)])
    return pts


def _parse_svg_arc_endpoints(
    path_str: str, ox: float, oy: float
) -> tuple[list[float], list[float], list[float], float] | None:
    match = re.search(
        r"[Mm]\s*([+-]?\d+(?:\.\d+)?)[,\s]+([+-]?\d+(?:\.\d+)?)\s*"
        r"[Aa]\s*([+-]?\d+(?:\.\d+)?)[,\s]+([+-]?\d+(?:\.\d+)?)[,\s]+"
        r"([+-]?\d+(?:\.\d+)?)[,\s]+([01])[,\s]+([01])[,\s]+"
        r"([+-]?\d+(?:\.\d+)?)[,\s]+([+-]?\d+(?:\.\d+)?)",
        str(path_str or ""),
    )
    if not match:
        return None
    sx = _to_mm_x(float(match.group(1)), ox)
    sy = _to_mm_y(float(match.group(2)), oy)
    rx = _to_mm_len(float(match.group(3)))
    ry = _to_mm_len(float(match.group(4)))
    large_arc = int(match.group(6))
    sweep = int(match.group(7))
    ex = _to_mm_x(float(match.group(8)), ox)
    ey = _to_mm_y(float(match.group(9)), oy)

    mid_x = round(0.5 * (sx + ex), 4)
    mid_y = round(0.5 * (sy + ey), 4)
    dx = ex - sx
    dy = ey - sy
    chord = math.hypot(dx, dy)
    r_avg = max(0.5 * (rx + ry), chord * 0.5, 1e-4)
    if chord > 1e-6:
        nx = -dy / chord
        ny = dx / chord
        sagitta = r_avg - math.sqrt(max(0.0, r_avg * r_avg - (chord * 0.5) ** 2))
        sign = 1.0 if sweep == 0 else -1.0
        if large_arc:
            sagitta = r_avg + math.sqrt(max(0.0, r_avg * r_avg - (chord * 0.5) ** 2))
        refer_x = round(mid_x + sign * sagitta * nx, 4)
        refer_y = round(mid_y + sign * sagitta * ny, 4)
    else:
        refer_x = round(sx + r_avg, 4)
        refer_y = sy

    angle = 180.0 if large_arc else 90.0
    if sweep == 1:
        angle = -angle
    return ([sx, sy], [refer_x, refer_y], [ex, ey], angle)


def parse_easyeda_symbol(
    data_str: Mapping[str, Any],
    *,
    lcsc_part: str,
    title: str = "",
    manufacturer: str = "",
    package: str = "",
    symbol_uuid: str | None = None,
    warnings: list[str] | None = None,
) -> LIB_Symbol:
    """Parse EasyEDA Std schematic symbol `dataStr` into `LIB_Symbol` (mm, Y-up)."""
    if not isinstance(data_str, Mapping):
        raise OnlineFetchError(
            "Symbol dataStr must be a JSON object",
            code="MALFORMED_PAYLOAD",
            details={"lcsc_part": lcsc_part},
        )
    code = normalize_lcsc_part(lcsc_part)
    warn_list = warnings if warnings is not None else []

    head = data_str.get("head")
    if not isinstance(head, Mapping):
        head = {}
    ox = _safe_float(head.get("x"), 0.0)
    oy = _safe_float(head.get("y"), 0.0)
    c_para = head.get("c_para")
    if not isinstance(c_para, Mapping):
        c_para = {}

    raw_prefix = str(c_para.get("pre") or "U?").replace("?", "").strip()
    designator_prefix = raw_prefix or "U"
    raw_name = str(title or c_para.get("name") or c_para.get("Manufacturer Part") or code).strip()
    clean_title = _clean_asset_name(raw_name, fallback="")
    sym_name = f"SYM_{code}_{clean_title}" if clean_title and clean_title != code else f"SYM_{code}"
    uid = require_uuid(symbol_uuid) if symbol_uuid is not None else sanitize_uuid(f"lcsc_{code}_sym")

    pins: list[LIB_SymbolPin] = []
    graphics: list[dict[str, Any]] = []
    seen_pin_numbers: set[str] = set()
    pin_number_counts: dict[str, int] = {}

    shapes = data_str.get("shape")
    if isinstance(shapes, list):
        for idx, entry in enumerate(shapes):
            if not isinstance(entry, str) or not entry.strip():
                continue
            if entry.startswith("P~"):
                sections = entry.split("^^")
                head_fields = sections[0].split("~")
                c_elec = head_fields[2] if len(head_fields) > 2 else "0"
                spice_pin = head_fields[3].strip() if len(head_fields) > 3 else ""
                px = _to_mm_x(_safe_float(head_fields[4] if len(head_fields) > 4 else 0.0, 0.0), ox)
                py = _to_mm_y(_safe_float(head_fields[5] if len(head_fields) > 5 else 0.0, 0.0), oy)
                prot = _rot_ccw(_safe_float(head_fields[6] if len(head_fields) > 6 else 0.0, 0.0))

                pin_len = _parse_svg_pin_length(sections[2]) if len(sections) > 2 else 2.54
                name_fields = sections[3].split("~") if len(sections) > 3 else []
                num_fields = sections[4].split("~") if len(sections) > 4 else []

                raw_pin_num = (num_fields[4].strip() if len(num_fields) > 4 else "") or spice_pin or f"P{idx + 1}"
                raw_pin_name = (name_fields[4].strip() if len(name_fields) > 4 else "") or raw_pin_num

                pin_num = raw_pin_num
                if pin_num in seen_pin_numbers:
                    count = pin_number_counts.get(raw_pin_num, 1) + 1
                    candidate = f"{raw_pin_num}__{count}"
                    while candidate in seen_pin_numbers:
                        count += 1
                        candidate = f"{raw_pin_num}__{count}"
                    pin_number_counts[raw_pin_num] = count
                    warn_list.append(
                        f"Duplicate symbol pin number {raw_pin_num!r} disambiguated to {candidate!r}"
                    )
                    pin_num = candidate
                else:
                    pin_number_counts[raw_pin_num] = 1
                seen_pin_numbers.add(pin_num)

                pins.append(
                    LIB_SymbolPin(
                        pin_number=pin_num,
                        pin_name=raw_pin_name,
                        electrical_type=_map_easyeda_pin_elec(c_elec, designator_prefix),
                        x=px,
                        y=py,
                        rotation=prot,
                        length=pin_len,
                    )
                )
                continue

            fields = entry.split("~")
            shape_tag = fields[0].strip()
            if shape_tag == "R" and len(fields) >= 7:
                rx0 = _safe_float(fields[1], 0.0)
                ry0 = _safe_float(fields[2], 0.0)
                r_rx = _to_mm_len(_safe_float(fields[3], 0.0))
                r_ry = _to_mm_len(_safe_float(fields[4], 0.0))
                rw = _safe_float(fields[5], 0.0)
                rh = _safe_float(fields[6], 0.0)
                x1 = _to_mm_x(rx0, ox)
                y1 = _to_mm_y(ry0, oy)
                x2 = _to_mm_x(rx0 + rw, ox)
                y2 = _to_mm_y(ry0 + rh, oy)
                graphics.append(
                    {
                        "type": "rect",
                        "x1": min(x1, x2),
                        "y1": min(y1, y2),
                        "x2": max(x1, x2),
                        "y2": max(y1, y2),
                        "rx": r_rx,
                        "ry": r_ry,
                        "rotation": 0.0,
                    }
                )
            elif shape_tag == "E" and len(fields) >= 5:
                cx = _to_mm_x(_safe_float(fields[1], 0.0), ox)
                cy = _to_mm_y(_safe_float(fields[2], 0.0), oy)
                rx_mm = _to_mm_len(_safe_float(fields[3], 0.0))
                ry_mm = _to_mm_len(_safe_float(fields[4], 0.0))
                r_avg = round(0.5 * (rx_mm + ry_mm), 4)
                if r_avg > 0.0:
                    graphics.append({"type": "circle", "cx": cx, "cy": cy, "r": r_avg})
            elif shape_tag in ("PL", "PG") and len(fields) >= 2:
                pts = _parse_point_pairs(fields[1], ox, oy)
                if len(pts) >= 2:
                    graphics.append(
                        {"type": "poly", "points": pts, "closed": shape_tag == "PG"}
                    )
            elif shape_tag == "A" and len(fields) >= 2:
                arc = _parse_svg_arc_endpoints(fields[1], ox, oy)
                if arc is not None:
                    start, refer, end, _angle = arc
                    graphics.append(
                        {"type": "arc", "start": start, "refer": refer, "end": end}
                    )
            elif shape_tag == "T" and len(fields) >= 13:
                txt = str(fields[12] or "").strip()
                if txt:
                    graphics.append(
                        {
                            "type": "text",
                            "x": _to_mm_x(_safe_float(fields[2], 0.0), ox),
                            "y": _to_mm_y(_safe_float(fields[3], 0.0), oy),
                            "rotation": _rot_ccw(_safe_float(fields[4], 0.0)),
                            "text": txt,
                        }
                    )

    mpn_val = str(c_para.get("Manufacturer Part") or title or "").strip()
    mfg_val = str(manufacturer or c_para.get("Manufacturer") or "").strip()
    pkg_val = str(package or c_para.get("package") or "").strip()

    properties: dict[str, str] = {
        "lcsc_part": code,
        "source": "easyeda_online",
        "attribution": _ATTRIBUTION,
    }
    if mpn_val:
        properties["mpn"] = mpn_val
    if mfg_val:
        properties["manufacturer"] = mfg_val
    if pkg_val:
        properties["package"] = pkg_val

    return LIB_Symbol(
        uuid=uid,
        name=sym_name,
        designator_prefix=designator_prefix,
        pins=pins,
        graphics=graphics,
        properties=properties,
    )


def _map_footprint_layer(raw_layer: str) -> int:
    val = _safe_int(raw_layer, 1)
    if val == 11:
        return 12
    if val in (1, 2, 3, 4, 12):
        return val
    return 1


def _sample_circle_poly(cx: float, cy: float, r: float, segments: int = 16) -> list[list[float]]:
    pts: list[list[float]] = []
    for i in range(segments + 1):
        theta = (2.0 * math.pi * i) / segments
        pts.append([round(cx + r * math.cos(theta), 4), round(cy + r * math.sin(theta), 4)])
    return pts


def parse_easyeda_footprint(
    data_str: Mapping[str, Any],
    *,
    lcsc_part: str,
    title: str = "",
    footprint_uuid: str | None = None,
    uuid_3d: str | None = None,
    warnings: list[str] | None = None,
) -> LIB_Footprint:
    """Parse EasyEDA Std PCB footprint `dataStr` into `LIB_Footprint` (mm, Y-up)."""
    if not isinstance(data_str, Mapping):
        raise OnlineFetchError(
            "Footprint dataStr must be a JSON object",
            code="MALFORMED_PAYLOAD",
            details={"lcsc_part": lcsc_part},
        )
    code = normalize_lcsc_part(lcsc_part)
    warn_list = warnings if warnings is not None else []

    head = data_str.get("head")
    if not isinstance(head, Mapping):
        head = {}
    ox = _safe_float(head.get("x"), 0.0)
    oy = _safe_float(head.get("y"), 0.0)
    c_para = head.get("c_para")
    if not isinstance(c_para, Mapping):
        c_para = {}

    raw_step = uuid_3d or head.get("uuid_3d") or c_para.get("3DModel")
    step_model = str(raw_step).strip() if raw_step is not None and str(raw_step).strip() else None

    raw_title = str(title or c_para.get("package") or "").strip()
    clean_title = _clean_asset_name(raw_title, fallback="")
    fp_name = f"{clean_title}_{code}" if clean_title else f"FP_{code}"
    uid = require_uuid(footprint_uuid) if footprint_uuid is not None else sanitize_uuid(f"lcsc_{code}_fp")

    pads: list[LIB_FootprintPad] = []
    silkscreen: list[dict[str, Any]] = []
    seen_pad_numbers: set[str] = set()
    pad_number_counts: dict[str, int] = {}
    mech_idx = 1
    mh_idx = 1

    bbox_xs: list[float] = []
    bbox_ys: list[float] = []

    def _unique_pad_number(raw_num: str) -> str:
        nonlocal mech_idx
        base = raw_num.strip()
        if not base:
            base = f"M{mech_idx}"
            mech_idx += 1
        if base not in seen_pad_numbers:
            seen_pad_numbers.add(base)
            pad_number_counts[base] = 1
            return base
        count = pad_number_counts.get(base, 1) + 1
        candidate = f"{base}__{count}"
        while candidate in seen_pad_numbers:
            count += 1
            candidate = f"{base}__{count}"
        pad_number_counts[base] = count
        seen_pad_numbers.add(candidate)
        warn_list.append(
            f"Duplicate footprint pad number {base!r} disambiguated to {candidate!r}"
        )
        return candidate

    def _record_pad_bounds(pad: LIB_FootprintPad) -> None:
        rad = math.radians(pad.rotation)
        cos_a = abs(math.cos(rad))
        sin_a = abs(math.sin(rad))
        half_w = 0.5 * (pad.width * cos_a + pad.height * sin_a)
        half_h = 0.5 * (pad.width * sin_a + pad.height * cos_a)
        bbox_xs.extend([round(pad.x - half_w, 4), round(pad.x + half_w, 4)])
        bbox_ys.extend([round(pad.y - half_h, 4), round(pad.y + half_h, 4)])

    shapes = data_str.get("shape")
    if isinstance(shapes, list):
        for entry in shapes:
            if not isinstance(entry, str) or not entry.strip():
                continue
            fields = entry.split("~")
            tag = fields[0].strip()

            if tag == "PAD" and len(fields) >= 9:
                raw_shape = fields[1].strip().upper()
                px = _to_mm_x(_safe_float(fields[2], 0.0), ox)
                py = _to_mm_y(_safe_float(fields[3], 0.0), oy)
                width_mm = _to_mm_len(_safe_float(fields[4], 0.0))
                height_mm = _to_mm_len(_safe_float(fields[5], 0.0))
                layer = _map_footprint_layer(fields[6])
                raw_pad_num = fields[8].strip()
                hole_r = _safe_float(fields[9] if len(fields) > 9 else 0.0, 0.0)
                poly_points_raw = fields[10] if len(fields) > 10 else ""
                rot = _rot_ccw(_safe_float(fields[11] if len(fields) > 11 else 0.0, 0.0))
                plated_raw = fields[15].strip().upper() if len(fields) > 15 else "Y"
                is_plated = plated_raw not in ("N", "0", "FALSE", "NO")

                if raw_shape == "POLYGON" and poly_points_raw:
                    poly_pts = _parse_point_pairs(poly_points_raw, ox, oy)
                    if poly_pts:
                        if width_mm <= 0.0:
                            width_mm = round(
                                max(pt[0] for pt in poly_pts) - min(pt[0] for pt in poly_pts), 4
                            )
                        if height_mm <= 0.0:
                            height_mm = round(
                                max(pt[1] for pt in poly_pts) - min(pt[1] for pt in poly_pts), 4
                            )

                if width_mm <= 0.0:
                    warn_list.append(
                        f"Pad {raw_pad_num or '?'} had non-positive width; clamped to 0.5mm"
                    )
                    width_mm = 0.5
                if height_mm <= 0.0:
                    warn_list.append(
                        f"Pad {raw_pad_num or '?'} had non-positive height; clamped to 0.5mm"
                    )
                    height_mm = 0.5

                if raw_shape == "RECT":
                    pad_shape = PadShape.RECT
                elif raw_shape == "ELLIPSE":
                    pad_shape = (
                        PadShape.ROUND if abs(width_mm - height_mm) <= 1e-6 else PadShape.OVAL
                    )
                elif raw_shape == "OVAL":
                    pad_shape = PadShape.OVAL
                elif raw_shape == "POLYGON":
                    pad_shape = PadShape.POLYGON
                else:
                    pad_shape = PadShape.RECT

                pad_num = _unique_pad_number(raw_pad_num)
                drill_mm = round(2.0 * abs(hole_r) * _MIL10_TO_MM, 4)

                if drill_mm <= 1e-6:
                    pad_type = PadType.SMD
                    drill_mm = 0.0
                elif not is_plated:
                    pad_type = PadType.NPTH
                    width_mm = max(width_mm, drill_mm)
                    height_mm = max(height_mm, drill_mm)
                else:
                    pad_type = PadType.THT
                    min_dim = min(width_mm, height_mm)
                    if drill_mm >= min_dim:
                        clamped_drill = round(min_dim * 0.9, 4)
                        warn_list.append(
                            f"THT pad {pad_num!r} drill {drill_mm}mm >= min(width, height) {min_dim}mm; clamped to {clamped_drill}mm"
                        )
                        drill_mm = clamped_drill

                pad = LIB_FootprintPad(
                    pad_number=pad_num,
                    shape=pad_shape,
                    pad_type=pad_type,
                    x=px,
                    y=py,
                    width=width_mm,
                    height=height_mm,
                    drill_diameter=drill_mm,
                    layer=layer,
                    rotation=rot,
                )
                pads.append(pad)
                _record_pad_bounds(pad)

            elif tag == "HOLE" and len(fields) >= 4:
                hx = _to_mm_x(_safe_float(fields[1], 0.0), ox)
                hy = _to_mm_y(_safe_float(fields[2], 0.0), oy)
                try:
                    raw_hr = float(fields[3])
                except (TypeError, ValueError):
                    raw_hr = 0.0
                if not math.isfinite(raw_hr) or raw_hr <= 0.0:
                    warn_list.append(
                        f"Skipped HOLE at ({hx}, {hy}) with non-positive radius {fields[3]!r}"
                    )
                    continue
                d_mm = round(2.0 * raw_hr * _MIL10_TO_MM, 4)
                hole_num = f"MH{mh_idx}"
                mh_idx += 1
                while hole_num in seen_pad_numbers:
                    hole_num = f"MH{mh_idx}"
                    mh_idx += 1
                seen_pad_numbers.add(hole_num)
                pad_number_counts[hole_num] = 1
                hole_pad = LIB_FootprintPad(
                    pad_number=hole_num,
                    shape=PadShape.ROUND,
                    pad_type=PadType.NPTH,
                    x=hx,
                    y=hy,
                    width=d_mm,
                    height=d_mm,
                    drill_diameter=d_mm,
                    layer=12,
                    rotation=0.0,
                )
                pads.append(hole_pad)
                _record_pad_bounds(hole_pad)

            elif tag == "TRACK" and len(fields) >= 5:
                stroke_w = max(0.05, _to_mm_len(_safe_float(fields[1], 0.6)))
                layer = _safe_int(fields[2], 0)
                if layer not in (3, 4):
                    continue
                pts = _parse_point_pairs(fields[4], ox, oy)
                if len(pts) == 2:
                    silkscreen.append(
                        {
                            "type": "line",
                            "layer": layer,
                            "x1": pts[0][0],
                            "y1": pts[0][1],
                            "x2": pts[1][0],
                            "y2": pts[1][1],
                            "width": stroke_w,
                        }
                    )
                elif len(pts) > 2:
                    silkscreen.append(
                        {
                            "type": "poly",
                            "layer": layer,
                            "points": pts,
                            "closed": False,
                            "width": stroke_w,
                        }
                    )
                for pt in pts:
                    bbox_xs.append(pt[0])
                    bbox_ys.append(pt[1])

            elif tag == "CIRCLE" and len(fields) >= 6:
                cx = _to_mm_x(_safe_float(fields[1], 0.0), ox)
                cy = _to_mm_y(_safe_float(fields[2], 0.0), oy)
                r = _to_mm_len(_safe_float(fields[3], 0.0))
                stroke_w = max(0.05, _to_mm_len(_safe_float(fields[4], 0.6)))
                layer = _safe_int(fields[5], 0)
                if layer not in (3, 4) or r <= 0.0:
                    continue
                pts = _sample_circle_poly(cx, cy, r)
                silkscreen.append(
                    {
                        "type": "poly",
                        "layer": layer,
                        "points": pts,
                        "closed": True,
                        "width": stroke_w,
                    }
                )
                bbox_xs.extend([round(cx - r, 4), round(cx + r, 4)])
                bbox_ys.extend([round(cy - r, 4), round(cy + r, 4)])

            elif tag == "RECT" and len(fields) >= 8:
                rx0 = _safe_float(fields[1], 0.0)
                ry0 = _safe_float(fields[2], 0.0)
                rw = _safe_float(fields[3], 0.0)
                rh = _safe_float(fields[4], 0.0)
                stroke_w = max(0.05, _to_mm_len(_safe_float(fields[5], 0.6)))
                layer = _safe_int(fields[7], 0)
                if layer not in (3, 4):
                    continue
                x1 = _to_mm_x(rx0, ox)
                y1 = _to_mm_y(ry0, oy)
                x2 = _to_mm_x(rx0 + rw, ox)
                y2 = _to_mm_y(ry0 + rh, oy)
                pts = [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
                silkscreen.append(
                    {
                        "type": "poly",
                        "layer": layer,
                        "points": pts,
                        "closed": True,
                        "width": stroke_w,
                    }
                )
                bbox_xs.extend([x1, x2])
                bbox_ys.extend([y1, y2])

            elif tag == "ARC" and len(fields) >= 5:
                stroke_w = max(0.05, _to_mm_len(_safe_float(fields[1], 0.6)))
                layer = _safe_int(fields[2], 0)
                if layer not in (3, 4):
                    continue
                arc = _parse_svg_arc_endpoints(fields[4], ox, oy)
                if arc is not None:
                    start, refer, end, angle = arc
                    silkscreen.append(
                        {
                            "type": "arc",
                            "layer": layer,
                            "start": start,
                            "end": end,
                            "angle": angle,
                            "width": stroke_w,
                        }
                    )
                    bbox_xs.extend([start[0], refer[0], end[0]])
                    bbox_ys.extend([start[1], refer[1], end[1]])

            elif tag == "TEXT" and len(fields) >= 11:
                layer = _safe_int(fields[7], 0)
                if layer not in (3, 4):
                    continue
                txt = str(fields[10] or "").strip()
                if not txt:
                    continue
                tx = _to_mm_x(_safe_float(fields[2], 0.0), ox)
                ty = _to_mm_y(_safe_float(fields[3], 0.0), oy)
                sw = max(0.05, _to_mm_len(_safe_float(fields[4], 0.6)))
                trot = _rot_ccw(_safe_float(fields[5], 0.0))
                th = max(0.4, _to_mm_len(_safe_float(fields[9], 4.0)))
                silkscreen.append(
                    {
                        "type": "text",
                        "layer": layer,
                        "x": tx,
                        "y": ty,
                        "text": txt,
                        "height": th,
                        "stroke_width": sw,
                        "rotation": trot,
                    }
                )
                bbox_xs.append(tx)
                bbox_ys.append(ty)

    courtyard: BBox | None = None
    if bbox_xs and bbox_ys:
        courtyard = BBox(
            min_x=round(min(bbox_xs), 4),
            min_y=round(min(bbox_ys), 4),
            max_x=round(max(bbox_xs), 4),
            max_y=round(max(bbox_ys), 4),
        )

    return LIB_Footprint(
        uuid=uid,
        name=fp_name,
        pads=pads,
        silkscreen=silkscreen,
        courtyard=courtyard,
        step_model=step_model,
    )


def _infer_classification(
    designator_prefix: str,
    tags: list[str],
    category: str,
    description: str,
) -> LIB_Classification:
    prefix = designator_prefix.strip().upper()
    haystack = " ".join([*tags, category, description]).lower()

    if prefix in ("R", "RN", "RT", "RV", "PR"):
        return LIB_Classification.RESISTOR
    if prefix == "C":
        return LIB_Classification.CAPACITOR
    if prefix in ("L", "FB"):
        return LIB_Classification.INDUCTOR
    if prefix in ("D", "LED", "DZ", "TVS", "ZD"):
        return LIB_Classification.DIODE
    if prefix == "Q":
        return LIB_Classification.TRANSISTOR
    if prefix in ("J", "P", "CN", "CON", "USB"):
        return LIB_Classification.CONNECTOR
    if prefix in ("SW", "S", "K", "M", "H", "MH", "TP", "FID"):
        return LIB_Classification.MECHANICAL
    if prefix == "PWR":
        return LIB_Classification.POWER
    if prefix == "U":
        return LIB_Classification.IC

    if "resistor" in haystack:
        return LIB_Classification.RESISTOR
    if "capacitor" in haystack or "mlcc" in haystack:
        return LIB_Classification.CAPACITOR
    if "inductor" in haystack or "ferrite" in haystack:
        return LIB_Classification.INDUCTOR
    if "diode" in haystack or "led" in haystack:
        return LIB_Classification.DIODE
    if "mosfet" in haystack or "transistor" in haystack or "bjt" in haystack:
        return LIB_Classification.TRANSISTOR
    if "connector" in haystack or "header" in haystack or "usb" in haystack:
        return LIB_Classification.CONNECTOR
    if "switch" in haystack or "tactile" in haystack:
        return LIB_Classification.MECHANICAL
    if "ic" in haystack or "regulator" in haystack or "amplifier" in haystack or "mcu" in haystack:
        return LIB_Classification.IC
    return LIB_Classification.OTHER


def _build_deterministic_pin_map(
    symbol: LIB_Symbol,
    footprint: LIB_Footprint,
    *,
    lcsc_part: str,
    warnings: list[str],
) -> dict[str, str]:
    """Resolve every symbol pin_number to a footprint pad_number deterministically."""
    if not symbol.pins:
        return {}
    if not footprint.pads:
        raise ValidationError(
            f"Footprint {footprint.name!r} for {lcsc_part} has no pads to map {len(symbol.pins)} symbol pins",
            details={"lcsc_part": lcsc_part, "footprint": footprint.name},
        )

    pad_nums = [pad.pad_number for pad in footprint.pads]
    pad_set = set(pad_nums)
    pad_lower: dict[str, str] = {}
    pad_int_norm: dict[str, str] = {}
    for pnum in pad_nums:
        pad_lower.setdefault(pnum.lower(), pnum)
        if pnum.isdigit():
            pad_int_norm.setdefault(pnum.lstrip("0") or "0", pnum)

    pin_map: dict[str, str] = {}
    used_pads: set[str] = set()

    def _claim(pin_num: str, pad_num: str) -> None:
        pin_map[pin_num] = pad_num
        used_pads.add(pad_num)

    # Stage 1: Exact match
    for pin in symbol.pins:
        if pin.pin_number in pad_set and pin.pin_number not in used_pads:
            _claim(pin.pin_number, pin.pin_number)

    # Stage 2: Case-insensitive match
    for pin in symbol.pins:
        if pin.pin_number in pin_map:
            continue
        match = pad_lower.get(pin.pin_number.lower())
        if match is not None and match not in used_pads:
            _claim(pin.pin_number, match)

    # Stage 3: Integer leading-zero stripped match
    for pin in symbol.pins:
        if pin.pin_number in pin_map:
            continue
        if pin.pin_number.isdigit():
            norm = pin.pin_number.lstrip("0") or "0"
            match = pad_int_norm.get(norm)
            if match is not None and match not in used_pads:
                _claim(pin.pin_number, match)

    # Stage 4: Unambiguous 2/3-pin polarity/electrode alias match
    if len(symbol.pins) == 2:
        alias_2 = {
            "A": "1",
            "+": "1",
            "ANODE": "1",
            "K": "2",
            "-": "2",
            "C": "2",
            "CATHODE": "2",
        }
        for pin in symbol.pins:
            if pin.pin_number in pin_map:
                continue
            target = alias_2.get(pin.pin_number.upper()) or alias_2.get(pin.pin_name.upper())
            if target is not None and target in pad_set and target not in used_pads:
                _claim(pin.pin_number, target)
    elif len(symbol.pins) == 3:
        alias_3 = {"G": "1", "B": "1", "S": "2", "E": "2", "D": "3", "C": "3"}
        for pin in symbol.pins:
            if pin.pin_number in pin_map:
                continue
            target = alias_3.get(pin.pin_number.upper()) or alias_3.get(pin.pin_name.upper())
            if target is not None and target in pad_set and target not in used_pads:
                _claim(pin.pin_number, target)

    # Stage 5: Positional fallback onto unused pads (prefer non-NPTH, non-mechanical pads)
    preferred_unused = [
        pad.pad_number
        for pad in footprint.pads
        if pad.pad_number not in used_pads
        and pad.pad_type != PadType.NPTH
        and not pad.pad_number.startswith(("M", "MH"))
    ]
    secondary_unused = [
        pad.pad_number
        for pad in footprint.pads
        if pad.pad_number not in used_pads and pad.pad_number not in preferred_unused
    ]
    unused_queue = preferred_unused + secondary_unused

    for pin in symbol.pins:
        if pin.pin_number in pin_map:
            continue
        if unused_queue:
            target = unused_queue.pop(0)
            _claim(pin.pin_number, target)
            warnings.append(
                f"Positional pin_map fallback applied for {lcsc_part}: pin {pin.pin_number!r} -> pad {target!r}"
            )

    # Stage 6: Overflow fallback when symbol has more pins than footprint pads (shared power/GND pins)
    mapped_by_pin_name: dict[str, str] = {}
    for pin in symbol.pins:
        if pin.pin_number in pin_map:
            mapped_by_pin_name.setdefault(pin.pin_name.strip().upper(), pin_map[pin.pin_number])

    default_pad = next(
        (pad.pad_number for pad in footprint.pads if pad.pad_type != PadType.NPTH),
        footprint.pads[0].pad_number,
    )
    for pin in symbol.pins:
        if pin.pin_number in pin_map:
            continue
        shared_pad = mapped_by_pin_name.get(pin.pin_name.strip().upper(), default_pad)
        pin_map[pin.pin_number] = shared_pad
        warnings.append(
            f"Shared/overflow pin_map fallback applied for {lcsc_part}: pin {pin.pin_number!r} ({pin.pin_name!r}) -> pad {shared_pad!r}"
        )

    return pin_map


class LcscOnlineClient:
    """Thread-safe unauthenticated HTTP client for LCSC / EasyEDA pricing, search, and parts."""

    def __init__(
        self,
        *,
        timeout: float = 10.0,
        max_retries: int = 2,
        backoff_base_s: float = 0.3,
        max_retry_delay_s: float = 5.0,
        cache_ttl_seconds: float = 300.0,
        transport: HttpTransportFn | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        user_agent: str = _DEFAULT_USER_AGENT,
    ) -> None:
        self._timeout = require_positive(timeout, "timeout")
        self._max_retries = _require_strict_int(max_retries, "max_retries", 0)
        self._backoff_base_s = require_non_negative(backoff_base_s, "backoff_base_s")
        self._max_retry_delay_s = require_non_negative(max_retry_delay_s, "max_retry_delay_s")
        self._cache_ttl_seconds = require_non_negative(cache_ttl_seconds, "cache_ttl_seconds")
        if transport is not None and not callable(transport):
            raise ValidationError("transport must be callable or None")
        if not callable(sleep_fn):
            raise ValidationError("sleep_fn must be callable")
        self._transport: HttpTransportFn = transport or default_http_request
        self._sleep_fn = sleep_fn
        self._user_agent = require_non_empty_str(user_agent, "user_agent").strip()

        self._lock = threading.Lock()
        self._cache: dict[tuple[Any, ...], tuple[float, Any]] = {}

    def _cache_get(self, key: tuple[Any, ...]) -> tuple[bool, Any]:
        if self._cache_ttl_seconds <= 0.0:
            return False, None
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return False, None
            expires_at, value = entry
            if now >= expires_at:
                del self._cache[key]
                return False, None
            return True, value

    def _cache_set(self, key: tuple[Any, ...], value: Any) -> None:
        if self._cache_ttl_seconds <= 0.0:
            return
        expires_at = time.monotonic() + self._cache_ttl_seconds
        with self._lock:
            self._cache[key] = (expires_at, value)

    def _compute_retry_delay(self, attempt: int, retry_after_header: str | None) -> float:
        if retry_after_header is not None:
            text = retry_after_header.strip()
            if text:
                try:
                    numeric = float(text)
                except ValueError:
                    numeric = -1.0
                if math.isfinite(numeric) and numeric >= 0.0:
                    return min(self._max_retry_delay_s, numeric)
        exp_delay = self._backoff_base_s * (2**attempt)
        return min(self._max_retry_delay_s, exp_delay)

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, Any]]:
        req_headers = {
            "User-Agent": self._user_agent,
            "Accept": "application/json",
        }
        if headers:
            req_headers.update(headers)

        last_exc: OnlineFetchError | None = None
        for attempt in range(self._max_retries + 1):
            try:
                response = self._transport(method, url, req_headers, body, self._timeout)
            except OnlineFetchError as exc:
                last_exc = exc
                if (
                    exc.code in ("NETWORK_TIMEOUT", "NETWORK_ERROR")
                    and attempt < self._max_retries
                ):
                    delay = self._compute_retry_delay(attempt, None)
                    if delay > 0.0:
                        self._sleep_fn(delay)
                    continue
                raise

            status = response.status
            if status == 404:
                return 404, {}

            if status in _RETRYABLE_HTTP_STATUSES:
                retry_after = response.headers.get("retry-after")
                if attempt < self._max_retries:
                    delay = self._compute_retry_delay(attempt, retry_after)
                    if delay > 0.0:
                        self._sleep_fn(delay)
                    continue
                if status == 429:
                    raise OnlineFetchError(
                        f"Rate limited by LCSC/EasyEDA endpoint ({url})",
                        code="RATE_LIMITED",
                        details={
                            "status": 429,
                            "url": url,
                            "retry_after": retry_after,
                        },
                    )
                raise OnlineFetchError(
                    f"HTTP {status} error from {url}",
                    code="HTTP_ERROR",
                    details={"status": status, "url": url},
                )

            if status < 200 or status >= 300:
                raise OnlineFetchError(
                    f"HTTP {status} error from {url}",
                    code="HTTP_ERROR",
                    details={"status": status, "url": url},
                )

            try:
                text = response.body.decode("utf-8")
                parsed = __import__("json").loads(text)
            except (UnicodeDecodeError, ValueError) as exc:
                raise OnlineFetchError(
                    f"Malformed JSON payload from {url}: {exc}",
                    code="MALFORMED_PAYLOAD",
                    details={"url": url, "error": str(exc)},
                ) from exc

            if not isinstance(parsed, dict):
                raise OnlineFetchError(
                    f"Expected JSON object from {url}, got {type(parsed).__name__}",
                    code="MALFORMED_PAYLOAD",
                    details={"url": url, "response_type": type(parsed).__name__},
                )
            return status, parsed

        if last_exc is not None:
            raise last_exc
        raise OnlineFetchError(f"Request failed for {url}", code="NETWORK_ERROR", details={"url": url})

    def _parse_wmsc_quote(self, code: str, payload: dict[str, Any]) -> LcscPartQuote | None:
        res = payload.get("result")
        if res is None:
            return None
        if not isinstance(res, Mapping):
            raise OnlineFetchError(
                f"Malformed WMSC result for {code}",
                code="MALFORMED_PAYLOAD",
                details={"lcsc_part": code},
            )

        tiers_by_qty: dict[int, float] = {}
        raw_prices = res.get("productPriceList")
        if isinstance(raw_prices, list):
            for item in raw_prices:
                if not isinstance(item, Mapping):
                    continue
                ladder = _safe_int(item.get("ladder"), 0)
                if ladder < 1:
                    continue
                usd_raw = item.get("usdPrice")
                if usd_raw is None and str(item.get("currencySymbol") or "").strip() == "$":
                    usd_raw = item.get("productPrice")
                price_val = _safe_float(usd_raw, 0.0)
                if price_val <= 0.0:
                    continue
                tiers_by_qty[ladder] = price_val

        tiers = [
            LcscPriceTier(min_qty=qty, unit_price_usd=price)
            for qty, price in sorted(tiers_by_qty.items())
        ]

        stock = max(0, _safe_int(res.get("stockNumber"), 0))
        moq = max(1, _safe_int(res.get("minBuyNumber"), 1))
        order_step = max(1, _safe_int(res.get("split"), 1))
        raw_reel = _safe_int(res.get("minPacketNumber"), 0)
        reel_qty = raw_reel if raw_reel >= 1 else None

        cat_parts = [
            str(res.get("parentCatalogName") or "").strip(),
            str(res.get("catalogName") or "").strip(),
        ]
        category = " / ".join(part for part in cat_parts if part)
        description = str(
            res.get("productIntroEn")
            or res.get("productDescEn")
            or res.get("productNameEn")
            or ""
        ).strip()
        datasheet_url = str(res.get("pdfUrl") or res.get("pdfLinkUrl") or "").strip()
        product_url = str(
            res.get("lcscGoodsUrl") or f"https://www.lcsc.com/product-detail/{code}.html"
        ).strip()

        return LcscPartQuote(
            lcsc_part=code,
            mpn=str(res.get("productModel") or "").strip(),
            manufacturer=str(res.get("brandNameEn") or res.get("brandName") or "").strip(),
            description=description,
            stock=stock,
            moq=moq,
            currency="USD",
            price_tiers=tiers,
            source="lcsc_online",
            package=str(res.get("encapStandard") or "").strip(),
            order_step=order_step,
            reel_qty=reel_qty,
            category=category,
            jlcpcb_part_class=str(res.get("partClass") or res.get("smtLabel") or "").strip(),
            datasheet_url=datasheet_url,
            product_url=product_url,
        )

    def _fetch_easyeda_raw(self, code: str) -> dict[str, Any]:
        url = _EASYEDA_COMPONENT_URL.format(code=code)
        status, payload = self._request_json("GET", url)
        if status == 404 or payload.get("code") == 404 or payload.get("success") is False:
            raise NotFoundError(
                f"LCSC component {code} not found",
                code="NOT_FOUND",
                details={"lcsc_part": code},
            )
        result = payload.get("result")
        if not isinstance(result, Mapping):
            raise NotFoundError(
                f"LCSC component {code} not found",
                code="NOT_FOUND",
                details={"lcsc_part": code},
            )
        return dict(result)

    def _quote_from_easyeda_result(self, code: str, result: Mapping[str, Any]) -> LcscPartQuote | None:
        lcsc_info = result.get("lcsc")
        if not isinstance(lcsc_info, Mapping):
            return None
        price_val = _safe_float(lcsc_info.get("price"), 0.0)
        stock_val = max(0, _safe_int(lcsc_info.get("stock"), 0))
        moq_val = max(1, _safe_int(lcsc_info.get("min"), 1))
        step_val = max(1, _safe_int(lcsc_info.get("step"), 1))

        data_str = result.get("dataStr") if isinstance(result.get("dataStr"), Mapping) else {}
        head = data_str.get("head") if isinstance(data_str.get("head"), Mapping) else {}
        c_para = head.get("c_para") if isinstance(head.get("c_para"), Mapping) else {}

        tiers = [LcscPriceTier(min_qty=1, unit_price_usd=price_val)] if price_val > 0.0 else []
        return LcscPartQuote(
            lcsc_part=code,
            mpn=str(c_para.get("Manufacturer Part") or result.get("title") or "").strip(),
            manufacturer=str(c_para.get("Manufacturer") or "").strip(),
            description=str(result.get("description") or "").strip(),
            stock=stock_val,
            moq=moq_val,
            currency="USD",
            price_tiers=tiers,
            source="easyeda_online",
            package=str(c_para.get("package") or "").strip(),
            order_step=step_val,
            jlcpcb_part_class=str(c_para.get("JLCPCB Part Class") or "").strip(),
            product_url=str(lcsc_info.get("url") or f"https://www.lcsc.com/product-detail/{code}.html").strip(),
        )

    def fetch_quote(self, lcsc_part: str) -> LcscPartQuote:
        """Fetch live USD pricing, stock, MOQ, and metadata for an LCSC part code."""
        code = normalize_lcsc_part(lcsc_part)
        cache_key = ("quote", code)
        hit, cached = self._cache_get(cache_key)
        if hit:
            return cached

        wmsc_url = _WMSC_DETAIL_URL.format(code=code)
        wmsc_error: OnlineFetchError | None = None
        wmsc_not_found = False
        quote: LcscPartQuote | None = None

        try:
            status, payload = self._request_json("GET", wmsc_url)
            if status == 404:
                wmsc_not_found = True
            else:
                quote = self._parse_wmsc_quote(code, payload)
                if quote is None:
                    wmsc_not_found = True
        except OnlineFetchError as exc:
            wmsc_error = exc

        if quote is not None:
            if not quote.price_tiers:
                try:
                    ee_res = self._fetch_easyeda_raw(code)
                    ee_quote = self._quote_from_easyeda_result(code, ee_res)
                    if ee_quote is not None and ee_quote.price_tiers:
                        quote = quote.model_copy(update={"price_tiers": ee_quote.price_tiers})
                except (NotFoundError, OnlineFetchError):
                    quote = quote
            self._cache_set(cache_key, quote)
            return quote

        # WMSC either returned NotFound or failed transiently -> try EasyEDA result.lcsc fallback
        try:
            ee_res = self._fetch_easyeda_raw(code)
        except NotFoundError:
            if wmsc_error is not None and not wmsc_not_found:
                raise wmsc_error
            raise NotFoundError(
                f"LCSC part {code} not found",
                code="NOT_FOUND",
                details={"lcsc_part": code},
            )
        except OnlineFetchError as ee_exc:
            if wmsc_error is not None:
                raise wmsc_error
            if wmsc_not_found:
                raise ee_exc
            raise

        ee_quote = self._quote_from_easyeda_result(code, ee_res)
        if ee_quote is None:
            if wmsc_error is not None and not wmsc_not_found:
                raise wmsc_error
            raise NotFoundError(
                f"LCSC part {code} has no pricing or LCSC record",
                code="NOT_FOUND",
                details={"lcsc_part": code},
            )
        self._cache_set(cache_key, ee_quote)
        return ee_quote

    def fetch_component(
        self,
        lcsc_part: str,
        *,
        include_pricing: bool = True,
    ) -> LcscComponentBundle:
        """Fetch online symbol, footprint, device binding, and optional pricing for an LCSC part."""
        if not isinstance(include_pricing, bool):
            raise ValidationError("include_pricing must be a boolean")
        code = normalize_lcsc_part(lcsc_part)
        cache_key = ("component", code, include_pricing)
        hit, cached = self._cache_get(cache_key)
        if hit:
            return cached

        result = self._fetch_easyeda_raw(code)
        data_str = result.get("dataStr")
        if not isinstance(data_str, Mapping):
            raise OnlineFetchError(
                f"Component {code} response is missing symbol dataStr",
                code="MALFORMED_PAYLOAD",
                details={"lcsc_part": code},
            )

        warnings: list[str] = []
        head = data_str.get("head") if isinstance(data_str.get("head"), Mapping) else {}
        c_para = head.get("c_para") if isinstance(head.get("c_para"), Mapping) else {}

        title = str(result.get("title") or c_para.get("name") or code).strip()
        mpn = str(c_para.get("Manufacturer Part") or result.get("title") or "").strip()
        manufacturer = str(c_para.get("Manufacturer") or "").strip()
        description = str(result.get("description") or "").strip()
        package = str(c_para.get("package") or "").strip()
        jlcpcb_part_class = str(c_para.get("JLCPCB Part Class") or "").strip()
        tags = [str(t) for t in result.get("tags", []) if isinstance(t, str)] if isinstance(result.get("tags"), list) else []

        symbol = parse_easyeda_symbol(
            data_str,
            lcsc_part=code,
            title=title,
            manufacturer=manufacturer,
            package=package,
            warnings=warnings,
        )

        footprint: LIB_Footprint | None = None
        uuid_3d: str | None = None
        pkg_detail = result.get("packageDetail")
        if isinstance(pkg_detail, Mapping) and isinstance(pkg_detail.get("dataStr"), Mapping):
            fp_data_str = pkg_detail["dataStr"]
            fp_title = str(pkg_detail.get("title") or package or "").strip()
            footprint = parse_easyeda_footprint(
                fp_data_str,
                lcsc_part=code,
                title=fp_title,
                warnings=warnings,
            )
            uuid_3d = footprint.step_model

        quote: LcscPartQuote | None = None
        if include_pricing:
            try:
                quote = self.fetch_quote(code)
            except (NotFoundError, OnlineFetchError) as exc:
                warnings.append(f"Pricing lookup skipped/failed for {code}: {exc.message}")
                quote = self._quote_from_easyeda_result(code, result)

        if quote is not None:
            if not mpn and quote.mpn:
                mpn = quote.mpn
            if not manufacturer and quote.manufacturer:
                manufacturer = quote.manufacturer
            if not description and quote.description:
                description = quote.description
            if not package and quote.package:
                package = quote.package
            if not jlcpcb_part_class and quote.jlcpcb_part_class:
                jlcpcb_part_class = quote.jlcpcb_part_class

        datasheet_url = quote.datasheet_url if quote is not None else ""
        product_url = (
            quote.product_url
            if quote is not None and quote.product_url
            else f"https://www.lcsc.com/product-detail/{code}.html"
        )
        category = quote.category if quote is not None else ""

        convert_to_pcb = str(c_para.get("Convert to PCB") or "").strip().lower()
        raw_sym_type = head.get("symbolType", result.get("symbolType"))
        sym_type_int = _safe_int(raw_sym_type, -1) if raw_sym_type is not None else -1

        is_virtual = (
            footprint is None
            or convert_to_pcb in ("no", "false", "0")
            or sym_type_int in _VIRTUAL_SYMBOL_TYPES
        )

        if is_virtual:
            pin_map: dict[str, str] = {}
            footprint_uuid: str | None = None
        else:
            assert footprint is not None
            pin_map = _build_deterministic_pin_map(
                symbol,
                footprint,
                lcsc_part=code,
                warnings=warnings,
            )
            footprint_uuid = footprint.uuid

        classification = _infer_classification(
            symbol.designator_prefix,
            tags,
            category,
            description,
        )

        clean_dev_title = _clean_asset_name(mpn or title, fallback="")
        device_name = (
            f"{clean_dev_title}_{code}"
            if clean_dev_title and clean_dev_title != code
            else f"LCSC_{code}"
        )
        device_uuid = sanitize_uuid(f"lcsc_{code}_dev")
        display_value = str(c_para.get("Value") or mpn or title or code).strip()

        device = LIB_Device(
            uuid=device_uuid,
            name=device_name,
            lcsc_part=code,
            mpn=mpn or title or code,
            manufacturer=manufacturer or None,
            classification=classification,
            symbol_uuid=symbol.uuid,
            footprint_uuid=footprint_uuid,
            is_virtual=is_virtual,
            pin_map=pin_map,
            attributes={
                "value": display_value,
                "package": package,
                "jlcpcb_part_class": jlcpcb_part_class,
                "source": "easyeda_online",
                "attribution": _ATTRIBUTION,
            },
        )

        bundle = LcscComponentBundle(
            lcsc_part=code,
            title=title,
            mpn=mpn or title,
            manufacturer=manufacturer,
            description=description,
            package=package,
            classification=classification,
            jlcpcb_part_class=jlcpcb_part_class,
            datasheet_url=datasheet_url,
            product_url=product_url,
            uuid_3d=uuid_3d,
            symbol=symbol,
            footprint=footprint,
            device=device,
            quote=quote,
            warnings=warnings,
            source="easyeda_online",
        )
        self._cache_set(cache_key, bundle)
        return bundle

    def fetch_footprint(self, lcsc_part: str) -> LIB_Footprint:
        """Fetch only the PCB footprint (`LIB_Footprint`) for an LCSC part code."""
        code = normalize_lcsc_part(lcsc_part)
        cache_key = ("footprint", code)
        hit, cached = self._cache_get(cache_key)
        if hit:
            return cached

        bundle = self.fetch_component(code, include_pricing=False)
        if bundle.footprint is None:
            raise NotFoundError(
                f"Component {code} does not have an associated PCB footprint",
                code="FOOTPRINT_NOT_FOUND",
                details={"lcsc_part": code},
            )
        self._cache_set(cache_key, bundle.footprint)
        return bundle.footprint

    def search(
        self,
        query: str,
        *,
        page: int = 1,
        limit: int = 20,
    ) -> list[LcscSearchHit]:
        """Search the online LCSC / EasyEDA Pro component catalog."""
        clean_query = require_non_empty_str(query, "query").strip()
        page_num = _require_strict_int(page, "page", 1)
        limit_num = _require_strict_int(limit, "limit", 1, 100)

        cache_key = ("search", clean_query, page_num, limit_num)
        hit, cached = self._cache_get(cache_key)
        if hit:
            return list(cached)

        body = urllib.parse.urlencode(
            {
                "keyword": clean_query,
                "currPage": page_num,
                "pageSize": limit_num,
            }
        ).encode("utf-8")

        status, payload = self._request_json(
            "POST",
            _PRO_LCEDA_SEARCH_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=body,
        )
        if status == 404:
            return []

        result = payload.get("result")
        if result is None:
            return []
        if not isinstance(result, Mapping):
            raise OnlineFetchError(
                "Malformed search response result from pro.lceda.cn",
                code="MALFORMED_PAYLOAD",
                details={"url": _PRO_LCEDA_SEARCH_URL},
            )

        product_list = result.get("productList")
        if product_list is None:
            return []
        if not isinstance(product_list, list):
            raise OnlineFetchError(
                "Malformed productList in search response from pro.lceda.cn",
                code="MALFORMED_PAYLOAD",
                details={"url": _PRO_LCEDA_SEARCH_URL},
            )

        hits: list[LcscSearchHit] = []
        for item in product_list:
            if not isinstance(item, Mapping):
                continue
            raw_code = str(item.get("code") or "").strip().upper()
            if not _LCSC_PART_RE.fullmatch(raw_code):
                continue

            price_cny: float | None = None
            raw_prices = item.get("priceList")
            if isinstance(raw_prices, list) and raw_prices:
                first_price = raw_prices[0]
                if isinstance(first_price, Mapping):
                    p_val = _safe_float(first_price.get("price"), -1.0)
                    if p_val >= 0.0:
                        price_cny = p_val

            raw_stock = _safe_int(item.get("stockNumber"), 0)
            split_ratio = max(1, _safe_int(item.get("splitRatio"), 1))
            stock = max(0, raw_stock * split_ratio) if raw_stock > 0 else 0

            hits.append(
                LcscSearchHit(
                    lcsc_part=raw_code,
                    mpn=str(item.get("model") or "").strip(),
                    manufacturer=str(item.get("brandName") or "").strip(),
                    description=str(item.get("name") or item.get("describe") or "").strip(),
                    package=str(item.get("standard") or "").strip(),
                    category=str(item.get("catalogName") or "").strip(),
                    stock=stock,
                    price_cny=price_cny,
                    jlcpcb_part_class=str(item.get("JLCPCB Part Class") or "").strip(),
                    datasheet_url=str(item.get("pdfFileUrl") or "").strip(),
                    has_device=bool(item.get("hasDevice") or item.get("device_info")),
                )
            )

        self._cache_set(cache_key, list(hits))
        return hits
