"""IPC-7351 footprint templates and 2.54 mm grid schematic symbol builder."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from jlceda.core.errors import NotFoundError, ValidationError
from jlceda.core.geometry import BBox
from jlceda.core.validation import require_non_empty_str, require_uuid
from jlceda.lib.models import (
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_Symbol,
    LIB_SymbolPin,
    PadShape,
    PadType,
    PinElectricalType,
)

SCH_GRID_MM: float = 2.54
SILKSCREEN_WIDTH_MM: float = 0.15
SILKSCREEN_PAD_MARGIN_MM: float = 0.25


def _r(value: float) -> float:
    rounded = round(float(value), 4)
    return 0.0 if rounded == 0.0 else rounded


def _silk_line(x1: float, y1: float, x2: float, y2: float) -> dict[str, Any]:
    return {
        "type": "line",
        "layer": 3,
        "x1": _r(x1),
        "y1": _r(y1),
        "x2": _r(x2),
        "y2": _r(y2),
        "width": SILKSCREEN_WIDTH_MM,
    }


def _silk_rect_lines(min_x: float, min_y: float, max_x: float, max_y: float) -> list[dict[str, Any]]:
    return [
        _silk_line(min_x, max_y, max_x, max_y),
        _silk_line(max_x, max_y, max_x, min_y),
        _silk_line(max_x, min_y, min_x, min_y),
        _silk_line(min_x, min_y, min_x, max_y),
    ]


def _compute_courtyard(
    pads: Sequence[LIB_FootprintPad],
    silkscreen: Sequence[dict[str, Any]],
    margin: float = 0.25,
) -> BBox:
    xs: list[float] = []
    ys: list[float] = []
    for pad in pads:
        hw = pad.width * 0.5
        hh = pad.height * 0.5
        xs.extend((pad.x - hw, pad.x + hw))
        ys.extend((pad.y - hh, pad.y + hh))
    for item in silkscreen:
        if item.get("type") == "line":
            half_w = float(item.get("width", SILKSCREEN_WIDTH_MM)) * 0.5
            xs.extend((float(item["x1"]) - half_w, float(item["x1"]) + half_w))
            xs.extend((float(item["x2"]) - half_w, float(item["x2"]) + half_w))
            ys.extend((float(item["y1"]) - half_w, float(item["y1"]) + half_w))
            ys.extend((float(item["y2"]) - half_w, float(item["y2"]) + half_w))
        elif item.get("type") == "poly":
            half_w = float(item.get("width", SILKSCREEN_WIDTH_MM)) * 0.5
            for pt in item.get("points", []):
                xs.extend((float(pt[0]) - half_w, float(pt[0]) + half_w))
                ys.extend((float(pt[1]) - half_w, float(pt[1]) + half_w))
    return BBox(
        min_x=_r(min(xs) - margin),
        min_y=_r(min(ys) - margin),
        max_x=_r(max(xs) + margin),
        max_y=_r(max(ys) + margin),
    )


def _build_two_pad_chip(
    *,
    fp_name: str,
    fp_uuid: str,
    pitch_half: float,
    pad_w: float,
    pad_h: float,
) -> LIB_Footprint:
    pads = [
        LIB_FootprintPad(
            pad_number="1",
            shape=PadShape.RECT,
            pad_type=PadType.SMD,
            x=_r(-pitch_half),
            y=0.0,
            width=_r(pad_w),
            height=_r(pad_h),
            layer=1,
        ),
        LIB_FootprintPad(
            pad_number="2",
            shape=PadShape.RECT,
            pad_type=PadType.SMD,
            x=_r(pitch_half),
            y=0.0,
            width=_r(pad_w),
            height=_r(pad_h),
            layer=1,
        ),
    ]
    silk_x = pitch_half + pad_w * 0.5
    silk_y = pad_h * 0.5 + SILKSCREEN_PAD_MARGIN_MM
    silkscreen = [
        _silk_line(-silk_x, silk_y, silk_x, silk_y),
        _silk_line(-silk_x, -silk_y, silk_x, -silk_y),
    ]
    return LIB_Footprint(
        uuid=fp_uuid,
        name=fp_name,
        pads=pads,
        silkscreen=silkscreen,
        courtyard=_compute_courtyard(pads, silkscreen),
    )


def _build_sot23(
    *,
    fp_name: str,
    fp_uuid: str,
    pin_count: int,
) -> LIB_Footprint:
    if pin_count == 3:
        pads = [
            LIB_FootprintPad(
                pad_number="1", shape=PadShape.RECT, pad_type=PadType.SMD,
                x=-0.95, y=-1.0, width=0.6, height=0.7, layer=1,
            ),
            LIB_FootprintPad(
                pad_number="2", shape=PadShape.RECT, pad_type=PadType.SMD,
                x=0.95, y=-1.0, width=0.6, height=0.7, layer=1,
            ),
            LIB_FootprintPad(
                pad_number="3", shape=PadShape.RECT, pad_type=PadType.SMD,
                x=0.0, y=1.0, width=0.6, height=0.7, layer=1,
            ),
        ]
        silkscreen = [
            _silk_line(-1.55, -0.4, -1.55, 0.4),
            _silk_line(1.55, -0.4, 1.55, 0.4),
            _silk_line(-1.55, -0.8, -1.55, -1.2),
        ]
    elif pin_count == 5:
        pads = [
            LIB_FootprintPad(pad_number="1", shape=PadShape.RECT, pad_type=PadType.SMD, x=-0.95, y=-1.1, width=0.6, height=0.9, layer=1),
            LIB_FootprintPad(pad_number="2", shape=PadShape.RECT, pad_type=PadType.SMD, x=0.0, y=-1.1, width=0.6, height=0.9, layer=1),
            LIB_FootprintPad(pad_number="3", shape=PadShape.RECT, pad_type=PadType.SMD, x=0.95, y=-1.1, width=0.6, height=0.9, layer=1),
            LIB_FootprintPad(pad_number="4", shape=PadShape.RECT, pad_type=PadType.SMD, x=0.95, y=1.1, width=0.6, height=0.9, layer=1),
            LIB_FootprintPad(pad_number="5", shape=PadShape.RECT, pad_type=PadType.SMD, x=-0.95, y=1.1, width=0.6, height=0.9, layer=1),
        ]
        silkscreen = [
            _silk_line(-1.55, -0.4, -1.55, 0.4),
            _silk_line(1.55, -0.4, 1.55, 0.4),
            _silk_line(-1.55, -0.8, -1.55, -1.35),
        ]
    else:
        pads = [
            LIB_FootprintPad(pad_number="1", shape=PadShape.RECT, pad_type=PadType.SMD, x=-0.95, y=-1.1, width=0.6, height=0.9, layer=1),
            LIB_FootprintPad(pad_number="2", shape=PadShape.RECT, pad_type=PadType.SMD, x=0.0, y=-1.1, width=0.6, height=0.9, layer=1),
            LIB_FootprintPad(pad_number="3", shape=PadShape.RECT, pad_type=PadType.SMD, x=0.95, y=-1.1, width=0.6, height=0.9, layer=1),
            LIB_FootprintPad(pad_number="4", shape=PadShape.RECT, pad_type=PadType.SMD, x=0.95, y=1.1, width=0.6, height=0.9, layer=1),
            LIB_FootprintPad(pad_number="5", shape=PadShape.RECT, pad_type=PadType.SMD, x=0.0, y=1.1, width=0.6, height=0.9, layer=1),
            LIB_FootprintPad(pad_number="6", shape=PadShape.RECT, pad_type=PadType.SMD, x=-0.95, y=1.1, width=0.6, height=0.9, layer=1),
        ]
        silkscreen = [
            _silk_line(-1.55, -0.4, -1.55, 0.4),
            _silk_line(1.55, -0.4, 1.55, 0.4),
            _silk_line(-1.55, -0.8, -1.55, -1.35),
        ]
    return LIB_Footprint(
        uuid=fp_uuid,
        name=fp_name,
        pads=pads,
        silkscreen=silkscreen,
        courtyard=_compute_courtyard(pads, silkscreen),
    )


def _build_sot223(*, fp_name: str, fp_uuid: str) -> LIB_Footprint:
    pads = [
        LIB_FootprintPad(pad_number="1", shape=PadShape.RECT, pad_type=PadType.SMD, x=-2.3, y=-3.1, width=1.1, height=1.8, layer=1),
        LIB_FootprintPad(pad_number="2", shape=PadShape.RECT, pad_type=PadType.SMD, x=0.0, y=-3.1, width=1.1, height=1.8, layer=1),
        LIB_FootprintPad(pad_number="3", shape=PadShape.RECT, pad_type=PadType.SMD, x=2.3, y=-3.1, width=1.1, height=1.8, layer=1),
        LIB_FootprintPad(pad_number="4", shape=PadShape.RECT, pad_type=PadType.SMD, x=0.0, y=3.1, width=3.2, height=1.8, layer=1),
    ]
    silkscreen = [
        *_silk_rect_lines(-3.4, -1.85, 3.4, 1.85),
        _silk_line(-3.4, -2.3, -3.4, -3.1),
    ]
    return LIB_Footprint(
        uuid=fp_uuid,
        name=fp_name,
        pads=pads,
        silkscreen=silkscreen,
        courtyard=_compute_courtyard(pads, silkscreen),
    )


def _build_soic_tssop(
    *,
    fp_name: str,
    fp_uuid: str,
    pin_count: int,
    pitch: float,
    row_half_span: float,
    pad_w: float,
    pad_h: float,
    body_half_w: float,
) -> LIB_Footprint:
    per_side = pin_count // 2
    half_y = (per_side - 1) * 0.5 * pitch
    pads: list[LIB_FootprintPad] = []
    for i in range(per_side):
        pads.append(
            LIB_FootprintPad(
                pad_number=str(i + 1),
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=_r(-row_half_span),
                y=_r(half_y - i * pitch),
                width=_r(pad_w),
                height=_r(pad_h),
                layer=1,
            )
        )
    for i in range(per_side):
        pads.append(
            LIB_FootprintPad(
                pad_number=str(per_side + i + 1),
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=_r(row_half_span),
                y=_r(-half_y + i * pitch),
                width=_r(pad_w),
                height=_r(pad_h),
                layer=1,
            )
        )

    silk_x = min(body_half_w, row_half_span - pad_w * 0.5 - SILKSCREEN_PAD_MARGIN_MM)
    silk_y = half_y + pad_h * 0.5 + SILKSCREEN_PAD_MARGIN_MM
    pin1_mark_x = -row_half_span - pad_w * 0.5
    silkscreen = [
        *_silk_rect_lines(-silk_x, -silk_y, silk_x, silk_y),
        _silk_line(pin1_mark_x, silk_y, -silk_x, silk_y),
    ]
    return LIB_Footprint(
        uuid=fp_uuid,
        name=fp_name,
        pads=pads,
        silkscreen=silkscreen,
        courtyard=_compute_courtyard(pads, silkscreen),
    )


def _build_qfn(
    *,
    fp_name: str,
    fp_uuid: str,
    pin_count: int,
    body_size: float,
    pitch: float,
    pad_len: float,
    pad_w: float,
    ep_size: float,
    exposed_pad: bool,
) -> LIB_Footprint:
    per_side = pin_count // 4
    ring_half = body_size * 0.5
    side_span = (per_side - 1) * 0.5 * pitch
    pads: list[LIB_FootprintPad] = []

    # Side 1: Left, top-to-bottom (pins 1 .. k)
    for i in range(per_side):
        pads.append(
            LIB_FootprintPad(
                pad_number=str(i + 1),
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=_r(-ring_half),
                y=_r(side_span - i * pitch),
                width=_r(pad_len),
                height=_r(pad_w),
                layer=1,
            )
        )
    # Side 2: Bottom, left-to-right (pins k+1 .. 2k)
    for i in range(per_side):
        pads.append(
            LIB_FootprintPad(
                pad_number=str(per_side + i + 1),
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=_r(-side_span + i * pitch),
                y=_r(-ring_half),
                width=_r(pad_w),
                height=_r(pad_len),
                layer=1,
            )
        )
    # Side 3: Right, bottom-to-top (pins 2k+1 .. 3k)
    for i in range(per_side):
        pads.append(
            LIB_FootprintPad(
                pad_number=str(2 * per_side + i + 1),
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=_r(ring_half),
                y=_r(-side_span + i * pitch),
                width=_r(pad_len),
                height=_r(pad_w),
                layer=1,
            )
        )
    # Side 4: Top, right-to-left (pins 3k+1 .. 4k)
    for i in range(per_side):
        pads.append(
            LIB_FootprintPad(
                pad_number=str(3 * per_side + i + 1),
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=_r(side_span - i * pitch),
                y=_r(ring_half),
                width=_r(pad_w),
                height=_r(pad_len),
                layer=1,
            )
        )

    if exposed_pad:
        pads.append(
            LIB_FootprintPad(
                pad_number="EP",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=0.0,
                y=0.0,
                width=_r(ep_size),
                height=_r(ep_size),
                layer=1,
            )
        )

    corner = ring_half + pad_len * 0.5 + SILKSCREEN_PAD_MARGIN_MM
    arm = 0.45
    silkscreen = [
        # Top-left corner + Pin 1 chamfer indicator
        _silk_line(-corner, corner - arm, -corner, corner),
        _silk_line(-corner, corner, -corner + arm, corner),
        _silk_line(-corner - 0.25, corner, -corner, corner + 0.25),
        # Bottom-left corner
        _silk_line(-corner, -corner + arm, -corner, -corner),
        _silk_line(-corner, -corner, -corner + arm, -corner),
        # Bottom-right corner
        _silk_line(corner - arm, -corner, corner, -corner),
        _silk_line(corner, -corner, corner, -corner + arm),
        # Top-right corner
        _silk_line(corner - arm, corner, corner, corner),
        _silk_line(corner, corner, corner, corner - arm),
    ]
    return LIB_Footprint(
        uuid=fp_uuid,
        name=fp_name,
        pads=pads,
        silkscreen=silkscreen,
        courtyard=_compute_courtyard(pads, silkscreen),
    )


def _build_lqfp(
    *,
    fp_name: str,
    fp_uuid: str,
    pin_count: int,
    ring_half: float,
    pitch: float,
    pad_len: float,
    pad_w: float,
) -> LIB_Footprint:
    per_side = pin_count // 4
    side_span = (per_side - 1) * 0.5 * pitch
    pads: list[LIB_FootprintPad] = []

    for i in range(per_side):
        pads.append(
            LIB_FootprintPad(
                pad_number=str(i + 1),
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=_r(-ring_half),
                y=_r(side_span - i * pitch),
                width=_r(pad_len),
                height=_r(pad_w),
                layer=1,
            )
        )
    for i in range(per_side):
        pads.append(
            LIB_FootprintPad(
                pad_number=str(per_side + i + 1),
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=_r(-side_span + i * pitch),
                y=_r(-ring_half),
                width=_r(pad_w),
                height=_r(pad_len),
                layer=1,
            )
        )
    for i in range(per_side):
        pads.append(
            LIB_FootprintPad(
                pad_number=str(2 * per_side + i + 1),
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=_r(ring_half),
                y=_r(-side_span + i * pitch),
                width=_r(pad_len),
                height=_r(pad_w),
                layer=1,
            )
        )
    for i in range(per_side):
        pads.append(
            LIB_FootprintPad(
                pad_number=str(3 * per_side + i + 1),
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=_r(side_span - i * pitch),
                y=_r(ring_half),
                width=_r(pad_w),
                height=_r(pad_len),
                layer=1,
            )
        )

    inner_silk = ring_half - pad_len * 0.5 - SILKSCREEN_PAD_MARGIN_MM
    chamfer = 0.60
    outer_pin1_x = -(ring_half + pad_len * 0.5 + SILKSCREEN_PAD_MARGIN_MM)
    silkscreen = [
        *_silk_rect_lines(-inner_silk, -inner_silk, inner_silk, inner_silk),
        _silk_line(-inner_silk, inner_silk - chamfer, -inner_silk + chamfer, inner_silk),
        _silk_line(outer_pin1_x, side_span + 0.3, outer_pin1_x, side_span - 0.3),
    ]
    return LIB_Footprint(
        uuid=fp_uuid,
        name=fp_name,
        pads=pads,
        silkscreen=silkscreen,
        courtyard=_compute_courtyard(pads, silkscreen),
    )


def _build_dip(
    *,
    fp_name: str,
    fp_uuid: str,
    pin_count: int,
) -> LIB_Footprint:
    per_side = pin_count // 2
    pitch = 2.54
    row_half = 3.81
    half_y = (per_side - 1) * 0.5 * pitch
    pad_d = 1.70
    drill_d = 1.00
    pads: list[LIB_FootprintPad] = []

    for i in range(per_side):
        pad_num = str(i + 1)
        pads.append(
            LIB_FootprintPad(
                pad_number=pad_num,
                shape=PadShape.RECT if i == 0 else PadShape.ROUND,
                pad_type=PadType.THT,
                x=_r(-row_half),
                y=_r(half_y - i * pitch),
                width=pad_d,
                height=pad_d,
                drill_diameter=drill_d,
                layer=12,
            )
        )
    for i in range(per_side):
        pads.append(
            LIB_FootprintPad(
                pad_number=str(per_side + i + 1),
                shape=PadShape.ROUND,
                pad_type=PadType.THT,
                x=_r(row_half),
                y=_r(-half_y + i * pitch),
                width=pad_d,
                height=pad_d,
                drill_diameter=drill_d,
                layer=12,
            )
        )

    silk_x = row_half - pad_d * 0.5 - SILKSCREEN_PAD_MARGIN_MM
    silk_y = half_y + pad_d * 0.5 + SILKSCREEN_PAD_MARGIN_MM
    notch = 0.65
    silkscreen = [
        _silk_line(-silk_x, silk_y, -notch, silk_y),
        _silk_line(-notch, silk_y, 0.0, silk_y - notch),
        _silk_line(0.0, silk_y - notch, notch, silk_y),
        _silk_line(notch, silk_y, silk_x, silk_y),
        _silk_line(silk_x, silk_y, silk_x, -silk_y),
        _silk_line(silk_x, -silk_y, -silk_x, -silk_y),
        _silk_line(-silk_x, -silk_y, -silk_x, silk_y),
        _silk_line(-row_half - pad_d * 0.5, silk_y, -silk_x, silk_y),
    ]
    return LIB_Footprint(
        uuid=fp_uuid,
        name=fp_name,
        pads=pads,
        silkscreen=silkscreen,
        courtyard=_compute_courtyard(pads, silkscreen),
    )


def _build_header(
    *,
    fp_name: str,
    fp_uuid: str,
    rows: int,
    cols: int,
) -> LIB_Footprint:
    pitch = 2.54
    pad_d = 1.70
    drill_d = 1.00
    pads: list[LIB_FootprintPad] = []

    if rows == 1:
        half_x = (cols - 1) * 0.5 * pitch
        for i in range(cols):
            pads.append(
                LIB_FootprintPad(
                    pad_number=str(i + 1),
                    shape=PadShape.RECT if i == 0 else PadShape.ROUND,
                    pad_type=PadType.THT,
                    x=_r(-half_x + i * pitch),
                    y=0.0,
                    width=pad_d,
                    height=pad_d,
                    drill_diameter=drill_d,
                    layer=12,
                )
            )
        silk_x = half_x + 1.27
        silk_y = 1.27
    else:
        half_x = (cols - 1) * 0.5 * pitch
        half_y = (rows - 1) * 0.5 * pitch
        pin_idx = 1
        for c in range(cols):
            for r in range(rows):
                pads.append(
                    LIB_FootprintPad(
                        pad_number=str(pin_idx),
                        shape=PadShape.RECT if pin_idx == 1 else PadShape.ROUND,
                        pad_type=PadType.THT,
                        x=_r(-half_x + c * pitch),
                        y=_r(half_y - r * pitch),
                        width=pad_d,
                        height=pad_d,
                        drill_diameter=drill_d,
                        layer=12,
                    )
                )
                pin_idx += 1
        silk_x = half_x + 1.27
        silk_y = half_y + 1.27

    silkscreen = [
        *_silk_rect_lines(-silk_x, -silk_y, silk_x, silk_y),
        _silk_line(-silk_x - 0.30, silk_y, -silk_x - 0.30, silk_y - 0.80),
    ]
    return LIB_Footprint(
        uuid=fp_uuid,
        name=fp_name,
        pads=pads,
        silkscreen=silkscreen,
        courtyard=_compute_courtyard(pads, silkscreen),
    )


@dataclass(frozen=True)
class _TemplateSpec:
    canonical: str
    category: str
    pin_count: int
    pitch_mm: float
    body_size_mm: tuple[float, float]
    pad_type: str
    supports_exposed_pad: bool
    description: str
    aliases: tuple[str, ...]
    builder: Callable[[str, str, bool], LIB_Footprint]


def _make_chip_builder(pitch_half: float, pad_w: float, pad_h: float) -> Callable[[str, str, bool], LIB_Footprint]:
    def _build(fp_name: str, fp_uuid: str, exposed_pad: bool) -> LIB_Footprint:
        if exposed_pad:
            raise ValidationError(f"Template {fp_name!r} does not support exposed_pad=True")
        return _build_two_pad_chip(
            fp_name=fp_name,
            fp_uuid=fp_uuid,
            pitch_half=pitch_half,
            pad_w=pad_w,
            pad_h=pad_h,
        )

    return _build


def _make_sot23_builder(pin_count: int) -> Callable[[str, str, bool], LIB_Footprint]:
    def _build(fp_name: str, fp_uuid: str, exposed_pad: bool) -> LIB_Footprint:
        if exposed_pad:
            raise ValidationError(f"Template {fp_name!r} does not support exposed_pad=True")
        return _build_sot23(fp_name=fp_name, fp_uuid=fp_uuid, pin_count=pin_count)

    return _build


def _make_sot223_builder() -> Callable[[str, str, bool], LIB_Footprint]:
    def _build(fp_name: str, fp_uuid: str, exposed_pad: bool) -> LIB_Footprint:
        if exposed_pad:
            raise ValidationError(f"Template {fp_name!r} does not support exposed_pad=True")
        return _build_sot223(fp_name=fp_name, fp_uuid=fp_uuid)

    return _build


def _make_soic_tssop_builder(
    *,
    pin_count: int,
    pitch: float,
    row_half_span: float,
    pad_w: float,
    pad_h: float,
    body_half_w: float,
) -> Callable[[str, str, bool], LIB_Footprint]:
    def _build(fp_name: str, fp_uuid: str, exposed_pad: bool) -> LIB_Footprint:
        if exposed_pad:
            raise ValidationError(f"Template {fp_name!r} does not support exposed_pad=True")
        return _build_soic_tssop(
            fp_name=fp_name,
            fp_uuid=fp_uuid,
            pin_count=pin_count,
            pitch=pitch,
            row_half_span=row_half_span,
            pad_w=pad_w,
            pad_h=pad_h,
            body_half_w=body_half_w,
        )

    return _build


def _make_qfn_builder(
    *,
    pin_count: int,
    body_size: float,
    pitch: float,
    pad_len: float,
    pad_w: float,
    ep_size: float,
) -> Callable[[str, str, bool], LIB_Footprint]:
    def _build(fp_name: str, fp_uuid: str, exposed_pad: bool) -> LIB_Footprint:
        return _build_qfn(
            fp_name=fp_name,
            fp_uuid=fp_uuid,
            pin_count=pin_count,
            body_size=body_size,
            pitch=pitch,
            pad_len=pad_len,
            pad_w=pad_w,
            ep_size=ep_size,
            exposed_pad=exposed_pad,
        )

    return _build


def _make_lqfp_builder(
    *,
    pin_count: int,
    ring_half: float,
    pitch: float,
    pad_len: float,
    pad_w: float,
) -> Callable[[str, str, bool], LIB_Footprint]:
    def _build(fp_name: str, fp_uuid: str, exposed_pad: bool) -> LIB_Footprint:
        if exposed_pad:
            raise ValidationError(f"Template {fp_name!r} does not support exposed_pad=True")
        return _build_lqfp(
            fp_name=fp_name,
            fp_uuid=fp_uuid,
            pin_count=pin_count,
            ring_half=ring_half,
            pitch=pitch,
            pad_len=pad_len,
            pad_w=pad_w,
        )

    return _build


def _make_dip_builder(pin_count: int) -> Callable[[str, str, bool], LIB_Footprint]:
    def _build(fp_name: str, fp_uuid: str, exposed_pad: bool) -> LIB_Footprint:
        if exposed_pad:
            raise ValidationError(f"Template {fp_name!r} does not support exposed_pad=True")
        return _build_dip(fp_name=fp_name, fp_uuid=fp_uuid, pin_count=pin_count)

    return _build


def _make_header_builder(rows: int, cols: int) -> Callable[[str, str, bool], LIB_Footprint]:
    def _build(fp_name: str, fp_uuid: str, exposed_pad: bool) -> LIB_Footprint:
        if exposed_pad:
            raise ValidationError(f"Template {fp_name!r} does not support exposed_pad=True")
        return _build_header(fp_name=fp_name, fp_uuid=fp_uuid, rows=rows, cols=cols)

    return _build


_TEMPLATE_SPECS: tuple[_TemplateSpec, ...] = (
    # Passives
    _TemplateSpec(
        canonical="0402_SMD",
        category="passive",
        pin_count=2,
        pitch_mm=1.00,
        body_size_mm=(1.0, 0.5),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 0402 (1005 metric) 2-pad SMD chip passive",
        aliases=("0402", "0402-SMD", "0402_SMD", "R0402", "C0402", "R_0402", "C_0402"),
        builder=_make_chip_builder(0.50, 0.50, 0.55),
    ),
    _TemplateSpec(
        canonical="0603_SMD",
        category="passive",
        pin_count=2,
        pitch_mm=1.60,
        body_size_mm=(1.6, 0.8),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 0603 (1608 metric) 2-pad SMD chip passive",
        aliases=("0603", "0603-SMD", "0603_SMD", "R0603", "C0603", "R_0603", "C_0603"),
        builder=_make_chip_builder(0.80, 0.80, 0.90),
    ),
    _TemplateSpec(
        canonical="0805_SMD",
        category="passive",
        pin_count=2,
        pitch_mm=2.00,
        body_size_mm=(2.0, 1.25),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 0805 (2012 metric) 2-pad SMD chip passive",
        aliases=("0805", "0805-SMD", "0805_SMD", "R0805", "C0805", "R_0805", "C_0805"),
        builder=_make_chip_builder(1.00, 1.00, 1.30),
    ),
    _TemplateSpec(
        canonical="1206_SMD",
        category="passive",
        pin_count=2,
        pitch_mm=3.10,
        body_size_mm=(3.2, 1.6),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 1206 (3216 metric) 2-pad SMD chip passive",
        aliases=("1206", "1206-SMD", "1206_SMD", "R1206", "C1206", "R_1206", "C_1206"),
        builder=_make_chip_builder(1.55, 1.10, 1.75),
    ),
    # Discrete / SOT
    _TemplateSpec(
        canonical="SOT-23",
        category="sot",
        pin_count=3,
        pitch_mm=1.90,
        body_size_mm=(2.9, 1.3),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 SOT-23 3-lead discrete SMD package",
        aliases=("SOT-23", "SOT23", "SOT-23-3", "SOT23-3"),
        builder=_make_sot23_builder(3),
    ),
    _TemplateSpec(
        canonical="SOT-23-5",
        category="sot",
        pin_count=5,
        pitch_mm=0.95,
        body_size_mm=(2.9, 1.6),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 SOT-23-5 5-lead 0.95 mm pitch SMD package",
        aliases=("SOT-23-5", "SOT23-5", "SOT235"),
        builder=_make_sot23_builder(5),
    ),
    _TemplateSpec(
        canonical="SOT-23-6",
        category="sot",
        pin_count=6,
        pitch_mm=0.95,
        body_size_mm=(2.9, 1.6),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 SOT-23-6 6-lead 0.95 mm pitch SMD package",
        aliases=("SOT-23-6", "SOT23-6", "SOT236"),
        builder=_make_sot23_builder(6),
    ),
    _TemplateSpec(
        canonical="SOT-223",
        category="sot",
        pin_count=4,
        pitch_mm=2.30,
        body_size_mm=(6.5, 3.5),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 SOT-223 3-lead + thermal tab (4-pad) SMD package",
        aliases=("SOT-223", "SOT223", "SOT-223-4", "SOT223-4"),
        builder=_make_sot223_builder(),
    ),
    # SOIC / TSSOP
    _TemplateSpec(
        canonical="SOIC-8",
        category="soic",
        pin_count=8,
        pitch_mm=1.27,
        body_size_mm=(3.9, 4.9),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 SOIC-8 1.27 mm pitch narrow-body SMD package",
        aliases=("SOIC-8", "SOIC8", "SOP-8", "SOP8"),
        builder=_make_soic_tssop_builder(
            pin_count=8, pitch=1.27, row_half_span=2.70, pad_w=1.50, pad_h=0.60, body_half_w=1.65,
        ),
    ),
    _TemplateSpec(
        canonical="SOIC-16",
        category="soic",
        pin_count=16,
        pitch_mm=1.27,
        body_size_mm=(3.9, 9.9),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 SOIC-16 1.27 mm pitch narrow-body SMD package",
        aliases=("SOIC-16", "SOIC16", "SOP-16", "SOP16"),
        builder=_make_soic_tssop_builder(
            pin_count=16, pitch=1.27, row_half_span=2.70, pad_w=1.50, pad_h=0.60, body_half_w=1.65,
        ),
    ),
    _TemplateSpec(
        canonical="TSSOP-16",
        category="tssop",
        pin_count=16,
        pitch_mm=0.65,
        body_size_mm=(4.4, 5.0),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 TSSOP-16 0.65 mm pitch SMD package",
        aliases=("TSSOP-16", "TSSOP16"),
        builder=_make_soic_tssop_builder(
            pin_count=16, pitch=0.65, row_half_span=2.85, pad_w=1.45, pad_h=0.40, body_half_w=1.85,
        ),
    ),
    _TemplateSpec(
        canonical="TSSOP-20",
        category="tssop",
        pin_count=20,
        pitch_mm=0.65,
        body_size_mm=(4.4, 6.5),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 TSSOP-20 0.65 mm pitch SMD package",
        aliases=("TSSOP-20", "TSSOP20"),
        builder=_make_soic_tssop_builder(
            pin_count=20, pitch=0.65, row_half_span=2.85, pad_w=1.45, pad_h=0.40, body_half_w=1.85,
        ),
    ),
    # QFN
    _TemplateSpec(
        canonical="QFN-16",
        category="qfn",
        pin_count=16,
        pitch_mm=0.50,
        body_size_mm=(3.0, 3.0),
        pad_type="SMD",
        supports_exposed_pad=True,
        description="IPC-7351 QFN-16 3x3 mm 0.50 mm pitch (optional EP)",
        aliases=("QFN-16", "QFN16", "QFN-16-EP", "QFN16-EP"),
        builder=_make_qfn_builder(
            pin_count=16, body_size=3.0, pitch=0.50, pad_len=0.75, pad_w=0.28, ep_size=1.50,
        ),
    ),
    _TemplateSpec(
        canonical="QFN-24",
        category="qfn",
        pin_count=24,
        pitch_mm=0.50,
        body_size_mm=(4.0, 4.0),
        pad_type="SMD",
        supports_exposed_pad=True,
        description="IPC-7351 QFN-24 4x4 mm 0.50 mm pitch (optional EP)",
        aliases=("QFN-24", "QFN24", "QFN-24-EP", "QFN24-EP"),
        builder=_make_qfn_builder(
            pin_count=24, body_size=4.0, pitch=0.50, pad_len=0.75, pad_w=0.28, ep_size=2.40,
        ),
    ),
    _TemplateSpec(
        canonical="QFN-32",
        category="qfn",
        pin_count=32,
        pitch_mm=0.50,
        body_size_mm=(5.0, 5.0),
        pad_type="SMD",
        supports_exposed_pad=True,
        description="IPC-7351 QFN-32 5x5 mm 0.50 mm pitch (optional EP)",
        aliases=("QFN-32", "QFN32", "QFN-32-EP", "QFN32-EP"),
        builder=_make_qfn_builder(
            pin_count=32, body_size=5.0, pitch=0.50, pad_len=0.75, pad_w=0.28, ep_size=3.40,
        ),
    ),
    # LQFP
    _TemplateSpec(
        canonical="LQFP-32",
        category="lqfp",
        pin_count=32,
        pitch_mm=0.80,
        body_size_mm=(7.0, 7.0),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 LQFP-32 7x7 mm 0.80 mm pitch SMD package",
        aliases=("LQFP-32", "LQFP32", "QFP-32", "QFP32"),
        builder=_make_lqfp_builder(
            pin_count=32, ring_half=4.25, pitch=0.80, pad_len=1.20, pad_w=0.45,
        ),
    ),
    _TemplateSpec(
        canonical="LQFP-48",
        category="lqfp",
        pin_count=48,
        pitch_mm=0.50,
        body_size_mm=(7.0, 7.0),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 LQFP-48 7x7 mm 0.50 mm pitch SMD package",
        aliases=("LQFP-48", "LQFP48", "QFP-48", "QFP48"),
        builder=_make_lqfp_builder(
            pin_count=48, ring_half=4.25, pitch=0.50, pad_len=1.20, pad_w=0.28,
        ),
    ),
    _TemplateSpec(
        canonical="LQFP-64",
        category="lqfp",
        pin_count=64,
        pitch_mm=0.50,
        body_size_mm=(10.0, 10.0),
        pad_type="SMD",
        supports_exposed_pad=False,
        description="IPC-7351 LQFP-64 10x10 mm 0.50 mm pitch SMD package",
        aliases=("LQFP-64", "LQFP64", "QFP-64", "QFP64"),
        builder=_make_lqfp_builder(
            pin_count=64, ring_half=5.75, pitch=0.50, pad_len=1.20, pad_w=0.28,
        ),
    ),
    # Through-hole DIP & Headers
    _TemplateSpec(
        canonical="DIP-8",
        category="dip",
        pin_count=8,
        pitch_mm=2.54,
        body_size_mm=(7.62, 10.16),
        pad_type="THT",
        supports_exposed_pad=False,
        description="DIP-8 2.54 mm pitch 7.62 mm row-span through-hole package",
        aliases=("DIP-8", "DIP8", "PDIP-8", "PDIP8"),
        builder=_make_dip_builder(8),
    ),
    _TemplateSpec(
        canonical="DIP-16",
        category="dip",
        pin_count=16,
        pitch_mm=2.54,
        body_size_mm=(7.62, 20.32),
        pad_type="THT",
        supports_exposed_pad=False,
        description="DIP-16 2.54 mm pitch 7.62 mm row-span through-hole package",
        aliases=("DIP-16", "DIP16", "PDIP-16", "PDIP16"),
        builder=_make_dip_builder(16),
    ),
    _TemplateSpec(
        canonical="HDR-1x2",
        category="header",
        pin_count=2,
        pitch_mm=2.54,
        body_size_mm=(5.08, 2.54),
        pad_type="THT",
        supports_exposed_pad=False,
        description="1x2 2.54 mm pitch through-hole pin header",
        aliases=("HDR-1X2", "HDR_1X2", "HDR1X2", "HEADER-1X2", "HEADER_1X2", "1X2"),
        builder=_make_header_builder(1, 2),
    ),
    _TemplateSpec(
        canonical="HDR-1x4",
        category="header",
        pin_count=4,
        pitch_mm=2.54,
        body_size_mm=(10.16, 2.54),
        pad_type="THT",
        supports_exposed_pad=False,
        description="1x4 2.54 mm pitch through-hole pin header",
        aliases=("HDR-1X4", "HDR_1X4", "HDR1X4", "HDR_1X4_2.54MM", "HEADER-1X4", "HEADER_1X4", "1X4"),
        builder=_make_header_builder(1, 4),
    ),
    _TemplateSpec(
        canonical="HDR-1x6",
        category="header",
        pin_count=6,
        pitch_mm=2.54,
        body_size_mm=(15.24, 2.54),
        pad_type="THT",
        supports_exposed_pad=False,
        description="1x6 2.54 mm pitch through-hole pin header",
        aliases=("HDR-1X6", "HDR_1X6", "HDR1X6", "HEADER-1X6", "HEADER_1X6", "1X6"),
        builder=_make_header_builder(1, 6),
    ),
    _TemplateSpec(
        canonical="HDR-1x8",
        category="header",
        pin_count=8,
        pitch_mm=2.54,
        body_size_mm=(20.32, 2.54),
        pad_type="THT",
        supports_exposed_pad=False,
        description="1x8 2.54 mm pitch through-hole pin header",
        aliases=("HDR-1X8", "HDR_1X8", "HDR1X8", "HEADER-1X8", "HEADER_1X8", "1X8"),
        builder=_make_header_builder(1, 8),
    ),
    _TemplateSpec(
        canonical="HDR-2x5",
        category="header",
        pin_count=10,
        pitch_mm=2.54,
        body_size_mm=(12.70, 5.08),
        pad_type="THT",
        supports_exposed_pad=False,
        description="2x5 2.54 mm pitch through-hole dual-row header",
        aliases=("HDR-2X5", "HDR_2X5", "HDR2X5", "HEADER-2X5", "HEADER_2X5", "2X5"),
        builder=_make_header_builder(2, 5),
    ),
)

_SPEC_BY_CANONICAL: dict[str, _TemplateSpec] = {
    spec.canonical: spec for spec in _TEMPLATE_SPECS
}

_ALIAS_MAP: dict[str, str] = {}
for _spec in _TEMPLATE_SPECS:
    _ALIAS_MAP[_spec.canonical.upper()] = _spec.canonical
    _ALIAS_MAP[_spec.canonical.upper().replace("_", "-")] = _spec.canonical
    _ALIAS_MAP[_spec.canonical.upper().replace("-", "_")] = _spec.canonical
    _ALIAS_MAP[_spec.canonical.upper().replace("-", "").replace("_", "")] = _spec.canonical
    for _alias in _spec.aliases:
        _norm = _alias.strip().upper()
        _ALIAS_MAP[_norm] = _spec.canonical
        _ALIAS_MAP[_norm.replace("_", "-")] = _spec.canonical
        _ALIAS_MAP[_norm.replace("-", "_")] = _spec.canonical
        _ALIAS_MAP[_norm.replace("-", "").replace("_", "")] = _spec.canonical


def _make_template_callable(spec: _TemplateSpec) -> Callable[..., LIB_Footprint]:
    def _builder(
        *,
        name: str | None = None,
        uuid: str | None = None,
        exposed_pad: bool = False,
    ) -> LIB_Footprint:
        return build_footprint_from_template(
            spec.canonical,
            name=name,
            uuid=uuid,
            exposed_pad=exposed_pad,
        )

    _builder.__name__ = f"build_{spec.canonical.lower().replace('-', '_')}"
    _builder.__doc__ = spec.description
    return _builder


FOOTPRINT_TEMPLATES: dict[str, Callable[..., LIB_Footprint]] = {
    spec.canonical: _make_template_callable(spec) for spec in _TEMPLATE_SPECS
}


def normalize_template_name(name: str) -> str:
    """Normalize a footprint template name or alias to its canonical template key."""
    cleaned = require_non_empty_str(name, "template_name").strip()
    upper = cleaned.upper()
    candidates = (
        upper,
        upper.replace(" ", "-"),
        upper.replace(" ", "_"),
        upper.replace("_", "-"),
        upper.replace("-", "_"),
        upper.replace("-", "").replace("_", "").replace(" ", ""),
    )
    for key in candidates:
        canonical = _ALIAS_MAP.get(key)
        if canonical is not None:
            return canonical
    supported = ", ".join(spec.canonical for spec in _TEMPLATE_SPECS)
    raise NotFoundError(
        f"Unknown footprint template {name!r}; supported templates: {supported}",
        details={"template_name": name, "supported_templates": list(FOOTPRINT_TEMPLATES.keys())},
    )


def list_footprint_templates() -> list[dict[str, Any]]:
    """Return metadata records for all supported IPC-7351 footprint templates."""
    return [
        {
            "name": spec.canonical,
            "category": spec.category,
            "pin_count": spec.pin_count,
            "pitch_mm": spec.pitch_mm,
            "body_size_mm": [spec.body_size_mm[0], spec.body_size_mm[1]],
            "pad_type": spec.pad_type,
            "supports_exposed_pad": spec.supports_exposed_pad,
            "aliases": list(spec.aliases),
            "description": spec.description,
        }
        for spec in _TEMPLATE_SPECS
    ]


def build_footprint_from_template(
    template_name: str,
    *,
    name: str | None = None,
    uuid: str | None = None,
    exposed_pad: bool = False,
) -> LIB_Footprint:
    """Build a validated LIB_Footprint from a canonical or aliased template name."""
    if not isinstance(exposed_pad, bool):
        raise ValidationError(
            f"exposed_pad must be a bool, got {type(exposed_pad).__name__}",
            details={"field": "exposed_pad"},
        )
    canonical = normalize_template_name(template_name)
    spec = _SPEC_BY_CANONICAL[canonical]
    fp_name = require_non_empty_str(name, "name").strip() if name is not None else canonical
    fp_uuid = require_uuid(uuid)
    footprint = spec.builder(fp_name, fp_uuid, exposed_pad)
    issues = footprint.validate_footprint()
    if issues:
        raise ValidationError(
            f"Template {canonical!r} produced invalid footprint: {'; '.join(issues)}",
            details={"issues": issues},
        )
    return footprint


def _grid_indices(count: int) -> list[int]:
    """Return symmetric integer grid offsets of length count (never mixing half-grid steps)."""
    if count <= 0:
        return []
    if count % 2 == 1:
        half = count // 2
        return [half - i for i in range(count)]
    half = count // 2
    return [k for k in range(half, -half - 1, -1) if k != 0]


def _parse_pin_electrical_type(raw_type: Any) -> PinElectricalType:
    if isinstance(raw_type, PinElectricalType):
        return raw_type
    if raw_type is None:
        return PinElectricalType.PASSIVE
    if not isinstance(raw_type, str) or not raw_type.strip():
        raise ValidationError(
            f"electrical_type must be a non-empty string or PinElectricalType, got {raw_type!r}",
            details={"field": "electrical_type"},
        )
    norm = raw_type.strip().upper().replace(" ", "_").replace("-", "_")
    aliases = {
        "IN": PinElectricalType.INPUT,
        "OUT": PinElectricalType.OUTPUT,
        "BI": PinElectricalType.BIDIRECTIONAL,
        "IO": PinElectricalType.BIDIRECTIONAL,
        "I/O": PinElectricalType.BIDIRECTIONAL,
        "POWER": PinElectricalType.POWER_IN,
        "PWR": PinElectricalType.POWER_IN,
        "PWR_IN": PinElectricalType.POWER_IN,
        "PWR_OUT": PinElectricalType.POWER_OUT,
        "OC": PinElectricalType.OPEN_COLLECTOR,
        "OD": PinElectricalType.OPEN_COLLECTOR,
        "OPEN_DRAIN": PinElectricalType.OPEN_COLLECTOR,
        "NO_CONNECT": PinElectricalType.NC,
    }
    if norm in aliases:
        return aliases[norm]
    try:
        return PinElectricalType(norm)
    except ValueError as exc:
        allowed = [e.value for e in PinElectricalType]
        raise ValidationError(
            f"Invalid pin electrical_type {raw_type!r}; expected one of {allowed}",
            details={"electrical_type": raw_type, "allowed": allowed},
        ) from exc


def build_grid_symbol(
    name: str,
    designator_prefix: str,
    pins: Sequence[dict[str, Any]],
    *,
    uuid: str | None = None,
) -> LIB_Symbol:
    """Build a schematic LIB_Symbol with all pins aligned to 2.54 mm grid multiples."""
    sym_name = require_non_empty_str(name, "name").strip()
    prefix = require_non_empty_str(designator_prefix, "designator_prefix").strip()
    sym_uuid = require_uuid(uuid)

    if isinstance(pins, (str, bytes)) or not isinstance(pins, Sequence) or len(pins) == 0:
        raise ValidationError(
            "pins must be a non-empty sequence of pin specification dicts",
            details={"field": "pins"},
        )

    any_explicit_side = any(
        isinstance(p, dict) and p.get("side") is not None for p in pins
    )
    allowed_sides = ("left", "right", "top", "bottom")
    parsed_pins: list[tuple[str, str, PinElectricalType, str]] = []
    seen_numbers: set[str] = set()
    total_pins = len(pins)
    split_left = (total_pins + 1) // 2

    for idx, item in enumerate(pins):
        if not isinstance(item, dict):
            raise ValidationError(
                f"Pin entry at index {idx} must be a dict, got {type(item).__name__}",
                details={"index": idx},
            )
        raw_num = item.get("number") if "number" in item else item.get("pin_number")
        pin_number = require_non_empty_str(raw_num, f"pins[{idx}].number").strip()
        if pin_number in seen_numbers:
            raise ValidationError(
                f"Duplicate pin number {pin_number!r} in symbol {sym_name!r}",
                details={"pin_number": pin_number, "index": idx},
            )
        seen_numbers.add(pin_number)

        raw_pin_name = item.get("name") if "name" in item else item.get("pin_name")
        if raw_pin_name is None:
            pin_name = pin_number
        else:
            pin_name = require_non_empty_str(raw_pin_name, f"pins[{idx}].name").strip()

        elec = _parse_pin_electrical_type(item.get("electrical_type"))

        raw_side = item.get("side")
        if raw_side is None:
            if any_explicit_side or total_pins == 1:
                side = "left"
            else:
                side = "left" if idx < split_left else "right"
        else:
            if not isinstance(raw_side, str):
                raise ValidationError(
                    f"pins[{idx}].side must be a string, got {type(raw_side).__name__}",
                    details={"index": idx},
                )
            side = raw_side.strip().lower()
            if side not in allowed_sides:
                raise ValidationError(
                    f"Invalid pin side {raw_side!r}; expected one of {list(allowed_sides)}",
                    details={"side": raw_side, "index": idx},
                )

        parsed_pins.append((pin_number, pin_name, elec, side))

    side_groups: dict[str, list[tuple[str, str, PinElectricalType]]] = {
        s: [] for s in allowed_sides
    }
    for pin_number, pin_name, elec, side in parsed_pins:
        side_groups[side].append((pin_number, pin_name, elec))

    left_indices = _grid_indices(len(side_groups["left"]))
    right_indices = _grid_indices(len(side_groups["right"]))
    top_indices = _grid_indices(len(side_groups["top"]))
    bottom_indices = _grid_indices(len(side_groups["bottom"]))

    max_tb_step = max(
        [abs(i) for i in top_indices] + [abs(i) for i in bottom_indices] + [0]
    )
    max_lr_step = max(
        [abs(i) for i in left_indices] + [abs(i) for i in right_indices] + [0]
    )

    has_left_and_right = bool(side_groups["left"]) and bool(side_groups["right"])
    min_half_w_steps = 3 if has_left_and_right else 2
    half_w_steps = max(min_half_w_steps, max_tb_step + 1)

    has_lr = bool(side_groups["left"]) or bool(side_groups["right"])
    min_half_h_steps = 2 if has_lr else 1
    half_h_steps = max(min_half_h_steps, max_lr_step + 1)

    body_half_w = _r(half_w_steps * SCH_GRID_MM)
    body_half_h = _r(half_h_steps * SCH_GRID_MM)
    pin_outer_x = _r((half_w_steps + 1) * SCH_GRID_MM)
    pin_outer_y = _r((half_h_steps + 1) * SCH_GRID_MM)

    lib_pins: list[LIB_SymbolPin] = []
    for (pnum, pname, elec), gy in zip(side_groups["left"], left_indices):
        lib_pins.append(
            LIB_SymbolPin(
                pin_number=pnum,
                pin_name=pname,
                electrical_type=elec,
                x=_r(-pin_outer_x),
                y=_r(gy * SCH_GRID_MM),
                rotation=0.0,
                length=SCH_GRID_MM,
            )
        )
    for (pnum, pname, elec), gy in zip(side_groups["right"], right_indices):
        lib_pins.append(
            LIB_SymbolPin(
                pin_number=pnum,
                pin_name=pname,
                electrical_type=elec,
                x=_r(pin_outer_x),
                y=_r(gy * SCH_GRID_MM),
                rotation=180.0,
                length=SCH_GRID_MM,
            )
        )
    for (pnum, pname, elec), gx in zip(side_groups["top"], top_indices):
        lib_pins.append(
            LIB_SymbolPin(
                pin_number=pnum,
                pin_name=pname,
                electrical_type=elec,
                x=_r(-gx * SCH_GRID_MM),
                y=_r(pin_outer_y),
                rotation=270.0,
                length=SCH_GRID_MM,
            )
        )
    for (pnum, pname, elec), gx in zip(side_groups["bottom"], bottom_indices):
        lib_pins.append(
            LIB_SymbolPin(
                pin_number=pnum,
                pin_name=pname,
                electrical_type=elec,
                x=_r(-gx * SCH_GRID_MM),
                y=_r(-pin_outer_y),
                rotation=90.0,
                length=SCH_GRID_MM,
            )
        )

    # Preserve original input order for LIB_Symbol.pins
    pin_by_number = {p.pin_number: p for p in lib_pins}
    ordered_pins = [pin_by_number[pnum] for pnum, _, _, _ in parsed_pins]

    graphics: list[dict[str, Any]] = [
        {
            "type": "rect",
            "x1": _r(-body_half_w),
            "y1": _r(-body_half_h),
            "x2": _r(body_half_w),
            "y2": _r(body_half_h),
            "rx": 0.0,
            "ry": 0.0,
            "rotation": 0.0,
        }
    ]

    symbol = LIB_Symbol(
        uuid=sym_uuid,
        name=sym_name,
        designator_prefix=prefix,
        pins=ordered_pins,
        graphics=graphics,
    )
    issues = symbol.validate_symbol()
    if issues:
        raise ValidationError(
            f"Generated invalid symbol {sym_name!r}: {'; '.join(issues)}",
            details={"issues": issues},
        )
    return symbol


__all__ = [
    "FOOTPRINT_TEMPLATES",
    "SCH_GRID_MM",
    "build_footprint_from_template",
    "build_grid_symbol",
    "list_footprint_templates",
    "normalize_template_name",
]
