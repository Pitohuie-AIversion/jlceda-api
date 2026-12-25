"""Parametric 3D component package profile engine for detailed STEP AP214 export."""

from __future__ import annotations

import math
from typing import Literal

from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.geometry import Point2D
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import require_non_empty_str, require_non_negative, require_positive
from jlceda.lib.models import PadType
from jlceda.pcb.primitives import PCB_PrimitiveComponent, PCB_PrimitivePad, _rot_rect_vertices

STEP_COLOR_PALETTE: dict[str, tuple[float, float, float]] = {
    "pcb_green": (0.05, 0.38, 0.16),
    "ic_epoxy": (0.14, 0.14, 0.16),
    "metal_silver": (0.76, 0.78, 0.80),
    "metal_gold": (0.85, 0.68, 0.22),
    "ceramic_tan": (0.74, 0.58, 0.36),
    "resistor_slate": (0.18, 0.18, 0.22),
    "inductor_ferrite": (0.28, 0.28, 0.32),
    "led_base": (0.90, 0.90, 0.88),
    "led_emerald": (0.20, 0.80, 0.30),
    "led_amber": (0.92, 0.55, 0.12),
    "led_red": (0.85, 0.18, 0.18),
    "led_blue": (0.18, 0.45, 0.90),
    "tact_cap": (0.22, 0.22, 0.25),
    "radial_cap": (0.12, 0.22, 0.42),
}


class GullWingLeadSpec(JlcBaseModel):
    """Component-local geometry specification for a bent 3D gull-wing lead."""

    shoulder_xy: Point2D
    foot_xy: Point2D
    width_mm: float
    z_shoulder_top: float
    z_foot_bottom: float = 0.0
    lead_thickness_mm: float = 0.12

    @field_validator("width_mm", "z_shoulder_top", "lead_thickness_mm", mode="before")
    @classmethod
    def _validate_positive_fields(cls, value: object, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator("z_foot_bottom", mode="before")
    @classmethod
    def _validate_non_negative_fields(cls, value: object, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")


class Component3DPart(JlcBaseModel):
    """Single sub-solid part specification in component-local XY/Z millimeters."""

    part_role: str
    geometry_kind: Literal["prism", "cylinder", "gull_wing"]
    polygon_2d: list[Point2D] = Field(default_factory=list)
    center_xy: Point2D | None = None
    radius: float | None = None
    gull_wing: GullWingLeadSpec | None = None
    z_min: float
    z_max: float
    protrudes_through_board: bool = False
    protrusion_mm: float = 0.0
    color_key: str = "ic_epoxy"

    @field_validator("part_role", "color_key")
    @classmethod
    def _validate_non_empty(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value")

    @field_validator("protrusion_mm", mode="before")
    @classmethod
    def _validate_protrusion(cls, value: object) -> float:
        return require_non_negative(value, "protrusion_mm")


class Component3DModel(JlcBaseModel):
    """Resolved parametric 3D assembly and standard silhouette for a PCB component."""

    package_family: str
    total_height_mm: float
    parts: list[Component3DPart]
    standard_polygon_2d: list[Point2D]
    standard_is_cylinder: bool = False
    standard_center_xy: Point2D | None = None
    standard_radius: float | None = None


def _attr_positive_float(comp: PCB_PrimitiveComponent, key: str) -> float | None:
    raw = comp.attributes.get(key)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if math.isfinite(val) and val > 0.0:
            return val
    return None


def _attr_non_negative_float(comp: PCB_PrimitiveComponent, key: str) -> float | None:
    raw = comp.attributes.get(key)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if math.isfinite(val) and val >= 0.0:
            return val
    return None


def _rect_poly(cx: float, cy: float, w: float, h: float) -> list[Point2D]:
    hw = max(0.05, w * 0.5)
    hh = max(0.05, h * 0.5)
    return [
        Point2D(x=cx - hw, y=cy - hh),
        Point2D(x=cx + hw, y=cy - hh),
        Point2D(x=cx + hw, y=cy + hh),
        Point2D(x=cx - hw, y=cy + hh),
    ]


def _chamfered_rect_poly(
    cx: float,
    cy: float,
    w: float,
    h: float,
    chamfer: float,
    corner: Literal["bottom_left", "bottom_right", "top_right", "top_left"] = "top_left",
) -> list[Point2D]:
    hw = max(0.05, w * 0.5)
    hh = max(0.05, h * 0.5)
    c = min(max(0.05, chamfer), min(hw, hh) * 0.45)
    x0, x1 = cx - hw, cx + hw
    y0, y1 = cy - hh, cy + hh

    if corner == "bottom_left":
        return [
            Point2D(x=x0 + c, y=y0),
            Point2D(x=x1, y=y0),
            Point2D(x=x1, y=y1),
            Point2D(x=x0, y=y1),
            Point2D(x=x0, y=y0 + c),
        ]
    if corner == "bottom_right":
        return [
            Point2D(x=x0, y=y0),
            Point2D(x=x1 - c, y=y0),
            Point2D(x=x1, y=y0 + c),
            Point2D(x=x1, y=y1),
            Point2D(x=x0, y=y1),
        ]
    if corner == "top_right":
        return [
            Point2D(x=x0, y=y0),
            Point2D(x=x1, y=y0),
            Point2D(x=x1, y=y1 - c),
            Point2D(x=x1 - c, y=y1),
            Point2D(x=x0, y=y1),
        ]
    return [
        Point2D(x=x0, y=y0),
        Point2D(x=x1, y=y0),
        Point2D(x=x1, y=y1),
        Point2D(x=x0 + c, y=y1),
        Point2D(x=x0, y=y1 - c),
    ]


def _notched_dip_poly(
    cx: float,
    cy: float,
    w: float,
    h: float,
    notch_end: Literal["top", "bottom", "left", "right"] = "top",
) -> list[Point2D]:
    hw = max(0.5, w * 0.5)
    hh = max(0.5, h * 0.5)
    x0, x1 = cx - hw, cx + hw
    y0, y1 = cy - hh, cy + hh
    nw = min(0.85, min(hw, hh) * 0.35)
    nd = min(0.75, min(hw, hh) * 0.30)

    if notch_end == "top":
        return [
            Point2D(x=x0, y=y0),
            Point2D(x=x1, y=y0),
            Point2D(x=x1, y=y1),
            Point2D(x=cx + nw, y=y1),
            Point2D(x=cx + nw * 0.45, y=y1 - nd),
            Point2D(x=cx - nw * 0.45, y=y1 - nd),
            Point2D(x=cx - nw, y=y1),
            Point2D(x=x0, y=y1),
        ]
    if notch_end == "bottom":
        return [
            Point2D(x=x0, y=y0),
            Point2D(x=cx - nw, y=y0),
            Point2D(x=cx - nw * 0.45, y=y0 + nd),
            Point2D(x=cx + nw * 0.45, y=y0 + nd),
            Point2D(x=cx + nw, y=y0),
            Point2D(x=x1, y=y0),
            Point2D(x=x1, y=y1),
            Point2D(x=x0, y=y1),
        ]
    if notch_end == "left":
        return [
            Point2D(x=x0, y=y0),
            Point2D(x=x1, y=y0),
            Point2D(x=x1, y=y1),
            Point2D(x=x0, y=y1),
            Point2D(x=x0, y=cy + nw),
            Point2D(x=x0 + nd, y=cy + nw * 0.45),
            Point2D(x=x0 + nd, y=cy - nw * 0.45),
            Point2D(x=x0, y=cy - nw),
        ]
    return [
        Point2D(x=x0, y=y0),
        Point2D(x=x1, y=y0),
        Point2D(x=x1, y=cy - nw),
        Point2D(x=x1 - nd, y=cy - nw * 0.45),
        Point2D(x=x1 - nd, y=cy + nw * 0.45),
        Point2D(x=x1, y=cy + nw),
        Point2D(x=x1, y=y1),
        Point2D(x=x0, y=y1),
    ]


def _pads_bbox(pads: list[PCB_PrimitivePad]) -> tuple[float, float, float, float]:
    if not pads:
        return (-1.0, -1.0, 1.0, 1.0)
    min_x = math.inf
    min_y = math.inf
    max_x = -math.inf
    max_y = -math.inf
    for pad in pads:
        for corner in _rot_rect_vertices(pad.x, pad.y, pad.width, pad.height, pad.rotation):
            min_x = min(min_x, corner.x)
            max_x = max(max_x, corner.x)
            min_y = min(min_y, corner.y)
            max_y = max(max_y, corner.y)
    return (min_x, min_y, max_x, max_y)


def _pin1_pad(pads: list[PCB_PrimitivePad]) -> PCB_PrimitivePad | None:
    if not pads:
        return None
    for pad in pads:
        if pad.pad_number.strip().upper() in ("1", "A", "P1"):
            return pad
    return pads[0]


def _pin1_corner(
    pads: list[PCB_PrimitivePad],
    cx: float,
    cy: float,
) -> Literal["bottom_left", "bottom_right", "top_right", "top_left"]:
    p1 = _pin1_pad(pads)
    if p1 is None:
        return "top_left"
    left = p1.x <= cx
    top = p1.y >= cy
    if left and top:
        return "top_left"
    if left and not top:
        return "bottom_left"
    if not left and top:
        return "top_right"
    return "bottom_right"


def _pad_world_dims(pad: PCB_PrimitivePad) -> tuple[float, float]:
    norm = abs(pad.rotation % 180.0)
    if 45.0 < norm < 135.0:
        return (pad.height, pad.width)
    return (pad.width, pad.height)


def _make_gull_wing_or_tab_part(
    role: str,
    body_cx: float,
    body_cy: float,
    body_w: float,
    body_h: float,
    pad: PCB_PrimitivePad,
    standoff: float,
    body_top: float,
    color_key: str = "metal_silver",
) -> Component3DPart:
    pw, ph = _pad_world_dims(pad)
    hw = body_w * 0.5
    hh = body_h * 0.5
    nx = (pad.x - body_cx) / max(hw, 1e-4)
    ny = (pad.y - body_cy) / max(hh, 1e-4)

    if abs(nx) >= abs(ny):
        sign = 1.0 if nx >= 0.0 else -1.0
        shoulder = Point2D(x=body_cx + sign * hw, y=pad.y)
        foot_x = pad.x + sign * min(pw * 0.35, 0.35)
        if sign > 0.0:
            foot_x = max(foot_x, shoulder.x)
        else:
            foot_x = min(foot_x, shoulder.x)
        foot = Point2D(x=foot_x, y=pad.y)
        lead_w = min(max(0.16, ph * 0.72), max(0.20, ph))
    else:
        sign = 1.0 if ny >= 0.0 else -1.0
        shoulder = Point2D(x=pad.x, y=body_cy + sign * hh)
        foot_y = pad.y + sign * min(ph * 0.35, 0.35)
        if sign > 0.0:
            foot_y = max(foot_y, shoulder.y)
        else:
            foot_y = min(foot_y, shoulder.y)
        foot = Point2D(x=pad.x, y=foot_y)
        lead_w = min(max(0.16, pw * 0.72), max(0.20, pw))

    span = math.hypot(foot.x - shoulder.x, foot.y - shoulder.y)
    lead_t = min(0.16, max(0.08, min(pw, ph) * 0.28))
    z_sh = max(standoff + lead_t * 1.4, min(body_top - 0.10, standoff + 0.35))
    if span >= 0.15 and z_sh > lead_t * 2.1:
        return Component3DPart(
            part_role=role,
            geometry_kind="gull_wing",
            gull_wing=GullWingLeadSpec(
                shoulder_xy=shoulder,
                foot_xy=foot,
                width_mm=lead_w,
                z_shoulder_top=z_sh,
                z_foot_bottom=0.0,
                lead_thickness_mm=lead_t,
            ),
            z_min=0.0,
            z_max=z_sh,
            color_key=color_key,
        )

    flat_w = max(0.16, pw * 0.85)
    flat_h = max(0.16, ph * 0.85)
    return Component3DPart(
        part_role=role,
        geometry_kind="prism",
        polygon_2d=_rect_poly(pad.x, pad.y, flat_w, flat_h),
        z_min=0.0,
        z_max=max(0.18, min(0.35, body_top * 0.35)),
        color_key=color_key,
    )


def _detect_package_family(comp: PCB_PrimitiveComponent) -> str:
    explicit = str(comp.attributes.get("step_profile", "") or "").strip().lower()
    explicit_map = {
        "qfn": "qfn",
        "lqfp": "lqfp",
        "qfp": "lqfp",
        "soic": "soic",
        "sop": "soic",
        "tssop": "tssop",
        "sot23": "sot23",
        "sot-23": "sot23",
        "sot223": "sot223",
        "sot-223": "sot223",
        "chip": "chip",
        "sod123": "sod123",
        "sod-123": "sod123",
        "led": "led",
        "dip": "dip",
        "pdip": "dip",
        "header": "header",
        "hdr": "header",
        "usb_c": "usb_c",
        "usb-c": "usb_c",
        "xtal": "xtal",
        "crystal": "xtal",
        "tact_switch": "tact_switch",
        "sw_tact": "tact_switch",
        "radial_cap": "radial_cap",
        "cylinder": "cylinder",
        "box": "fallback",
    }
    if explicit in explicit_map:
        return explicit_map[explicit]

    tokens = " ".join(
        str(part)
        for part in (
            comp.name,
            comp.footprint_uuid,
            comp.value,
            comp.attributes.get("package", ""),
            comp.attributes.get("footprint", ""),
        )
        if part
    ).upper()
    desig = comp.designator.strip().upper()

    if any(tok in tokens for tok in ("USB_TYPE_C", "USB-C", "USB_C", "TYPE-C", "TYPE_C")):
        return "usb_c"
    if any(tok in tokens for tok in ("SW_TACT", "TACT", "TS-1101", "BUTTON")):
        return "tact_switch"
    if any(tok in tokens for tok in ("XTAL", "CRYSTAL", "3225")):
        return "xtal"
    if any(tok in tokens for tok in ("CAP_RADIAL", "RADIAL", "ELECTROLYTIC", "IND_SHIELDED")):
        return "radial_cap"
    if any(tok in tokens for tok in ("HDR", "HEADER", "PINHEADER")):
        return "header"
    if any(tok in tokens for tok in ("PDIP", "DIP-", "DIP8", "DIP16")):
        return "dip"
    if any(tok in tokens for tok in ("SOT-223", "SOT223")):
        return "sot223"
    if any(tok in tokens for tok in ("SOT-23", "SOT23")):
        return "sot23"
    if "TSSOP" in tokens:
        return "tssop"
    if any(tok in tokens for tok in ("SOIC", "SOP-", "SOP8", "SOP16")):
        return "soic"
    if "QFN" in tokens:
        return "qfn"
    if any(tok in tokens for tok in ("LQFP", "QFP")):
        return "lqfp"
    if any(tok in tokens for tok in ("SOD-123", "SOD123")):
        return "sod123"
    if "LED" in tokens or (len(comp.pads) == 2 and desig.startswith(("LED", "D")) and "SOD" not in tokens):
        if "LED" in tokens or desig.startswith("LED"):
            return "led"
    if any(tok in tokens for tok in ("0402", "0603", "0805", "1206")):
        return "chip"

    # Pad-geometry inference when footprint metadata is generic (e.g., fetched LCSC parts)
    pads = comp.pads
    if not pads:
        return "fallback"
    tht_count = sum(1 for p in pads if p.pad_type == PadType.THT)
    if tht_count == len(pads):
        xs = {round(p.x, 2) for p in pads}
        ys = {round(p.y, 2) for p in pads}
        if len(pads) >= 6 and (len(xs) == 2 or len(ys) == 2) and desig.startswith("U"):
            return "dip"
        if desig.startswith("J") or len(xs) == 1 or len(ys) == 1:
            return "header"
        if len(pads) == 2 and desig.startswith(("C", "L")):
            return "radial_cap"
        return "fallback"
    if len(pads) == 2:
        return "led" if desig.startswith("LED") else "chip"
    if len(pads) in (3, 5, 6):
        return "sot23"
    if len(pads) == 4:
        max_area = max(p.width * p.height for p in pads)
        min_area = min(p.width * p.height for p in pads)
        if max_area > 2.0 * min_area:
            return "sot223"
        return "xtal"
    if any(p.pad_number.strip().upper() == "EP" for p in pads):
        return "qfn"
    return "fallback"


def _chip_color_key(comp: PCB_PrimitiveComponent) -> str:
    tokens = f"{comp.name} {comp.value} {comp.designator}".upper()
    desig = comp.designator.strip().upper()
    if desig.startswith("C") or "CAP" in tokens or "NF" in tokens or "UF" in tokens or "PF" in tokens:
        return "ceramic_tan"
    if desig.startswith("L") or "IND" in tokens or "UH" in tokens or "MH" in tokens:
        return "inductor_ferrite"
    return "resistor_slate"


def _led_color_key(comp: PCB_PrimitiveComponent) -> str:
    tokens = f"{comp.name} {comp.value}".upper()
    if "RED" in tokens:
        return "led_red"
    if "BLUE" in tokens:
        return "led_blue"
    if "AMBER" in tokens or "YELLOW" in tokens or "ORANGE" in tokens:
        return "led_amber"
    return "led_emerald"


def _build_chip_parts(
    comp: PCB_PrimitiveComponent,
    default_height: float,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    tokens = f"{comp.name} {comp.footprint_uuid} {comp.value} {comp.attributes.get('package', '')}".upper()
    preset_dims: tuple[float, float, float] | None = None
    for key, dims in (
        ("0402", (1.00, 0.50, 0.40)),
        ("0603", (1.60, 0.80, 0.55)),
        ("0805", (2.00, 1.25, 0.80)),
        ("1206", (3.20, 1.60, 0.95)),
    ):
        if key in tokens:
            preset_dims = dims
            break

    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    span_x = max_x - min_x
    span_y = max_y - min_y

    if preset_dims is not None:
        nom_l, nom_w, nom_h = preset_dims
    else:
        nom_l = max(1.0, max(span_x, span_y) * 0.85)
        nom_w = max(0.5, min(span_x, span_y) * 0.85)
        nom_h = default_height

    bw = _attr_positive_float(comp, "body_width_mm")
    bl = _attr_positive_float(comp, "body_length_mm")
    h_override = _attr_positive_float(comp, "height_mm")
    total_h = h_override if h_override is not None else nom_h

    if len(comp.pads) >= 2:
        dx = abs(comp.pads[1].x - comp.pads[0].x)
        dy = abs(comp.pads[1].y - comp.pads[0].y)
        horizontal = dx >= dy
    else:
        horizontal = span_x >= span_y

    if horizontal:
        eff_x = bl if bl is not None else (bw if bw is not None else nom_l)
        eff_y = bw if (bl is not None and bw is not None) else nom_w
        cap_len = max(0.18, eff_x * 0.22)
        mid_len = max(0.20, eff_x - 2.0 * cap_len)
        body_poly = _rect_poly(cx, cy, mid_len, eff_y)
        cap1_poly = _rect_poly(cx - (mid_len * 0.5 + cap_len * 0.5), cy, cap_len, eff_y + 0.02)
        cap2_poly = _rect_poly(cx + (mid_len * 0.5 + cap_len * 0.5), cy, cap_len, eff_y + 0.02)
    else:
        eff_x = bw if bw is not None else nom_w
        eff_y = bl if bl is not None else nom_l
        cap_len = max(0.18, eff_y * 0.22)
        mid_len = max(0.20, eff_y - 2.0 * cap_len)
        body_poly = _rect_poly(cx, cy, eff_x, mid_len)
        cap1_poly = _rect_poly(cx, cy - (mid_len * 0.5 + cap_len * 0.5), eff_x + 0.02, cap_len)
        cap2_poly = _rect_poly(cx, cy + (mid_len * 0.5 + cap_len * 0.5), eff_x + 0.02, cap_len)

    z0 = base_standoff
    z1 = max(z0 + 0.10, total_h)
    parts = [
        Component3DPart(
            part_role="body",
            geometry_kind="prism",
            polygon_2d=body_poly,
            z_min=z0,
            z_max=z1,
            color_key=_chip_color_key(comp),
        ),
        Component3DPart(
            part_role="endcap_1",
            geometry_kind="prism",
            polygon_2d=cap1_poly,
            z_min=z0,
            z_max=z1,
            color_key="metal_silver",
        ),
        Component3DPart(
            part_role="endcap_2",
            geometry_kind="prism",
            polygon_2d=cap2_poly,
            z_min=z0,
            z_max=z1,
            color_key="metal_silver",
        ),
    ]
    std_poly = _rect_poly(cx, cy, span_x + 0.40, span_y + 0.40)
    return parts, z1, std_poly


def _build_sod123_parts(
    comp: PCB_PrimitiveComponent,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    horizontal = (max_x - min_x) >= (max_y - min_y)

    bw = _attr_positive_float(comp, "body_width_mm") or (2.70 if horizontal else 1.60)
    bl = _attr_positive_float(comp, "body_length_mm") or (1.60 if horizontal else 2.70)
    if not horizontal and _attr_positive_float(comp, "body_width_mm") is None:
        bw, bl = 1.60, 2.70
    standoff = _attr_non_negative_float(comp, "standoff_mm")
    z0 = standoff if standoff is not None else max(0.05, base_standoff)
    z1 = max(z0 + 0.25, _attr_positive_float(comp, "height_mm") or 1.10)

    parts = [
        Component3DPart(
            part_role="body",
            geometry_kind="prism",
            polygon_2d=_chamfered_rect_poly(cx, cy, bw, bl, 0.30, _pin1_corner(comp.pads, cx, cy)),
            z_min=z0,
            z_max=z1,
            color_key="ic_epoxy",
        )
    ]
    for idx, pad in enumerate(comp.pads, start=1):
        parts.append(
            _make_gull_wing_or_tab_part(
                f"lead_{idx}", cx, cy, bw, bl, pad, z0, z1, color_key="metal_silver"
            )
        )
    std_poly = _rect_poly(cx, cy, (max_x - min_x) + 0.40, (max_y - min_y) + 0.40)
    return parts, z1, std_poly


def _build_led_parts(
    comp: PCB_PrimitiveComponent,
    default_height: float,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    tokens = f"{comp.name} {comp.footprint_uuid}".upper()
    nom_l, nom_w, nom_h = (2.00, 1.25, 0.80) if "0805" in tokens else (1.60, 0.80, 0.65)
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    horizontal = (max_x - min_x) >= (max_y - min_y)

    bw = _attr_positive_float(comp, "body_width_mm") or (nom_l if horizontal else nom_w)
    bl = _attr_positive_float(comp, "body_length_mm") or (nom_w if horizontal else nom_l)
    total_h = _attr_positive_float(comp, "height_mm") or (nom_h if nom_h > 0 else default_height)
    z0 = base_standoff
    z_base_top = z0 + max(0.15, total_h * 0.38)
    z1 = max(z_base_top + 0.15, total_h)

    lens_w = max(0.30, bw * 0.65)
    lens_l = max(0.30, bl * 0.78)
    parts = [
        Component3DPart(
            part_role="base",
            geometry_kind="prism",
            polygon_2d=_chamfered_rect_poly(cx, cy, bw, bl, 0.15, _pin1_corner(comp.pads, cx, cy)),
            z_min=z0,
            z_max=z_base_top,
            color_key="led_base",
        ),
        Component3DPart(
            part_role="lens",
            geometry_kind="prism",
            polygon_2d=_rect_poly(cx, cy, lens_w, lens_l),
            z_min=z_base_top,
            z_max=z1,
            color_key=_led_color_key(comp),
        ),
    ]
    for idx, pad in enumerate(comp.pads, start=1):
        pw, ph = _pad_world_dims(pad)
        parts.append(
            Component3DPart(
                part_role=f"endcap_{idx}",
                geometry_kind="prism",
                polygon_2d=_rect_poly(pad.x, pad.y, min(pw * 0.7, bw * 0.25), min(ph * 0.9, bl)),
                z_min=z0,
                z_max=z_base_top,
                color_key="metal_gold",
            )
        )
    std_poly = _rect_poly(cx, cy, (max_x - min_x) + 0.40, (max_y - min_y) + 0.40)
    return parts, z1, std_poly


def _build_sot23_parts(
    comp: PCB_PrimitiveComponent,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    span_x = max_x - min_x
    span_y = max_y - min_y
    n_pads = len(comp.pads)
    nom_w, nom_h = (2.90, 1.30) if n_pads <= 3 else (2.90, 1.60)
    if span_y > span_x:
        nom_w, nom_h = nom_h, nom_w

    bw = _attr_positive_float(comp, "body_width_mm") or min(nom_w, max(1.4, span_x + 0.2))
    bl = _attr_positive_float(comp, "body_length_mm") or min(nom_h, max(1.0, span_y - 0.9))
    standoff = _attr_non_negative_float(comp, "standoff_mm")
    z0 = standoff if standoff is not None else max(0.08, base_standoff)
    z1 = max(z0 + 0.30, _attr_positive_float(comp, "height_mm") or 1.10)

    corner = _pin1_corner(comp.pads, cx, cy)
    parts = [
        Component3DPart(
            part_role="body",
            geometry_kind="prism",
            polygon_2d=_chamfered_rect_poly(cx, cy, bw, bl, 0.30, corner),
            z_min=z0,
            z_max=z1,
            color_key="ic_epoxy",
        )
    ]
    for idx, pad in enumerate(comp.pads, start=1):
        parts.append(
            _make_gull_wing_or_tab_part(
                f"lead_{idx}", cx, cy, bw, bl, pad, z0, z1, color_key="metal_silver"
            )
        )
    std_poly = _chamfered_rect_poly(cx, cy, span_x + 0.40, span_y + 0.40, 0.35, corner)
    return parts, z1, std_poly


def _build_sot223_parts(
    comp: PCB_PrimitiveComponent,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    span_x = max_x - min_x
    span_y = max_y - min_y

    if comp.pads:
        tab_pad = max(comp.pads, key=lambda p: p.width * p.height)
        other_pads = [p for p in comp.pads if p is not tab_pad]
    else:
        tab_pad = None
        other_pads = []

    if tab_pad is not None and other_pads:
        avg_ox = sum(p.x for p in other_pads) / len(other_pads)
        avg_oy = sum(p.y for p in other_pads) / len(other_pads)
        cx = (tab_pad.x + avg_ox) * 0.5
        cy = (tab_pad.y + avg_oy) * 0.5
        vertical_leads = abs(tab_pad.y - avg_oy) >= abs(tab_pad.x - avg_ox)
    else:
        cx = (min_x + max_x) * 0.5
        cy = (min_y + max_y) * 0.5
        vertical_leads = span_y >= span_x

    bw = _attr_positive_float(comp, "body_width_mm") or (6.50 if vertical_leads else 3.50)
    bl = _attr_positive_float(comp, "body_length_mm") or (3.50 if vertical_leads else 6.50)
    standoff = _attr_non_negative_float(comp, "standoff_mm")
    z0 = standoff if standoff is not None else max(0.05, base_standoff)
    z1 = max(z0 + 0.40, _attr_positive_float(comp, "height_mm") or 1.70)

    corner = _pin1_corner(comp.pads, cx, cy)
    parts = [
        Component3DPart(
            part_role="body",
            geometry_kind="prism",
            polygon_2d=_chamfered_rect_poly(cx, cy, bw, bl, 0.45, corner),
            z_min=z0,
            z_max=z1,
            color_key="ic_epoxy",
        )
    ]

    if tab_pad is not None:
        tw, th = _pad_world_dims(tab_pad)
        # Span thermal tab from body edge to outer edge of tab pad
        if vertical_leads:
            sign = 1.0 if tab_pad.y >= cy else -1.0
            body_edge = cy + sign * (bl * 0.5)
            outer_edge = tab_pad.y + sign * (th * 0.45)
            tab_min_y = min(body_edge, outer_edge)
            tab_max_y = max(body_edge, outer_edge)
            tab_poly = _rect_poly(
                tab_pad.x,
                (tab_min_y + tab_max_y) * 0.5,
                max(0.8, tw * 0.95),
                max(0.4, tab_max_y - tab_min_y),
            )
        else:
            sign = 1.0 if tab_pad.x >= cx else -1.0
            body_edge = cx + sign * (bw * 0.5)
            outer_edge = tab_pad.x + sign * (tw * 0.45)
            tab_min_x = min(body_edge, outer_edge)
            tab_max_x = max(body_edge, outer_edge)
            tab_poly = _rect_poly(
                (tab_min_x + tab_max_x) * 0.5,
                tab_pad.y,
                max(0.4, tab_max_x - tab_min_x),
                max(0.8, th * 0.95),
            )
        parts.append(
            Component3DPart(
                part_role="thermal_tab",
                geometry_kind="prism",
                polygon_2d=tab_poly,
                z_min=0.0,
                z_max=max(0.28, z0 + 0.25),
                color_key="metal_silver",
            )
        )

    for idx, pad in enumerate(other_pads, start=1):
        parts.append(
            _make_gull_wing_or_tab_part(
                f"lead_{idx}", cx, cy, bw, bl, pad, z0, z1, color_key="metal_silver"
            )
        )

    std_poly = _chamfered_rect_poly(
        (min_x + max_x) * 0.5,
        (min_y + max_y) * 0.5,
        span_x + 0.40,
        span_y + 0.40,
        0.50,
        corner,
    )
    return parts, z1, std_poly


def _build_soic_tssop_parts(
    comp: PCB_PrimitiveComponent,
    family: str,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    span_x = max_x - min_x
    span_y = max_y - min_y

    is_tssop = family == "tssop"
    nom_h = 1.10 if is_tssop else 1.75
    standoff = _attr_non_negative_float(comp, "standoff_mm")
    z0 = standoff if standoff is not None else (0.08 if is_tssop else 0.10)
    z0 = max(z0, base_standoff)
    z1 = max(z0 + 0.35, _attr_positive_float(comp, "height_mm") or nom_h)

    # Detect whether two rows sit along left/right (vertical body) or top/bottom
    x_spread = max((abs(p.x - cx) for p in comp.pads), default=1.0)
    y_spread = max((abs(p.y - cy) for p in comp.pads), default=1.0)
    two_cols = True
    if comp.pads:
        left_right = sum(1 for p in comp.pads if abs(p.x - cx) > 0.4 * x_spread)
        top_bot = sum(1 for p in comp.pads if abs(p.y - cy) > 0.4 * y_spread)
        if top_bot > left_right and len(comp.pads) >= 4:
            two_cols = False

    if two_cols:
        inner_half = min(
            (abs(p.x - cx) - _pad_world_dims(p)[0] * 0.5 for p in comp.pads if abs(p.x - cx) > 0.2),
            default=1.8,
        )
        default_bw = max(1.6, min(3.9 if not is_tssop else 4.4, max(1.6, inner_half * 2.0 + 0.10)))
        default_bl = max(2.0, span_y + 0.35)
    else:
        inner_half = min(
            (abs(p.y - cy) - _pad_world_dims(p)[1] * 0.5 for p in comp.pads if abs(p.y - cy) > 0.2),
            default=1.8,
        )
        default_bl = max(1.6, min(3.9 if not is_tssop else 4.4, max(1.6, inner_half * 2.0 + 0.10)))
        default_bw = max(2.0, span_x + 0.35)

    bw = _attr_positive_float(comp, "body_width_mm") or default_bw
    bl = _attr_positive_float(comp, "body_length_mm") or default_bl
    corner = _pin1_corner(comp.pads, cx, cy)

    parts = [
        Component3DPart(
            part_role="body",
            geometry_kind="prism",
            polygon_2d=_chamfered_rect_poly(cx, cy, bw, bl, 0.45, corner),
            z_min=z0,
            z_max=z1,
            color_key="ic_epoxy",
        )
    ]
    for idx, pad in enumerate(comp.pads, start=1):
        parts.append(
            _make_gull_wing_or_tab_part(
                f"lead_{idx}", cx, cy, bw, bl, pad, z0, z1, color_key="metal_silver"
            )
        )
    std_poly = _chamfered_rect_poly(cx, cy, span_x + 0.40, span_y + 0.40, 0.55, corner)
    return parts, z1, std_poly


def _build_qfn_parts(
    comp: PCB_PrimitiveComponent,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    ep_pads = [p for p in comp.pads if p.pad_number.strip().upper() in ("EP", "PAD", "EXP")]
    perim_pads = [p for p in comp.pads if p not in ep_pads]
    target_pads = perim_pads if perim_pads else comp.pads

    min_x, min_y, max_x, max_y = _pads_bbox(target_pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    span_x = max_x - min_x
    span_y = max_y - min_y

    # QFN body is roughly bounded by perimeter pad centers (pads sit slightly proud of body edge)
    if perim_pads:
        p_xs = [p.x for p in perim_pads]
        p_ys = [p.y for p in perim_pads]
        ring_w = max(1.5, max(p_xs) - min(p_xs))
        ring_h = max(1.5, max(p_ys) - min(p_ys))
    else:
        ring_w = max(2.0, span_x - 0.5)
        ring_h = max(2.0, span_y - 0.5)

    bw = _attr_positive_float(comp, "body_width_mm") or ring_w
    bl = _attr_positive_float(comp, "body_length_mm") or ring_h
    standoff = _attr_non_negative_float(comp, "standoff_mm")
    z0 = standoff if standoff is not None else max(0.02, base_standoff)
    z1 = max(z0 + 0.25, _attr_positive_float(comp, "height_mm") or 0.90)

    corner = _pin1_corner(target_pads, cx, cy)
    parts = [
        Component3DPart(
            part_role="body",
            geometry_kind="prism",
            polygon_2d=_chamfered_rect_poly(cx, cy, bw, bl, 0.35, corner),
            z_min=z0,
            z_max=z1,
            color_key="ic_epoxy",
        )
    ]

    for idx, pad in enumerate(perim_pads, start=1):
        pw, ph = _pad_world_dims(pad)
        parts.append(
            Component3DPart(
                part_role=f"lead_{idx}",
                geometry_kind="prism",
                polygon_2d=_rect_poly(pad.x, pad.y, max(0.15, pw * 0.9), max(0.15, ph * 0.9)),
                z_min=0.0,
                z_max=min(0.22, z0 + 0.18),
                color_key="metal_silver",
            )
        )
    for idx, ep in enumerate(ep_pads, start=1):
        pw, ph = _pad_world_dims(ep)
        parts.append(
            Component3DPart(
                part_role=f"exposed_pad_{idx}",
                geometry_kind="prism",
                polygon_2d=_rect_poly(ep.x, ep.y, pw, ph),
                z_min=0.0,
                z_max=max(0.08, z0 + 0.04),
                color_key="metal_gold",
            )
        )

    std_poly = _chamfered_rect_poly(cx, cy, span_x + 0.40, span_y + 0.40, 0.45, corner)
    return parts, z1, std_poly


def _build_lqfp_parts(
    comp: PCB_PrimitiveComponent,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    span_x = max_x - min_x
    span_y = max_y - min_y

    inner_x = min(
        (abs(p.x - cx) - _pad_world_dims(p)[0] * 0.5 for p in comp.pads if abs(p.x - cx) > 0.35 * span_x),
        default=max(2.0, span_x * 0.35),
    )
    inner_y = min(
        (abs(p.y - cy) - _pad_world_dims(p)[1] * 0.5 for p in comp.pads if abs(p.y - cy) > 0.35 * span_y),
        default=max(2.0, span_y * 0.35),
    )
    bw = _attr_positive_float(comp, "body_width_mm") or max(2.5, inner_x * 2.0 + 0.15)
    bl = _attr_positive_float(comp, "body_length_mm") or max(2.5, inner_y * 2.0 + 0.15)

    standoff = _attr_non_negative_float(comp, "standoff_mm")
    z0 = standoff if standoff is not None else max(0.10, base_standoff)
    z1 = max(z0 + 0.40, _attr_positive_float(comp, "height_mm") or 1.60)

    corner = _pin1_corner(comp.pads, cx, cy)
    parts = [
        Component3DPart(
            part_role="body",
            geometry_kind="prism",
            polygon_2d=_chamfered_rect_poly(cx, cy, bw, bl, 0.70, corner),
            z_min=z0,
            z_max=z1,
            color_key="ic_epoxy",
        )
    ]
    for idx, pad in enumerate(comp.pads, start=1):
        parts.append(
            _make_gull_wing_or_tab_part(
                f"lead_{idx}", cx, cy, bw, bl, pad, z0, z1, color_key="metal_silver"
            )
        )
    std_poly = _chamfered_rect_poly(cx, cy, span_x + 0.40, span_y + 0.40, 0.80, corner)
    return parts, z1, std_poly


def _build_dip_parts(
    comp: PCB_PrimitiveComponent,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    span_x = max_x - min_x
    span_y = max_y - min_y

    vertical_rows = span_y >= span_x
    bw = _attr_positive_float(comp, "body_width_mm") or (
        max(3.5, span_x - 1.2) if vertical_rows else span_x + 0.8
    )
    bl = _attr_positive_float(comp, "body_length_mm") or (
        span_y + 0.8 if vertical_rows else max(3.5, span_y - 1.2)
    )

    standoff = _attr_non_negative_float(comp, "standoff_mm")
    z0 = standoff if standoff is not None else max(0.40, base_standoff)
    z1 = max(z0 + 1.00, _attr_positive_float(comp, "height_mm") or 3.60)
    protrusion = _attr_positive_float(comp, "pin_protrusion_mm") or 2.50

    p1 = _pin1_pad(comp.pads)
    if vertical_rows:
        notch_end: Literal["top", "bottom", "left", "right"] = (
            "bottom" if (p1 is not None and p1.y < cy) else "top"
        )
    else:
        notch_end = "right" if (p1 is not None and p1.x > cx) else "left"

    parts = [
        Component3DPart(
            part_role="body",
            geometry_kind="prism",
            polygon_2d=_notched_dip_poly(cx, cy, bw, bl, notch_end=notch_end),
            z_min=z0,
            z_max=z1,
            color_key="ic_epoxy",
        )
    ]

    for idx, pad in enumerate(comp.pads, start=1):
        pin_r = min(0.32, max(0.18, (pad.drill_diameter or 0.8) * 0.32))
        parts.append(
            Component3DPart(
                part_role=f"pin_{idx}",
                geometry_kind="cylinder",
                center_xy=Point2D(x=pad.x, y=pad.y),
                radius=pin_r,
                z_min=0.0,
                z_max=max(0.60, z0 + 0.35),
                protrudes_through_board=(pad.pad_type == PadType.THT),
                protrusion_mm=protrusion if pad.pad_type == PadType.THT else 0.0,
                color_key="metal_silver",
            )
        )
        # Horizontal shoulder bridge from body side to pin top
        if vertical_rows:
            sign = 1.0 if pad.x >= cx else -1.0
            bx = cx + sign * (bw * 0.5)
            sh_cx = (bx + pad.x) * 0.5
            sh_w = max(0.25, abs(pad.x - bx) + pin_r)
            sh_poly = _rect_poly(sh_cx, pad.y, sh_w, 0.55)
        else:
            sign = 1.0 if pad.y >= cy else -1.0
            by = cy + sign * (bl * 0.5)
            sh_cy = (by + pad.y) * 0.5
            sh_h = max(0.25, abs(pad.y - by) + pin_r)
            sh_poly = _rect_poly(pad.x, sh_cy, 0.55, sh_h)
        parts.append(
            Component3DPart(
                part_role=f"shoulder_{idx}",
                geometry_kind="prism",
                polygon_2d=sh_poly,
                z_min=z0 + 0.25,
                z_max=z0 + 0.55,
                color_key="metal_silver",
            )
        )

    std_poly = _chamfered_rect_poly(
        cx, cy, span_x + 0.40, span_y + 0.40, 0.65, _pin1_corner(comp.pads, cx, cy)
    )
    return parts, z1, std_poly


def _build_header_parts(
    comp: PCB_PrimitiveComponent,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    span_x = max_x - min_x
    span_y = max_y - min_y

    # Anchor insulator directly to actual pad span (+0.84 mm wraps 1.70 mm pads to 2.54 mm width)
    bw = _attr_positive_float(comp, "body_width_mm") or max(2.54, span_x + 0.84)
    bl = _attr_positive_float(comp, "body_length_mm") or max(2.54, span_y + 0.84)

    z0 = base_standoff
    pin_top = max(z0 + 3.00, _attr_positive_float(comp, "height_mm") or 8.50)
    ins_top = min(pin_top - 0.50, z0 + 2.54)
    protrusion = _attr_positive_float(comp, "pin_protrusion_mm") or 2.50

    parts = [
        Component3DPart(
            part_role="insulator",
            geometry_kind="prism",
            polygon_2d=_rect_poly(cx, cy, bw, bl),
            z_min=z0,
            z_max=ins_top,
            color_key="ic_epoxy",
        )
    ]
    for idx, pad in enumerate(comp.pads, start=1):
        pin_r = 0.32
        parts.append(
            Component3DPart(
                part_role=f"pin_{idx}",
                geometry_kind="cylinder",
                center_xy=Point2D(x=pad.x, y=pad.y),
                radius=pin_r,
                z_min=0.0,
                z_max=pin_top,
                protrudes_through_board=(pad.pad_type == PadType.THT),
                protrusion_mm=protrusion if pad.pad_type == PadType.THT else 0.0,
                color_key="metal_gold",
            )
        )
    std_poly = _rect_poly(cx, cy, span_x + 0.40, span_y + 0.40)
    return parts, pin_top, std_poly


def _build_usb_c_parts(
    comp: PCB_PrimitiveComponent,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    pad_cx = (min_x + max_x) * 0.5
    pad_cy = (min_y + max_y) * 0.5
    span_x = max_x - min_x
    span_y = max_y - min_y

    horizontal_row = span_x >= span_y
    shell_w = _attr_positive_float(comp, "body_width_mm") or (8.94 if horizontal_row else 7.30)
    shell_l = _attr_positive_float(comp, "body_length_mm") or (7.30 if horizontal_row else 8.94)
    z0 = base_standoff
    z1 = max(z0 + 1.00, _attr_positive_float(comp, "height_mm") or 3.20)

    if horizontal_row:
        # Extend receptacle away from rear SMD pad row toward board edge (-y when pad_cy >= 0)
        ext_dir = -1.0 if pad_cy >= 0.0 else 1.0
        rear_edge = pad_cy + (-ext_dir) * (span_y * 0.30)
        shell_cy = rear_edge + ext_dir * (shell_l * 0.5)
        shell_cx = pad_cx
        tongue_w = max(2.0, shell_w * 0.72)
        tongue_l = max(2.0, shell_l * 0.62)
        tongue_cx = shell_cx
        tongue_cy = shell_cy + ext_dir * (shell_l * 0.12)
    else:
        ext_dir = -1.0 if pad_cx >= 0.0 else 1.0
        rear_edge = pad_cx + (-ext_dir) * (span_x * 0.30)
        shell_cx = rear_edge + ext_dir * (shell_w * 0.5)
        shell_cy = pad_cy
        tongue_w = max(2.0, shell_w * 0.62)
        tongue_l = max(2.0, shell_l * 0.72)
        tongue_cx = shell_cx + ext_dir * (shell_w * 0.12)
        tongue_cy = shell_cy

    # Octagonal chamfered receptacle shield
    hw = shell_w * 0.5
    hh = shell_l * 0.5
    c = 0.75
    shell_poly = [
        Point2D(x=shell_cx - hw + c, y=shell_cy - hh),
        Point2D(x=shell_cx + hw - c, y=shell_cy - hh),
        Point2D(x=shell_cx + hw, y=shell_cy - hh + c),
        Point2D(x=shell_cx + hw, y=shell_cy + hh - c),
        Point2D(x=shell_cx + hw - c, y=shell_cy + hh),
        Point2D(x=shell_cx - hw + c, y=shell_cy + hh),
        Point2D(x=shell_cx - hw, y=shell_cy + hh - c),
        Point2D(x=shell_cx - hw, y=shell_cy - hh + c),
    ]
    parts = [
        Component3DPart(
            part_role="shell",
            geometry_kind="prism",
            polygon_2d=shell_poly,
            z_min=z0,
            z_max=z1,
            color_key="metal_silver",
        ),
        Component3DPart(
            part_role="tongue",
            geometry_kind="prism",
            polygon_2d=_rect_poly(tongue_cx, tongue_cy, tongue_w, tongue_l),
            z_min=z0 + (z1 - z0) * 0.34,
            z_max=z0 + (z1 - z0) * 0.58,
            color_key="ic_epoxy",
        ),
    ]
    for idx, pad in enumerate(comp.pads, start=1):
        pw, ph = _pad_world_dims(pad)
        parts.append(
            Component3DPart(
                part_role=f"lead_{idx}",
                geometry_kind="prism",
                polygon_2d=_rect_poly(pad.x, pad.y, max(0.16, pw * 0.85), max(0.16, ph * 0.85)),
                z_min=0.0,
                z_max=z0 + 0.30,
                color_key="metal_gold",
            )
        )
    std_poly = _rect_poly(pad_cx, pad_cy, span_x + 0.40, span_y + 0.40)
    return parts, z1, std_poly


def _build_xtal_parts(
    comp: PCB_PrimitiveComponent,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    span_x = max_x - min_x
    span_y = max_y - min_y

    bw = _attr_positive_float(comp, "body_width_mm") or min(3.20, max(1.60, span_x - 0.30))
    bl = _attr_positive_float(comp, "body_length_mm") or min(2.50, max(1.20, span_y - 0.25))
    z0 = base_standoff
    z_total = max(z0 + 0.40, _attr_positive_float(comp, "height_mm") or 0.85)
    z_mid = z0 + (z_total - z0) * 0.52

    corner = _pin1_corner(comp.pads, cx, cy)
    parts = [
        Component3DPart(
            part_role="base",
            geometry_kind="prism",
            polygon_2d=_rect_poly(cx, cy, bw, bl),
            z_min=z0,
            z_max=z_mid,
            color_key="ceramic_tan",
        ),
        Component3DPart(
            part_role="lid",
            geometry_kind="prism",
            polygon_2d=_chamfered_rect_poly(cx, cy, bw * 0.90, bl * 0.88, 0.25, corner),
            z_min=z_mid,
            z_max=z_total,
            color_key="metal_silver",
        ),
    ]
    for idx, pad in enumerate(comp.pads, start=1):
        pw, ph = _pad_world_dims(pad)
        parts.append(
            Component3DPart(
                part_role=f"pad_contact_{idx}",
                geometry_kind="prism",
                polygon_2d=_rect_poly(pad.x, pad.y, max(0.20, pw * 0.85), max(0.20, ph * 0.85)),
                z_min=0.0,
                z_max=max(0.12, z0 + 0.10),
                color_key="metal_gold",
            )
        )
    std_poly = _rect_poly(cx, cy, span_x + 0.40, span_y + 0.40)
    return parts, z_total, std_poly


def _build_tact_switch_parts(
    comp: PCB_PrimitiveComponent,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    span_x = max_x - min_x
    span_y = max_y - min_y

    bw = _attr_positive_float(comp, "body_width_mm") or max(3.60, min(5.20, span_x * 0.82))
    bl = _attr_positive_float(comp, "body_length_mm") or max(3.20, min(5.20, span_y + 1.80))
    z0 = base_standoff
    z_total = max(z0 + 1.20, _attr_positive_float(comp, "height_mm") or 2.50)
    z_base = z0 + (z_total - z0) * 0.60
    z_cover = z0 + (z_total - z0) * 0.68
    act_r = min(1.15, min(bw, bl) * 0.30)

    parts = [
        Component3DPart(
            part_role="body",
            geometry_kind="prism",
            polygon_2d=_rect_poly(cx, cy, bw, bl),
            z_min=z0,
            z_max=z_base,
            color_key="ic_epoxy",
        ),
        Component3DPart(
            part_role="cover_plate",
            geometry_kind="prism",
            polygon_2d=_rect_poly(cx, cy, bw * 0.96, bl * 0.96),
            z_min=z_base,
            z_max=z_cover,
            color_key="metal_silver",
        ),
        Component3DPart(
            part_role="actuator",
            geometry_kind="cylinder",
            center_xy=Point2D(x=cx, y=cy),
            radius=act_r,
            z_min=z_cover,
            z_max=z_total,
            color_key="tact_cap",
        ),
    ]
    for idx, pad in enumerate(comp.pads, start=1):
        pw, ph = _pad_world_dims(pad)
        parts.append(
            Component3DPart(
                part_role=f"lead_{idx}",
                geometry_kind="prism",
                polygon_2d=_rect_poly(pad.x, pad.y, max(0.30, pw * 0.85), max(0.30, ph * 0.70)),
                z_min=0.0,
                z_max=z0 + 0.25,
                color_key="metal_silver",
            )
        )
    std_poly = _rect_poly(cx, cy, span_x + 0.40, span_y + 0.40)
    return parts, z_total, std_poly


def _build_radial_or_cylinder_parts(
    comp: PCB_PrimitiveComponent,
    default_height: float,
    base_standoff: float,
    *,
    is_explicit_cylinder: bool,
) -> tuple[list[Component3DPart], float, list[Point2D], bool, Point2D, float]:
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    span_x = max_x - min_x
    span_y = max_y - min_y

    bw = _attr_positive_float(comp, "body_width_mm")
    bl = _attr_positive_float(comp, "body_length_mm")
    if bw is not None and bl is not None:
        radius = min(bw, bl) * 0.5
    elif bw is not None:
        radius = bw * 0.5
    else:
        radius = max(1.25, max(span_x, span_y) * 0.5 + 0.4)

    z0 = base_standoff
    z_total = max(z0 + 0.50, _attr_positive_float(comp, "height_mm") or max(default_height, 5.0))
    protrusion = _attr_positive_float(comp, "pin_protrusion_mm") or 2.50

    has_tht = any(p.pad_type == PadType.THT for p in comp.pads)
    if is_explicit_cylinder:
        parts = [
            Component3DPart(
                part_role="body",
                geometry_kind="cylinder",
                center_xy=Point2D(x=cx, y=cy),
                radius=radius,
                z_min=z0,
                z_max=z_total,
                color_key="radial_cap",
            )
        ]
    else:
        base_top = min(z_total - 0.50, z0 + 0.45)
        parts = [
            Component3DPart(
                part_role="base",
                geometry_kind="prism",
                polygon_2d=_chamfered_rect_poly(cx, cy, radius * 2.05, radius * 2.05, 0.45, "top_left"),
                z_min=z0,
                z_max=base_top,
                color_key="ic_epoxy",
            ),
            Component3DPart(
                part_role="body",
                geometry_kind="cylinder",
                center_xy=Point2D(x=cx, y=cy),
                radius=radius,
                z_min=base_top,
                z_max=z_total,
                color_key="radial_cap",
            ),
        ]

    for idx, pad in enumerate(comp.pads, start=1):
        if pad.pad_type == PadType.THT:
            pin_r = min(0.35, max(0.18, (pad.drill_diameter or 0.8) * 0.35))
            parts.append(
                Component3DPart(
                    part_role=f"pin_{idx}",
                    geometry_kind="cylinder",
                    center_xy=Point2D(x=pad.x, y=pad.y),
                    radius=pin_r,
                    z_min=0.0,
                    z_max=max(0.40, z0 + 0.30),
                    protrudes_through_board=has_tht,
                    protrusion_mm=protrusion,
                    color_key="metal_silver",
                )
            )
        else:
            pw, ph = _pad_world_dims(pad)
            parts.append(
                Component3DPart(
                    part_role=f"lead_{idx}",
                    geometry_kind="prism",
                    polygon_2d=_rect_poly(pad.x, pad.y, pw * 0.8, ph * 0.8),
                    z_min=0.0,
                    z_max=z0 + 0.25,
                    color_key="metal_silver",
                )
            )

    std_poly = _rect_poly(cx, cy, radius * 2.0, radius * 2.0)
    return parts, z_total, std_poly, True, Point2D(x=cx, y=cy), radius


def _build_fallback_parts(
    comp: PCB_PrimitiveComponent,
    default_height: float,
    base_standoff: float,
) -> tuple[list[Component3DPart], float, list[Point2D]]:
    min_x, min_y, max_x, max_y = _pads_bbox(comp.pads)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    span_x = max_x - min_x
    span_y = max_y - min_y

    z_total = _attr_positive_float(comp, "height_mm") or default_height
    protrusion = _attr_positive_float(comp, "pin_protrusion_mm") or 2.50

    if not comp.pads:
        bw = _attr_positive_float(comp, "body_width_mm") or 2.0
        bl = _attr_positive_float(comp, "body_length_mm") or 2.0
        z0 = base_standoff
        z1 = max(z0 + 0.20, z_total)
        poly = _chamfered_rect_poly(cx, cy, bw, bl, 0.30, "top_left")
        return (
            [
                Component3DPart(
                    part_role="body",
                    geometry_kind="prism",
                    polygon_2d=poly,
                    z_min=z0,
                    z_max=z1,
                    color_key="ic_epoxy",
                )
            ],
            z1,
            poly,
        )

    has_tht = any(p.pad_type == PadType.THT for p in comp.pads)
    if has_tht:
        bw = _attr_positive_float(comp, "body_width_mm") or (span_x + 0.40)
        bl = _attr_positive_float(comp, "body_length_mm") or (span_y + 0.40)
        z0 = base_standoff
        z1 = max(z0 + 0.40, z_total)
        corner = _pin1_corner(comp.pads, cx, cy)
        parts = [
            Component3DPart(
                part_role="body",
                geometry_kind="prism",
                polygon_2d=_chamfered_rect_poly(cx, cy, bw, bl, 0.40, corner),
                z_min=z0,
                z_max=z1,
                color_key="ic_epoxy",
            )
        ]
        for idx, pad in enumerate(comp.pads, start=1):
            if pad.pad_type == PadType.THT:
                pin_r = min(0.32, max(0.18, (pad.drill_diameter or 0.8) * 0.32))
                parts.append(
                    Component3DPart(
                        part_role=f"pin_{idx}",
                        geometry_kind="cylinder",
                        center_xy=Point2D(x=pad.x, y=pad.y),
                        radius=pin_r,
                        z_min=0.0,
                        z_max=z1,
                        protrudes_through_board=True,
                        protrusion_mm=protrusion,
                        color_key="metal_gold",
                    )
                )
        std_poly = _chamfered_rect_poly(cx, cy, span_x + 0.40, span_y + 0.40, 0.40, corner)
        return parts, z1, std_poly

    # SMD pad-inferred body (shrunk inward slightly from pad extents) + individual pad leads
    bw = _attr_positive_float(comp, "body_width_mm") or max(0.60, span_x * 0.72)
    bl = _attr_positive_float(comp, "body_length_mm") or max(0.60, span_y * 0.72)
    standoff = _attr_non_negative_float(comp, "standoff_mm")
    z0 = standoff if standoff is not None else (max(0.05, base_standoff) if len(comp.pads) >= 3 else base_standoff)
    z1 = max(z0 + 0.25, z_total)
    corner = _pin1_corner(comp.pads, cx, cy)
    parts = [
        Component3DPart(
            part_role="body",
            geometry_kind="prism",
            polygon_2d=_chamfered_rect_poly(cx, cy, bw, bl, min(0.40, min(bw, bl) * 0.2), corner),
            z_min=z0,
            z_max=z1,
            color_key="ic_epoxy",
        )
    ]
    for idx, pad in enumerate(comp.pads, start=1):
        parts.append(
            _make_gull_wing_or_tab_part(
                f"lead_{idx}", cx, cy, bw, bl, pad, z0, z1, color_key="metal_silver"
            )
        )
    std_poly = (
        _chamfered_rect_poly(cx, cy, span_x + 0.40, span_y + 0.40, 0.40, corner)
        if len(comp.pads) >= 4
        else _rect_poly(cx, cy, span_x + 0.40, span_y + 0.40)
    )
    return parts, z1, std_poly


def resolve_component_3d_model(
    comp: PCB_PrimitiveComponent,
    default_height_mm: float = 1.2,
    default_standoff_mm: float = 0.0,
) -> Component3DModel:
    """Resolve parametric 3D assembly parts and standard silhouette for a PCB component."""
    base_standoff = _attr_non_negative_float(comp, "standoff_mm")
    if base_standoff is None:
        base_standoff = max(0.0, float(default_standoff_mm))

    family = _detect_package_family(comp)
    is_cyl = False
    cyl_center: Point2D | None = None
    cyl_radius: float | None = None

    if family == "chip":
        parts, total_h, std_poly = _build_chip_parts(comp, default_height_mm, base_standoff)
    elif family == "sod123":
        parts, total_h, std_poly = _build_sod123_parts(comp, base_standoff)
    elif family == "led":
        parts, total_h, std_poly = _build_led_parts(comp, default_height_mm, base_standoff)
    elif family == "sot23":
        parts, total_h, std_poly = _build_sot23_parts(comp, base_standoff)
    elif family == "sot223":
        parts, total_h, std_poly = _build_sot223_parts(comp, base_standoff)
    elif family in ("soic", "tssop"):
        parts, total_h, std_poly = _build_soic_tssop_parts(comp, family, base_standoff)
    elif family == "qfn":
        parts, total_h, std_poly = _build_qfn_parts(comp, base_standoff)
    elif family == "lqfp":
        parts, total_h, std_poly = _build_lqfp_parts(comp, base_standoff)
    elif family == "dip":
        parts, total_h, std_poly = _build_dip_parts(comp, base_standoff)
    elif family == "header":
        parts, total_h, std_poly = _build_header_parts(comp, base_standoff)
    elif family == "usb_c":
        parts, total_h, std_poly = _build_usb_c_parts(comp, base_standoff)
    elif family == "xtal":
        parts, total_h, std_poly = _build_xtal_parts(comp, base_standoff)
    elif family == "tact_switch":
        parts, total_h, std_poly = _build_tact_switch_parts(comp, base_standoff)
    elif family in ("radial_cap", "cylinder"):
        parts, total_h, std_poly, is_cyl, cyl_center, cyl_radius = _build_radial_or_cylinder_parts(
            comp,
            default_height_mm,
            base_standoff,
            is_explicit_cylinder=(family == "cylinder"),
        )
    else:
        parts, total_h, std_poly = _build_fallback_parts(comp, default_height_mm, base_standoff)

    return Component3DModel(
        package_family=family,
        total_height_mm=total_h,
        parts=parts,
        standard_polygon_2d=std_poly,
        standard_is_cylinder=is_cyl and family == "cylinder",
        standard_center_xy=cyl_center,
        standard_radius=cyl_radius,
    )


__all__ = [
    "Component3DModel",
    "Component3DPart",
    "GullWingLeadSpec",
    "STEP_COLOR_PALETTE",
    "resolve_component_3d_model",
]
