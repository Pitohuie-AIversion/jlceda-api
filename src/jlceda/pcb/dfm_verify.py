"""RS-274X Gerber & Excellon drill parsers and manufacturing bundle DFM verifier."""

from __future__ import annotations

import csv
import io
import math
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.errors import ValidationError
from jlceda.core.geometry import BBox
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import require_non_negative, require_positive

_INCH_TO_MM = 25.4

_GERBER_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".gtl",
        ".gbl",
        ".g1",
        ".g2",
        ".g3",
        ".g4",
        ".g5",
        ".g6",
        ".gto",
        ".gbo",
        ".gts",
        ".gbs",
        ".gtp",
        ".gbp",
        ".gko",
        ".gm1",
        ".gbr",
        ".ger",
    }
)

_COPPER_GERBER_EXTENSIONS: frozenset[str] = frozenset(
    {".gtl", ".gbl", ".g1", ".g2", ".g3", ".g4", ".g5", ".g6"}
)

_EXCELLON_EXTENSIONS: frozenset[str] = frozenset({".drl", ".xln", ".exc"})

_FS_RE = re.compile(r"^FS([LT])([AI])X(\d)(\d)Y(\d)(\d)$")
_MO_RE = re.compile(r"^MO(MM|IN)$")
_LP_RE = re.compile(r"^LP([DC])$")
_ADD_RE = re.compile(r"^ADD(\d+)([A-Za-z_.$][A-Za-z0-9_.$]*)(?:,(.+))?$")
_D_SELECT_RE = re.compile(r"^(?:G54)?D(\d+)$")
_COORD_CMD_RE = re.compile(
    r"^(?:G0?([123]))?(?:X([+-]?\d+))?(?:Y([+-]?\d+))?(?:I([+-]?\d+))?(?:J([+-]?\d+))?(?:D0?([123]))?$"
)

_EXC_TOOL_DEF_RE = re.compile(r"^T(\d+)C([+-]?\d+(?:\.\d+)?)(?:[FS].*)?$", re.IGNORECASE)
_EXC_TOOL_SEL_RE = re.compile(r"^T(\d+)$", re.IGNORECASE)
_EXC_COORD_RE = re.compile(
    r"^(?:X([+-]?\d+(?:\.\d+)?))?(?:Y([+-]?\d+(?:\.\d+)?))?(?:G85(?:X([+-]?\d+(?:\.\d+)?))?(?:Y([+-]?\d+(?:\.\d+)?))?)?$",
    re.IGNORECASE,
)


class GerberParseSummary(JlcBaseModel):
    """Structured parse summary of a single RS-274X Gerber file."""

    filename: str
    units: str
    format_spec: str
    aperture_count: int
    min_aperture_mm: float | None
    draw_count: int
    flash_count: int
    region_count: int
    polarity_switches: int
    final_polarity: str
    has_eof: bool
    bbox: BBox | None
    syntax_errors: list[str] = Field(default_factory=list)


class ExcellonParseSummary(JlcBaseModel):
    """Structured parse summary of a single Excellon drill file."""

    filename: str
    units: str
    tool_count: int
    min_drill_mm: float | None
    hit_count: int
    has_header: bool
    has_eof: bool
    bbox: BBox | None
    syntax_errors: list[str] = Field(default_factory=list)


class DfmRules(JlcBaseModel):
    """Configurable manufacturing DFM verification rules."""

    min_aperture_mm: float = 0.08
    min_drill_mm: float = 0.15
    require_bom: bool = True
    require_cpl: bool = True
    require_outline: bool = True
    outline_margin_tol_mm: float = 0.5

    @field_validator("min_aperture_mm", "min_drill_mm", mode="before")
    @classmethod
    def _validate_positive(cls, value: Any, info: ValidationInfo) -> float:
        return require_positive(value, info.field_name or "value")

    @field_validator("outline_margin_tol_mm", mode="before")
    @classmethod
    def _validate_non_negative(cls, value: Any, info: ValidationInfo) -> float:
        return require_non_negative(value, info.field_name or "value")


class DfmIssue(JlcBaseModel):
    """Individual DFM verification error or warning."""

    code: str
    severity: Literal["ERROR", "WARNING"]
    file: str
    message: str


class DfmVerifyReport(JlcBaseModel):
    """Aggregated DFM verification report for a fabrication output directory."""

    passed: bool
    target: str
    gerber_files: list[GerberParseSummary] = Field(default_factory=list)
    drill_files: list[ExcellonParseSummary] = Field(default_factory=list)
    bom_rows: int = 0
    cpl_rows: int = 0
    issues: list[DfmIssue] = Field(default_factory=list)


class _BBoxAccumulator:
    """Mutable helper for tracking 2D coordinate extents."""

    def __init__(self) -> None:
        self.min_x = math.inf
        self.min_y = math.inf
        self.max_x = -math.inf
        self.max_y = -math.inf
        self.empty = True

    def add(self, x: float, y: float) -> None:
        if x < self.min_x:
            self.min_x = x
        if x > self.max_x:
            self.max_x = x
        if y < self.min_y:
            self.min_y = y
        if y > self.max_y:
            self.max_y = y
        self.empty = False

    def build(self, scale: float = 1.0) -> BBox | None:
        if self.empty:
            return None
        return BBox(
            min_x=self.min_x * scale,
            min_y=self.min_y * scale,
            max_x=self.max_x * scale,
            max_y=self.max_y * scale,
        )


def _decode_gerber_coord(raw: str, int_digits: int, dec_digits: int, zero_omit: str) -> float:
    sign = -1.0 if raw.startswith("-") else 1.0
    digits = raw[1:] if raw[0] in "+-" else raw
    if zero_omit == "T":
        total = int_digits + dec_digits
        if len(digits) < total:
            digits = digits.ljust(total, "0")
    return sign * (int(digits) / (10**dec_digits))


def _resolve_gerber_arc(
    prev_x: float,
    prev_y: float,
    cur_x: float,
    cur_y: float,
    i_val: float,
    j_val: float,
    *,
    is_cw: bool,
    single_quadrant: bool,
) -> tuple[float, float, float, float, float] | None:
    """Resolve (cx, cy, radius, start_rad, sweep_rad) for an RS-274X G02/G03 arc."""
    if single_quadrant:
        ai = abs(i_val)
        aj = abs(j_val)
        best: tuple[float, float, float, float, float, float] | None = None
        for sx in (-1.0, 1.0):
            for sy in (-1.0, 1.0):
                cx = prev_x + sx * ai
                cy = prev_y + sy * aj
                r1 = math.hypot(prev_x - cx, prev_y - cy)
                r2 = math.hypot(cur_x - cx, cur_y - cy)
                if r1 <= 1e-9:
                    continue
                a1 = math.atan2(prev_y - cy, prev_x - cx)
                a2 = math.atan2(cur_y - cy, cur_x - cx)
                sweep = a2 - a1
                if is_cw:
                    while sweep >= 0.0:
                        sweep -= 2.0 * math.pi
                    if abs(sweep) > math.pi * 0.5 + 1e-4:
                        continue
                else:
                    while sweep <= 0.0:
                        sweep += 2.0 * math.pi
                    if sweep > math.pi * 0.5 + 1e-4:
                        continue
                # Ensure arc stays within one quadrant (does not cross cardinal axes strictly inside)
                err = abs(r1 - r2)
                if best is None or err < best[0]:
                    best = (err, cx, cy, 0.5 * (r1 + r2), a1, sweep)
        if best is not None:
            return best[1:]
        return None

    cx = prev_x + i_val
    cy = prev_y + j_val
    r1 = math.hypot(prev_x - cx, prev_y - cy)
    r2 = math.hypot(cur_x - cx, cur_y - cy)
    if r1 <= 1e-9:
        return None
    radius = 0.5 * (r1 + r2)
    a1 = math.atan2(prev_y - cy, prev_x - cx)
    if math.hypot(cur_x - prev_x, cur_y - prev_y) <= 1e-9:
        sweep = -2.0 * math.pi if is_cw else 2.0 * math.pi
    else:
        a2 = math.atan2(cur_y - cy, cur_x - cx)
        sweep = a2 - a1
        if is_cw:
            while sweep >= -1e-12:
                sweep -= 2.0 * math.pi
        else:
            while sweep <= 1e-12:
                sweep += 2.0 * math.pi
    return (cx, cy, radius, a1, sweep)


def _sample_gerber_arc_points(
    prev_x: float,
    prev_y: float,
    cur_x: float,
    cur_y: float,
    i_val: float,
    j_val: float,
    *,
    is_cw: bool,
    single_quadrant: bool,
    segments: int = 24,
    include_cardinal_extrema: bool = False,
) -> list[tuple[float, float]]:
    """Sample RS-274X G02/G03 arc into polyline points in file units."""
    resolved = _resolve_gerber_arc(
        prev_x,
        prev_y,
        cur_x,
        cur_y,
        i_val,
        j_val,
        is_cw=is_cw,
        single_quadrant=single_quadrant,
    )
    if resolved is None:
        return [(prev_x, prev_y), (cur_x, cur_y)]

    cx, cy, radius, a1, sweep = resolved
    n_segs = max(8, int(math.ceil(abs(sweep) / (2.0 * math.pi) * segments)))
    pts: list[tuple[float, float]] = [(prev_x, prev_y)]
    for k in range(1, n_segs):
        ang = a1 + sweep * (k / n_segs)
        pts.append((cx + radius * math.cos(ang), cy + radius * math.sin(ang)))
    pts.append((cur_x, cur_y))

    if include_cardinal_extrema:
        a_lo = min(a1, a1 + sweep)
        a_hi = max(a1, a1 + sweep)
        for k in range(-4, 5):
            card = k * (math.pi * 0.5)
            if a_lo - 1e-9 <= card <= a_hi + 1e-9:
                pts.append((cx + radius * math.cos(card), cy + radius * math.sin(card)))
    return pts


def _parse_aperture_min_size(shape_type: str, params_str: str | None) -> tuple[float | None, str | None]:
    """Return (min_feature_size_in_file_units, error_message_or_none)."""
    if shape_type in ("C", "R", "O", "P"):
        if not params_str:
            return None, f"Aperture primitive {shape_type!r} requires parameters"
        raw_parts = params_str.split("X")
        try:
            vals = [float(p) for p in raw_parts]
        except ValueError:
            return None, f"Invalid numeric aperture parameters {params_str!r}"
        if any(not math.isfinite(v) for v in vals):
            return None, f"Non-finite aperture parameters {params_str!r}"
        if shape_type == "C":
            if len(vals) < 1 or vals[0] <= 0.0:
                return None, f"Circle aperture requires positive diameter, got {params_str!r}"
            return vals[0], None
        if shape_type in ("R", "O"):
            if len(vals) < 2 or vals[0] <= 0.0 or vals[1] <= 0.0:
                return None, f"{shape_type} aperture requires positive WxH, got {params_str!r}"
            return min(vals[0], vals[1]), None
        # Polygon P: outer_diam X vertices [X rotation [X hole]]
        if len(vals) < 2 or vals[0] <= 0.0 or vals[1] < 3.0:
            return None, f"Polygon aperture requires diameter>0 and vertices>=3, got {params_str!r}"
        return vals[0], None

    # Custom aperture macro reference: optional numeric parameters
    if params_str:
        raw_parts = params_str.split("X")
        try:
            vals = [float(p) for p in raw_parts]
        except ValueError:
            return None, f"Invalid macro aperture parameters {params_str!r}"
        if any(not math.isfinite(v) for v in vals):
            return None, f"Non-finite macro aperture parameters {params_str!r}"
    return None, None


def parse_gerber(text: str, filename: str = "") -> GerberParseSummary:
    """Parse an RS-274X Gerber document and return geometry metrics and syntax diagnostics."""
    syntax_errors: list[str] = []
    units = ""
    format_spec = ""
    zero_omit = "L"
    coord_mode = "A"
    x_int, x_dec = 4, 6
    y_int, y_dec = 4, 6

    apertures: dict[int, float | None] = {}
    active_aperture: int | None = None
    in_region = False
    polarity = "LPD"
    polarity_switches = 0
    draw_count = 0
    flash_count = 0
    region_count = 0
    has_eof = False

    cur_x = 0.0
    cur_y = 0.0
    has_pos = False
    last_d_op: int | None = None
    interp_mode = 1  # 1: G01 linear, 2: G02 CW arc, 3: G03 CCW arc
    single_quadrant = False
    bbox_acc = _BBoxAccumulator()

    in_extended = False
    ext_buf: list[str] = []
    ext_start_line = 0

    def _process_extended_block(block: str, start_line: int) -> None:
        nonlocal units, format_spec, zero_omit, coord_mode, x_int, x_dec, y_int, y_dec
        nonlocal polarity, polarity_switches

        stripped = block.strip()
        if not stripped:
            return
        # Aperture macro definition %AM<name>*...*%
        if stripped.startswith("AM"):
            if not stripped.endswith("*"):
                syntax_errors.append(f"Line {start_line}: Unterminated %AM aperture macro")
            return

        if not stripped.endswith("*"):
            syntax_errors.append(
                f"Line {start_line}: Extended command missing '*' terminator: %{stripped}%"
            )
            return

        cmds = [c.strip() for c in stripped.split("*") if c.strip()]
        for cmd in cmds:
            m_fs = _FS_RE.match(cmd)
            if m_fs:
                zero_omit = m_fs.group(1)
                coord_mode = m_fs.group(2)
                x_int, x_dec = int(m_fs.group(3)), int(m_fs.group(4))
                y_int, y_dec = int(m_fs.group(5)), int(m_fs.group(6))
                format_spec = f"{zero_omit}{coord_mode}X{x_int}{x_dec}Y{y_int}{y_dec}"
                continue

            m_mo = _MO_RE.match(cmd)
            if m_mo:
                units = m_mo.group(1)
                continue

            m_lp = _LP_RE.match(cmd)
            if m_lp:
                new_pol = f"LP{m_lp.group(1)}"
                if new_pol != polarity:
                    polarity = new_pol
                    polarity_switches += 1
                continue

            m_add = _ADD_RE.match(cmd)
            if m_add:
                dcode = int(m_add.group(1))
                shape_type = m_add.group(2)
                params_str = m_add.group(3)
                if dcode < 10:
                    syntax_errors.append(
                        f"Line {start_line}: Aperture D-code must be >= 10, got D{dcode}"
                    )
                    continue
                size_val, err = _parse_aperture_min_size(shape_type, params_str)
                if err is not None:
                    syntax_errors.append(f"Line {start_line}: {err}")
                    continue
                apertures[dcode] = size_val
                continue

            # Valid Gerber X2 / legacy extended directives
            if cmd[:2] in ("TF", "TA", "TD", "TO", "SR", "LM", "LR", "LS", "IN", "LN", "IP", "OF", "SF", "MI", "AB"):
                continue

            syntax_errors.append(f"Line {start_line}: Unrecognized extended command '%{cmd}*%'")

    lines = text.splitlines()
    for lineno, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line:
            continue

        if in_extended:
            if "%" in line:
                before, _, after = line.partition("%")
                ext_buf.append(before)
                _process_extended_block("".join(ext_buf), ext_start_line)
                ext_buf = []
                in_extended = False
                if after.strip():
                    syntax_errors.append(
                        f"Line {lineno}: Unexpected trailing tokens after '%': {after.strip()!r}"
                    )
            else:
                ext_buf.append(line)
            continue

        if line.startswith("%"):
            rest = line[1:]
            if "%" in rest:
                # Could be one or more %...% blocks on the same line
                pos = 0
                while pos < len(line):
                    if line[pos] != "%":
                        syntax_errors.append(
                            f"Line {lineno}: Unexpected text between extended commands: {line[pos:]!r}"
                        )
                        break
                    end_idx = line.find("%", pos + 1)
                    if end_idx == -1:
                        in_extended = True
                        ext_start_line = lineno
                        ext_buf = [line[pos + 1 :]]
                        break
                    _process_extended_block(line[pos + 1 : end_idx], lineno)
                    pos = end_idx + 1
                    while pos < len(line) and line[pos].isspace():
                        pos += 1
            else:
                in_extended = True
                ext_start_line = lineno
                ext_buf = [rest]
            continue

        # Comment validation: G04 ...* must terminate with '*' and contain no unescaped '*'
        if line.startswith("G04"):
            if not line.endswith("*"):
                syntax_errors.append(f"Line {lineno}: Unterminated G04 comment (missing '*')")
            elif line.find("*") != len(line) - 1:
                syntax_errors.append(
                    f"Line {lineno}: Malformed G04 comment containing unescaped '*': {line!r}"
                )
            continue

        if not line.endswith("*"):
            syntax_errors.append(f"Line {lineno}: Missing '*' command terminator: {line!r}")
            continue

        raw_cmds = line.split("*")[:-1]
        for cmd in raw_cmds:
            cmd = cmd.strip()
            if not cmd:
                continue

            if cmd.startswith("G04"):
                continue

            if cmd in ("M02", "M00"):
                has_eof = True
                continue

            if cmd == "G36":
                if in_region:
                    syntax_errors.append(f"Line {lineno}: Nested G36* region start before G37*")
                else:
                    in_region = True
                continue

            if cmd == "G37":
                if not in_region:
                    syntax_errors.append(f"Line {lineno}: Unexpected G37* without matching G36*")
                else:
                    in_region = False
                    region_count += 1
                continue

            if cmd in ("G01", "G02", "G03"):
                interp_mode = int(cmd[1:])
                continue
            if cmd == "G74":
                single_quadrant = True
                continue
            if cmd == "G75":
                single_quadrant = False
                continue

            if cmd == "G70":
                units = "IN"
                continue
            if cmd == "G71":
                units = "MM"
                continue
            if cmd == "G90":
                coord_mode = "A"
                continue
            if cmd == "G91":
                coord_mode = "I"
                continue

            m_dsel = _D_SELECT_RE.match(cmd)
            if m_dsel:
                dnum = int(m_dsel.group(1))
                if dnum >= 10:
                    if dnum not in apertures:
                        syntax_errors.append(
                            f"Line {lineno}: Undefined aperture D{dnum} selected"
                        )
                        active_aperture = None
                    else:
                        active_aperture = dnum
                    continue
                if dnum not in (1, 2, 3):
                    syntax_errors.append(f"Line {lineno}: Invalid/reserved D-code D{dnum}")
                    continue

            m_coord = _COORD_CMD_RE.match(cmd)
            if m_coord and any(m_coord.group(i) is not None for i in range(2, 7)):
                g_raw = m_coord.group(1)
                x_raw = m_coord.group(2)
                y_raw = m_coord.group(3)
                i_raw = m_coord.group(4)
                j_raw = m_coord.group(5)
                d_raw = m_coord.group(6)

                if g_raw is not None:
                    interp_mode = int(g_raw)

                prev_x, prev_y = cur_x, cur_y
                had_prev = has_pos

                if x_raw is not None:
                    val_x = _decode_gerber_coord(x_raw, x_int, x_dec, zero_omit)
                    cur_x = (cur_x + val_x) if coord_mode == "I" else val_x
                if y_raw is not None:
                    val_y = _decode_gerber_coord(y_raw, y_int, y_dec, zero_omit)
                    cur_y = (cur_y + val_y) if coord_mode == "I" else val_y
                has_pos = True

                op = int(d_raw) if d_raw is not None else last_d_op
                if op is None:
                    syntax_errors.append(
                        f"Line {lineno}: Coordinate command missing D01/D02/D03 operation: {cmd!r}"
                    )
                    continue
                last_d_op = op

                if op == 1:
                    if not in_region:
                        if active_aperture is None:
                            syntax_errors.append(
                                f"Line {lineno}: D01 draw without active aperture"
                            )
                        draw_count += 1
                    if polarity == "LPD":
                        if had_prev and interp_mode in (2, 3) and (i_raw is not None or j_raw is not None):
                            i_val = (
                                _decode_gerber_coord(i_raw, x_int, x_dec, zero_omit)
                                if i_raw is not None
                                else 0.0
                            )
                            j_val = (
                                _decode_gerber_coord(j_raw, y_int, y_dec, zero_omit)
                                if j_raw is not None
                                else 0.0
                            )
                            eff_sq = single_quadrant and (i_val >= 0.0 and j_val >= 0.0)
                            arc_pts = _sample_gerber_arc_points(
                                prev_x,
                                prev_y,
                                cur_x,
                                cur_y,
                                i_val,
                                j_val,
                                is_cw=(interp_mode == 2),
                                single_quadrant=eff_sq,
                                segments=32,
                                include_cardinal_extrema=True,
                            )
                            for ax, ay in arc_pts:
                                bbox_acc.add(ax, ay)
                        else:
                            if had_prev:
                                bbox_acc.add(prev_x, prev_y)
                            bbox_acc.add(cur_x, cur_y)
                elif op == 2:
                    continue
                elif op == 3:
                    if in_region:
                        syntax_errors.append(
                            f"Line {lineno}: D03 flash not allowed inside G36/G37 region"
                        )
                    else:
                        if active_aperture is None:
                            syntax_errors.append(
                                f"Line {lineno}: D03 flash without active aperture"
                            )
                        flash_count += 1
                        if polarity == "LPD":
                            bbox_acc.add(cur_x, cur_y)
                continue

            syntax_errors.append(f"Line {lineno}: Unrecognized Gerber command: {cmd!r}")

    if in_extended:
        syntax_errors.append(
            f"Line {ext_start_line}: Unterminated extended command (missing closing '%')"
        )
    if in_region:
        syntax_errors.append("Unclosed G36* region (missing G37*)")
    if not format_spec:
        syntax_errors.append("Missing %FS...*% format specification")
    if not units:
        syntax_errors.append("Missing %MOMM*% or %MOIN*% unit specification")

    unit_scale = _INCH_TO_MM if units == "IN" else 1.0
    aperture_sizes_mm = [sz * unit_scale for sz in apertures.values() if sz is not None]
    min_aperture_mm = min(aperture_sizes_mm) if aperture_sizes_mm else None

    return GerberParseSummary(
        filename=filename,
        units=units,
        format_spec=format_spec,
        aperture_count=len(apertures),
        min_aperture_mm=min_aperture_mm,
        draw_count=draw_count,
        flash_count=flash_count,
        region_count=region_count,
        polarity_switches=polarity_switches,
        final_polarity=polarity,
        has_eof=has_eof,
        bbox=bbox_acc.build(scale=unit_scale),
        syntax_errors=syntax_errors,
    )


def _decode_excellon_coord(raw: str, units: str, dec_digits: int | None = None) -> float:
    if "." in raw:
        return float(raw)
    sign = -1.0 if raw.startswith("-") else 1.0
    digits = raw[1:] if raw[0] in "+-" else raw
    dec = dec_digits if dec_digits is not None else (4 if units == "INCH" else 3)
    return sign * (int(digits) / (10**dec))


def parse_excellon(text: str, filename: str = "") -> ExcellonParseSummary:
    """Parse an Excellon NC drill file and return tool metrics, hit bounds, and syntax diagnostics."""
    syntax_errors: list[str] = []
    units = ""
    dec_digits: int | None = None
    has_header = False
    has_eof = False
    in_header = False
    incremental = False

    tools: dict[int, float] = {}
    active_tool: int | None = None
    hit_count = 0
    cur_x = 0.0
    cur_y = 0.0
    bbox_acc = _BBoxAccumulator()

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue

        upper = line.upper()

        if upper == "M48":
            has_header = True
            in_header = True
            continue

        if upper in ("%", "M95"):
            in_header = False
            continue

        if upper in ("M30", "M00"):
            has_eof = True
            continue

        if upper.startswith("METRIC") or upper == "M71":
            units = "METRIC"
            m_fmt = re.search(r"0+\.(0+)", upper)
            if m_fmt:
                dec_digits = len(m_fmt.group(1))
            continue

        if upper.startswith("INCH") or upper == "M72":
            units = "INCH"
            m_fmt = re.search(r"0+\.(0+)", upper)
            if m_fmt:
                dec_digits = len(m_fmt.group(1))
            continue

        if upper == "G90":
            incremental = False
            continue

        if upper == "G91":
            incremental = True
            continue

        if upper.startswith(("FMAT,", "ICI,", "VER,", "DETECT,", "ATC,")) or upper in (
            "G05",
            "G00",
            "G01",
            "G02",
            "G03",
            "M15",
            "M16",
            "M17",
            "R",
        ):
            continue

        m_tdef = _EXC_TOOL_DEF_RE.match(line)
        if m_tdef:
            tnum = int(m_tdef.group(1))
            diam = float(m_tdef.group(2))
            if not math.isfinite(diam) or diam <= 0.0:
                syntax_errors.append(
                    f"Line {lineno}: Tool T{tnum:02d} has non-positive diameter {diam}"
                )
            else:
                tools[tnum] = diam
                if not in_header:
                    active_tool = tnum
            continue

        m_tsel = _EXC_TOOL_SEL_RE.match(line)
        if m_tsel:
            tnum = int(m_tsel.group(1))
            if tnum == 0:
                active_tool = None
            elif tnum not in tools:
                syntax_errors.append(
                    f"Line {lineno}: Undefined tool T{tnum:02d} selected"
                )
                active_tool = None
            else:
                active_tool = tnum
            continue

        m_coord = _EXC_COORD_RE.match(line)
        if m_coord and (m_coord.group(1) is not None or m_coord.group(2) is not None):
            if active_tool is None:
                syntax_errors.append(
                    f"Line {lineno}: Drill hit without an active defined tool: {line!r}"
                )
            eff_units = units or "METRIC"
            if m_coord.group(1) is not None:
                vx = _decode_excellon_coord(m_coord.group(1), eff_units, dec_digits)
                cur_x = (cur_x + vx) if incremental else vx
            if m_coord.group(2) is not None:
                vy = _decode_excellon_coord(m_coord.group(2), eff_units, dec_digits)
                cur_y = (cur_y + vy) if incremental else vy
            hit_count += 1
            bbox_acc.add(cur_x, cur_y)

            if m_coord.group(3) is not None or m_coord.group(4) is not None:
                sx = (
                    _decode_excellon_coord(m_coord.group(3), eff_units, dec_digits)
                    if m_coord.group(3) is not None
                    else cur_x
                )
                sy = (
                    _decode_excellon_coord(m_coord.group(4), eff_units, dec_digits)
                    if m_coord.group(4) is not None
                    else cur_y
                )
                if incremental:
                    sx = cur_x + sx if m_coord.group(3) is not None else cur_x
                    sy = cur_y + sy if m_coord.group(4) is not None else cur_y
                cur_x, cur_y = sx, sy
                bbox_acc.add(cur_x, cur_y)
            continue

        syntax_errors.append(f"Line {lineno}: Unrecognized Excellon command: {line!r}")

    unit_scale = _INCH_TO_MM if units == "INCH" else 1.0
    min_drill_mm = min(d * unit_scale for d in tools.values()) if tools else None

    return ExcellonParseSummary(
        filename=filename,
        units=units,
        tool_count=len(tools),
        min_drill_mm=min_drill_mm,
        hit_count=hit_count,
        has_header=has_header,
        has_eof=has_eof,
        bbox=bbox_acc.build(scale=unit_scale),
        syntax_errors=syntax_errors,
    )


def _parse_finite_float_field(raw: str) -> float | None:
    cleaned = raw.strip()
    if cleaned.lower().endswith("mm"):
        cleaned = cleaned[:-2].strip()
    elif cleaned.lower().endswith("deg"):
        cleaned = cleaned[:-3].strip()
    try:
        val = float(cleaned)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _verify_bom_csv(path: Path, issues: list[DfmIssue]) -> int:
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        issues.append(
            DfmIssue(
                code="DFM008",
                severity="ERROR",
                file=path.name,
                message="BOM CSV is empty (missing header row)",
            )
        )
        return 0

    reader = csv.DictReader(io.StringIO(text))
    headers = [h.strip() for h in (reader.fieldnames or []) if h is not None]
    required = {"Designator", "Quantity"}
    missing_cols = sorted(required - set(headers))
    if missing_cols:
        issues.append(
            DfmIssue(
                code="DFM008",
                severity="ERROR",
                file=path.name,
                message=f"BOM CSV missing required header column(s): {', '.join(missing_cols)}",
            )
        )
        return 0

    row_count = 0
    for idx, row in enumerate(reader, start=2):
        if None in row or any(v is None for v in row.values()):
            issues.append(
                DfmIssue(
                    code="DFM008",
                    severity="ERROR",
                    file=path.name,
                    message=f"BOM CSV row {idx} has mismatched column count",
                )
            )
            continue
        designator = (row.get("Designator") or "").strip()
        qty_raw = (row.get("Quantity") or "").strip()
        if not designator:
            issues.append(
                DfmIssue(
                    code="DFM008",
                    severity="ERROR",
                    file=path.name,
                    message=f"BOM CSV row {idx} has empty Designator",
                )
            )
        try:
            qty = int(qty_raw)
            if qty <= 0:
                raise ValueError("non-positive")
        except ValueError:
            issues.append(
                DfmIssue(
                    code="DFM008",
                    severity="ERROR",
                    file=path.name,
                    message=f"BOM CSV row {idx} has invalid Quantity {qty_raw!r}",
                )
            )
        row_count += 1
    return row_count


def _verify_cpl_csv(path: Path, issues: list[DfmIssue]) -> int:
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        issues.append(
            DfmIssue(
                code="DFM008",
                severity="ERROR",
                file=path.name,
                message="CPL CSV is empty (missing header row)",
            )
        )
        return 0

    reader = csv.DictReader(io.StringIO(text))
    headers = [h.strip() for h in (reader.fieldnames or []) if h is not None]
    required = {"Designator", "Mid X", "Mid Y", "Rotation", "Layer"}
    missing_cols = sorted(required - set(headers))
    if missing_cols:
        issues.append(
            DfmIssue(
                code="DFM008",
                severity="ERROR",
                file=path.name,
                message=f"CPL CSV missing required header column(s): {', '.join(missing_cols)}",
            )
        )
        return 0

    row_count = 0
    seen_designators: set[str] = set()
    valid_layers = {"top", "bottom", "t", "b"}
    for idx, row in enumerate(reader, start=2):
        if None in row or any(v is None for v in row.values()):
            issues.append(
                DfmIssue(
                    code="DFM008",
                    severity="ERROR",
                    file=path.name,
                    message=f"CPL CSV row {idx} has mismatched column count",
                )
            )
            continue
        designator = (row.get("Designator") or "").strip()
        if not designator:
            issues.append(
                DfmIssue(
                    code="DFM008",
                    severity="ERROR",
                    file=path.name,
                    message=f"CPL CSV row {idx} has empty Designator",
                )
            )
        elif designator in seen_designators:
            issues.append(
                DfmIssue(
                    code="DFM008",
                    severity="ERROR",
                    file=path.name,
                    message=f"CPL CSV row {idx} has duplicate Designator {designator!r}",
                )
            )
        else:
            seen_designators.add(designator)

        for col in ("Mid X", "Mid Y", "Rotation"):
            raw_val = (row.get(col) or "").strip()
            if _parse_finite_float_field(raw_val) is None:
                issues.append(
                    DfmIssue(
                        code="DFM008",
                        severity="ERROR",
                        file=path.name,
                        message=f"CPL CSV row {idx} has non-numeric {col} {raw_val!r}",
                    )
                )

        layer_raw = (row.get("Layer") or "").strip()
        if layer_raw.lower() not in valid_layers:
            issues.append(
                DfmIssue(
                    code="DFM008",
                    severity="ERROR",
                    file=path.name,
                    message=f"CPL CSV row {idx} has invalid Layer {layer_raw!r} (expected Top/Bottom)",
                )
            )
        row_count += 1
    return row_count


def _bbox_outside(inner: BBox, outer: BBox, eps: float = 1e-6) -> bool:
    return (
        inner.min_x < outer.min_x - eps
        or inner.max_x > outer.max_x + eps
        or inner.min_y < outer.min_y - eps
        or inner.max_y > outer.max_y + eps
    )


def verify_manufacturing_dir(
    output_dir: str | Path,
    rules: DfmRules | None = None,
) -> DfmVerifyReport:
    """Validate all Gerber, Excellon, BOM, and CPL files in a fabrication output directory."""
    dir_path = Path(output_dir)
    if not dir_path.exists() or not dir_path.is_dir():
        raise ValidationError(
            f"Manufacturing output directory does not exist: {dir_path}",
            details={"output_dir": str(dir_path)},
        )

    eff_rules = rules if rules is not None else DfmRules()
    issues: list[DfmIssue] = []
    gerber_files: list[GerberParseSummary] = []
    drill_files: list[ExcellonParseSummary] = []

    entries = sorted((p for p in dir_path.iterdir() if p.is_file()), key=lambda p: p.name.lower())

    gerber_paths: list[Path] = []
    drill_paths: list[Path] = []
    bom_path: Path | None = None
    cpl_path: Path | None = None

    for p in entries:
        ext = p.suffix.lower()
        name_lower = p.name.lower()
        if ext in _GERBER_EXTENSIONS:
            gerber_paths.append(p)
        elif ext in _EXCELLON_EXTENSIONS:
            drill_paths.append(p)
        elif name_lower == "bom.csv":
            bom_path = p
        elif name_lower == "cpl.csv":
            cpl_path = p

    # Check required core copper and drill files
    gerber_exts = {p.suffix.lower() for p in gerber_paths}
    if ".gtl" not in gerber_exts:
        issues.append(
            DfmIssue(
                code="DFM001",
                severity="ERROR",
                file="",
                message="Missing required top copper Gerber file (.GTL)",
            )
        )
    if ".gbl" not in gerber_exts:
        issues.append(
            DfmIssue(
                code="DFM001",
                severity="ERROR",
                file="",
                message="Missing required bottom copper Gerber file (.GBL)",
            )
        )
    if not drill_paths:
        issues.append(
            DfmIssue(
                code="DFM001",
                severity="ERROR",
                file="",
                message="Missing required Excellon drill file (.drl)",
            )
        )

    gko_summary: GerberParseSummary | None = None
    copper_summaries: list[GerberParseSummary] = []

    for gpath in gerber_paths:
        content = gpath.read_text(encoding="utf-8")
        summary = parse_gerber(content, filename=gpath.name)
        gerber_files.append(summary)

        ext = gpath.suffix.lower()
        if ext == ".gko" or (ext == ".gm1" and gko_summary is None):
            gko_summary = summary
        if ext in _COPPER_GERBER_EXTENSIONS:
            copper_summaries.append(summary)

        for err in summary.syntax_errors:
            issues.append(
                DfmIssue(
                    code="DFM001",
                    severity="ERROR",
                    file=gpath.name,
                    message=err,
                )
            )
        if not summary.has_eof:
            issues.append(
                DfmIssue(
                    code="DFM002",
                    severity="ERROR",
                    file=gpath.name,
                    message="Gerber file is missing M02* end-of-file command",
                )
            )
        if summary.final_polarity != "LPD":
            issues.append(
                DfmIssue(
                    code="DFM003",
                    severity="ERROR",
                    file=gpath.name,
                    message=f"Gerber final polarity is {summary.final_polarity!r}; expected 'LPD'",
                )
            )
        if (
            summary.min_aperture_mm is not None
            and summary.min_aperture_mm < eff_rules.min_aperture_mm - 1e-9
        ):
            issues.append(
                DfmIssue(
                    code="DFM004",
                    severity="ERROR",
                    file=gpath.name,
                    message=(
                        f"Minimum aperture {summary.min_aperture_mm:.4f} mm is below "
                        f"threshold {eff_rules.min_aperture_mm:.4f} mm"
                    ),
                )
            )

    for dpath in drill_paths:
        content = dpath.read_text(encoding="utf-8")
        summary = parse_excellon(content, filename=dpath.name)
        drill_files.append(summary)

        if not summary.has_header:
            issues.append(
                DfmIssue(
                    code="DFM001",
                    severity="ERROR",
                    file=dpath.name,
                    message="Excellon drill file is missing M48 header",
                )
            )
        for err in summary.syntax_errors:
            issues.append(
                DfmIssue(
                    code="DFM001",
                    severity="ERROR",
                    file=dpath.name,
                    message=err,
                )
            )
        if not summary.has_eof:
            issues.append(
                DfmIssue(
                    code="DFM002",
                    severity="ERROR",
                    file=dpath.name,
                    message="Excellon drill file is missing M30 end-of-file command",
                )
            )
        if (
            summary.min_drill_mm is not None
            and summary.min_drill_mm < eff_rules.min_drill_mm - 1e-9
        ):
            issues.append(
                DfmIssue(
                    code="DFM005",
                    severity="ERROR",
                    file=dpath.name,
                    message=(
                        f"Minimum drill diameter {summary.min_drill_mm:.4f} mm is below "
                        f"threshold {eff_rules.min_drill_mm:.4f} mm"
                    ),
                )
            )

    # DFM006: Board outline existence and non-empty check
    valid_outline_bbox: BBox | None = None
    if gko_summary is None:
        if eff_rules.require_outline:
            issues.append(
                DfmIssue(
                    code="DFM006",
                    severity="ERROR",
                    file="",
                    message="Missing board outline Gerber file (.GKO)",
                )
            )
    else:
        if (
            (gko_summary.draw_count == 0 and gko_summary.region_count == 0)
            or gko_summary.bbox is None
            or gko_summary.bbox.width <= 1e-6
            or gko_summary.bbox.height <= 1e-6
        ):
            if eff_rules.require_outline:
                issues.append(
                    DfmIssue(
                        code="DFM006",
                        severity="ERROR",
                        file=gko_summary.filename,
                        message="Board outline Gerber (.GKO) contains no valid closed/non-degenerate outline",
                    )
                )
        else:
            valid_outline_bbox = gko_summary.bbox

    # DFM007: Copper and drill feature containment within GKO bbox + tolerance
    if valid_outline_bbox is not None:
        allowed_bbox = valid_outline_bbox.expand(eff_rules.outline_margin_tol_mm)
        for csum in copper_summaries:
            if csum.bbox is not None and _bbox_outside(csum.bbox, allowed_bbox):
                issues.append(
                    DfmIssue(
                        code="DFM007",
                        severity="ERROR",
                        file=csum.filename,
                        message=(
                            f"Copper features bbox ({csum.bbox.min_x:.3f}, {csum.bbox.min_y:.3f})-"
                            f"({csum.bbox.max_x:.3f}, {csum.bbox.max_y:.3f}) exceed GKO outline "
                            f"({valid_outline_bbox.min_x:.3f}, {valid_outline_bbox.min_y:.3f})-"
                            f"({valid_outline_bbox.max_x:.3f}, {valid_outline_bbox.max_y:.3f}) "
                            f"+ {eff_rules.outline_margin_tol_mm:.3f} mm tolerance"
                        ),
                    )
                )
        for dsum in drill_files:
            if dsum.bbox is not None and _bbox_outside(dsum.bbox, allowed_bbox):
                issues.append(
                    DfmIssue(
                        code="DFM007",
                        severity="ERROR",
                        file=dsum.filename,
                        message=(
                            f"Drill hits bbox ({dsum.bbox.min_x:.3f}, {dsum.bbox.min_y:.3f})-"
                            f"({dsum.bbox.max_x:.3f}, {dsum.bbox.max_y:.3f}) exceed GKO outline "
                            f"({valid_outline_bbox.min_x:.3f}, {valid_outline_bbox.min_y:.3f})-"
                            f"({valid_outline_bbox.max_x:.3f}, {valid_outline_bbox.max_y:.3f}) "
                            f"+ {eff_rules.outline_margin_tol_mm:.3f} mm tolerance"
                        ),
                    )
                )

    # DFM008: BOM and CPL CSV integrity
    bom_rows = 0
    if bom_path is not None:
        bom_rows = _verify_bom_csv(bom_path, issues)
    elif eff_rules.require_bom:
        issues.append(
            DfmIssue(
                code="DFM008",
                severity="ERROR",
                file="BOM.csv",
                message="Missing required BOM.csv file",
            )
        )

    cpl_rows = 0
    if cpl_path is not None:
        cpl_rows = _verify_cpl_csv(cpl_path, issues)
    elif eff_rules.require_cpl:
        issues.append(
            DfmIssue(
                code="DFM008",
                severity="ERROR",
                file="CPL.csv",
                message="Missing required CPL.csv file",
            )
        )

    passed = not any(issue.severity == "ERROR" for issue in issues)
    return DfmVerifyReport(
        passed=passed,
        target=str(dir_path.resolve()),
        gerber_files=gerber_files,
        drill_files=drill_files,
        bom_rows=bom_rows,
        cpl_rows=cpl_rows,
        issues=issues,
    )
