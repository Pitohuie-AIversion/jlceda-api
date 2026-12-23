"""Comprehensive tests for pure-Python TrueType outline reader and CJK/ASCII PCB vector font."""

from __future__ import annotations

import math
import struct
from pathlib import Path

import pytest

from jlceda.core.errors import ValidationError
from jlceda.pcb.vector_font import (
    ASCII_STROKE_GLYPHS,
    CJK_STROKE_GLYPHS,
    FALLBACK_GLYPH,
    TrueTypeFontReader,
    discover_cjk_font_path,
    has_system_cjk_font,
    render_text_polylines,
    text_metrics,
)

REQUIRED_PCB_CJK_CHARS = (
    "电", "源", "地", "输", "入", "出", "主", "控", "板", "测", "试", "正", "负",
    "开", "关", "复", "位", "灯", "版", "本", "接", "口", "信", "号", "时", "钟",
    "数", "据", "嘉", "立", "创", "子", "顶", "底", "层", "左", "右", "上", "下",
    "前", "后", "禁", "布", "区", "线", "孔", "焊", "盘", "模", "块", "网", "络",
)


def _pad4(blob: bytes) -> bytes:
    rem = len(blob) % 4
    return blob if rem == 0 else blob + b"\x00" * (4 - rem)


def _encode_simple_glyf(contours: list[list[tuple[int, int, bool]]]) -> bytes:
    """Encode a valid TrueType simple glyph with long signed delta coordinates."""
    if not contours:
        return b""
    all_pts: list[tuple[int, int, bool]] = []
    end_pts: list[int] = []
    for cnt in contours:
        all_pts.extend(cnt)
        end_pts.append(len(all_pts) - 1)
    xs = [p[0] for p in all_pts]
    ys = [p[1] for p in all_pts]
    header = struct.pack(">hhhhh", len(contours), min(xs), min(ys), max(xs), max(ys))
    end_pts_blob = struct.pack(f">{len(end_pts)}H", *end_pts)
    instr = struct.pack(">H", 0)
    flags = bytes(0x01 if on_curve else 0x00 for _, _, on_curve in all_pts)

    x_deltas: list[bytes] = []
    prev_x = 0
    for x, _, _ in all_pts:
        x_deltas.append(struct.pack(">h", x - prev_x))
        prev_x = x

    y_deltas: list[bytes] = []
    prev_y = 0
    for _, y, _ in all_pts:
        y_deltas.append(struct.pack(">h", y - prev_y))
        prev_y = y

    return _pad4(header + end_pts_blob + instr + flags + b"".join(x_deltas) + b"".join(y_deltas))


def _encode_composite_glyf(
    components: list[tuple[int, int, int, int, tuple[float, ...] | None]],
    bbox: tuple[int, int, int, int] = (0, 0, 1000, 1000),
) -> bytes:
    """Encode a TrueType composite glyph.

    Each component tuple is (flags, gid, arg1, arg2, transform_values_or_None).
    """
    parts = [struct.pack(">hhhhh", -1, bbox[0], bbox[1], bbox[2], bbox[3])]
    for idx, (flags, gid, arg1, arg2, xform) in enumerate(components):
        eff_flags = flags | 0x0020 if idx < len(components) - 1 else (flags & ~0x0020)
        parts.append(struct.pack(">HH", eff_flags, gid))
        is_words = bool(eff_flags & 0x0001)
        is_xy = bool(eff_flags & 0x0002)
        if is_words:
            parts.append(struct.pack(">hh" if is_xy else ">HH", arg1, arg2))
        else:
            parts.append(struct.pack(">bb" if is_xy else ">BB", arg1, arg2))
        if xform is not None:
            raw_vals = [int(round(v * 16384.0)) for v in xform]
            parts.append(struct.pack(f">{len(raw_vals)}h", *raw_vals))
    return _pad4(b"".join(parts))


def _build_cmap_format4(
    segments: list[tuple[int, int, int, int]],
    glyph_id_array: list[int] | None = None,
) -> bytes:
    """Build a cmap Format 4 subtable from (start, end, delta, range_offset) tuples."""
    seg_list = list(segments) + [(0xFFFF, 0xFFFF, 1, 0)]
    seg_count = len(seg_list)
    glyph_arr = glyph_id_array or []
    sub_len = 14 + seg_count * 8 + 2 + len(glyph_arr) * 2
    end_codes = struct.pack(f">{seg_count}H", *(s[1] for s in seg_list))
    start_codes = struct.pack(f">{seg_count}H", *(s[0] for s in seg_list))
    id_deltas = struct.pack(f">{seg_count}h", *(s[2] for s in seg_list))
    id_range_offsets = struct.pack(f">{seg_count}H", *(s[3] for s in seg_list))
    gid_blob = struct.pack(f">{len(glyph_arr)}H", *glyph_arr) if glyph_arr else b""
    header = struct.pack(">HHHHHHH", 4, sub_len, 0, seg_count * 2, 2, 0, 0)
    return header + end_codes + struct.pack(">H", 0) + start_codes + id_deltas + id_range_offsets + gid_blob


def _build_cmap_format12(groups: list[tuple[int, int, int]]) -> bytes:
    """Build a cmap Format 12 subtable from (start_cp, end_cp, start_gid) tuples."""
    sub_len = 16 + len(groups) * 12
    header = struct.pack(">HHIII", 12, 0, sub_len, 0, len(groups))
    body = b"".join(struct.pack(">III", s, e, g) for s, e, g in groups)
    return header + body


def _assemble_sfnt(
    glyph_blobs: list[bytes],
    *,
    cmap_subtables: list[tuple[int, int, bytes]],
    units_per_em: int = 1000,
    ascender: int = 880,
    descender: int = -120,
    index_to_loc_format: int = 1,
    advance_widths: list[int] | None = None,
) -> bytes:
    """Assemble a valid minimal TrueType SFNT byte stream."""
    num_glyphs = len(glyph_blobs)
    widths = advance_widths if advance_widths is not None else [units_per_em] * num_glyphs

    # head (54 bytes)
    head = bytearray(54)
    struct.pack_into(">I", head, 0, 0x00010000)
    struct.pack_into(">H", head, 18, units_per_em)
    struct.pack_into(">hhhh", head, 36, 0, descender, units_per_em, ascender)
    struct.pack_into(">h", head, 50, index_to_loc_format)

    # maxp (6 bytes)
    maxp = struct.pack(">IH", 0x00005000, num_glyphs)

    # hhea (36 bytes)
    hhea = bytearray(36)
    struct.pack_into(">I", hhea, 0, 0x00010000)
    struct.pack_into(">hh", hhea, 4, ascender, descender)
    struct.pack_into(">H", hhea, 34, len(widths))

    # hmtx
    hmtx = b"".join(struct.pack(">Hh", w, 0) for w in widths)

    # cmap
    cmap_records: list[bytes] = []
    cmap_bodies: list[bytes] = []
    cur_off = 4 + len(cmap_subtables) * 8
    for plat, enc, sub_blob in cmap_subtables:
        cmap_records.append(struct.pack(">HHI", plat, enc, cur_off))
        cmap_bodies.append(sub_blob)
        cur_off += len(sub_blob)
    cmap = struct.pack(">HH", 0, len(cmap_subtables)) + b"".join(cmap_records) + b"".join(cmap_bodies)

    # glyf & loca
    offsets: list[int] = [0]
    glyf_parts: list[bytes] = []
    pos = 0
    for blob in glyph_blobs:
        padded = _pad4(blob)
        glyf_parts.append(padded)
        pos += len(padded)
        offsets.append(pos)
    glyf = b"".join(glyf_parts)
    if index_to_loc_format == 0:
        loca = struct.pack(f">{len(offsets)}H", *(o // 2 for o in offsets))
    else:
        loca = struct.pack(f">{len(offsets)}I", *offsets)

    raw_tables: dict[bytes, bytes] = {
        b"cmap": cmap,
        b"glyf": glyf,
        b"head": bytes(head),
        b"hhea": bytes(hhea),
        b"hmtx": hmtx,
        b"loca": loca,
        b"maxp": maxp,
    }
    tags = sorted(raw_tables.keys())
    num_tables = len(tags)
    dir_header = struct.pack(">4sHHHH", b"\x00\x01\x00\x00", num_tables, 0, 0, 0)
    data_offset = 12 + num_tables * 16
    dir_entries: list[bytes] = []
    table_blobs: list[bytes] = []
    for tag in tags:
        blob = raw_tables[tag]
        padded = _pad4(blob)
        dir_entries.append(struct.pack(">4sIII", tag, 0, data_offset, len(blob)))
        table_blobs.append(padded)
        data_offset += len(padded)

    return dir_header + b"".join(dir_entries) + b"".join(table_blobs)


def _assemble_ttc(sfnt_list: list[bytes]) -> bytes:
    """Wrap multiple SFNT fonts into a valid TrueType Collection (.ttc) byte stream."""
    n = len(sfnt_list)
    ttc_header_size = 12 + n * 4
    sfnt_offsets: list[int] = []
    shifted_sfnts: list[bytes] = []

    cursor = ttc_header_size
    for sfnt in sfnt_list:
        sfnt_offsets.append(cursor)
        # Relocate every table offset in the SFNT table directory by cursor
        sfnt_buf = bytearray(sfnt)
        _ver, num_tables = struct.unpack_from(">4sH", sfnt_buf, 0)
        for i in range(num_tables):
            entry_pos = 12 + i * 16
            (orig_off,) = struct.unpack_from(">I", sfnt_buf, entry_pos + 8)
            struct.pack_into(">I", sfnt_buf, entry_pos + 8, orig_off + cursor)
        padded = _pad4(bytes(sfnt_buf))
        shifted_sfnts.append(padded)
        cursor += len(padded)

    ttc_header = struct.pack(">4sHHI", b"ttcf", 1, 0, n) + struct.pack(f">{n}I", *sfnt_offsets)
    return ttc_header + b"".join(shifted_sfnts)


def _signature(polylines: list[list[tuple[float, float]]]) -> tuple[tuple[tuple[float, float], ...], ...]:
    return tuple(tuple((round(x, 4), round(y, 4)) for x, y in poly) for poly in polylines)


# ---------------------------------------------------------------------------
# 1. Real System TrueType CJK Font Tests (guarded if absent)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not has_system_cjk_font(), reason="No system TrueType CJK font installed")
def test_real_system_cjk_font_extracts_distinct_contours_and_valid_bounds() -> None:
    font_path = discover_cjk_font_path()
    assert font_path is not None
    assert font_path.is_file()

    reader = TrueTypeFontReader(font_path)
    assert reader.units_per_em > 0
    assert reader.num_glyphs > 1000
    assert any(fmt in (4, 12) for fmt in reader.cmap_formats)

    sample = "嘉立创电源板"
    char_sigs: list[tuple[tuple[tuple[float, float], ...], ...]] = []
    fallback_sig = _signature(FALLBACK_GLYPH)

    for ch in sample:
        assert reader.has_glyph(ch)
        polys = reader.get_glyph_polylines(ch, bezier_steps=5)
        assert len(polys) >= 2, f"Expected multi-contour outline for {ch!r}"
        total_verts = sum(len(p) for p in polys)
        assert total_verts >= 30, f"Expected non-trivial vertex count for {ch!r}, got {total_verts}"
        for poly in polys:
            for gx, gy in poly:
                assert 0.0 <= gx <= 1.0
                assert -0.5 <= gy <= 0.5
        sig = _signature(polys)
        assert sig != fallback_sig
        char_sigs.append(sig)

    # Every character in "嘉立创电源板" must have completely unique outline geometry
    assert len(set(char_sigs)) == len(sample)

    # Verify LRU cache hit on second query
    before = reader.cache_info()
    _ = reader.get_glyph_polylines("嘉", bezier_steps=5)
    after = reader.cache_info()
    assert after["hits"] == before["hits"] + 1

    # Verify render_text_polylines bounds stay strictly inside centered DRC009 bbox
    cx, cy, height = 25.0, 15.0, 2.0
    text_w, text_h = text_metrics(sample, height)
    assert text_w == pytest.approx(len(sample) * height * 0.6)
    assert text_h == pytest.approx(height)

    rendered = render_text_polylines(sample, cx, cy, height, use_system_font=True)
    assert len(rendered) >= 15
    xs = [pt.x for poly in rendered for pt in poly]
    ys = [pt.y for poly in rendered for pt in poly]
    assert min(xs) >= cx - text_w * 0.5 - 1e-6
    assert max(xs) <= cx + text_w * 0.5 + 1e-6
    assert min(ys) >= cy - height * 0.5 - 1e-6
    assert max(ys) <= cy + height * 0.5 + 1e-6
    assert (min(xs) + max(xs)) * 0.5 == pytest.approx(cx, abs=0.25)
    assert (min(ys) + max(ys)) * 0.5 == pytest.approx(cy, abs=0.25)


@pytest.mark.skipif(
    not Path(r"C:\Windows\Fonts\msyh.ttc").is_file(),
    reason="Windows msyh.ttc not present",
)
def test_real_windows_ttc_collection_and_composites() -> None:
    ttc_path = Path(r"C:\Windows\Fonts\msyh.ttc")
    r0 = TrueTypeFontReader(ttc_path, font_index=0)
    r1 = TrueTypeFontReader(ttc_path, font_index=1)
    assert r0.num_fonts >= 2
    assert 12 in r0.cmap_formats
    assert 4 in r0.cmap_formats

    # Both sub-fonts extract real CJK contours
    p0 = r0.get_glyph_polylines("电")
    p1 = r1.get_glyph_polylines("电")
    assert len(p0) >= 3 and sum(len(pl) for pl in p0) >= 30
    assert len(p1) >= 3 and sum(len(pl) for pl in p1) >= 30

    # Accented Latin glyphs in msyh.ttc use composite glyphs
    accented = r0.get_glyph_polylines("É")
    assert len(accented) >= 2
    assert sum(len(pl) for pl in accented) >= 10


@pytest.mark.skipif(
    not Path(r"C:\Windows\Fonts\Deng.ttf").is_file(),
    reason="Windows Deng.ttf not present",
)
def test_real_windows_deng_ttf_format12() -> None:
    reader = TrueTypeFontReader(Path(r"C:\Windows\Fonts\Deng.ttf"))
    assert 12 in reader.cmap_formats
    polys = reader.get_glyph_polylines("嘉")
    assert len(polys) >= 4
    assert sum(len(p) for p in polys) >= 80


# ---------------------------------------------------------------------------
# 2. Deterministic Synthetic TrueType (.ttf & .ttc) Parser Unit Tests
# ---------------------------------------------------------------------------

def test_synthetic_ttf_short_loca_format4_bezier_and_implied_midpoints(tmp_path: Path) -> None:
    # Glyph 0: .notdef empty
    g0 = b""
    # Glyph 1 ('A' via idRangeOffset==0): simple contour with single off-curve control point
    g1 = _encode_simple_glyf([
        [(100, 0, True), (500, 800, False), (900, 0, True)],
    ])
    # Glyph 2 ('中' via idRangeOffset!=0 glyphIdArray): consecutive off-curve points (implied midpoint!)
    g2 = _encode_simple_glyf([
        [(100, 100, True), (100, 700, False), (900, 700, False), (900, 100, True)],
    ])
    # Glyph 3 ('板' via idRangeOffset==0): ALL off-curve points (true oval/circle contour!)
    g3 = _encode_simple_glyf([
        [(200, 100, False), (200, 700, False), (800, 700, False), (800, 100, False)],
    ])

    # Segment 0: 'A' (0x0041) -> gid 1 using idDelta = 1 - 0x0041
    # Segment 1: '中' (0x4E2D) -> gid 2 using idRangeOffset pointing to glyphIdArray[0]=2
    #   segCount = 4 (3 real + 0xFFFF sentinel)
    #   For segment idx=1, bytes from idRangeOffset[1] to glyphIdArray[0] = (segCount - 1) * 2 = 6 bytes
    # Segment 2: '板' (0x677F) -> gid 3 using idDelta = 3 - 0x677F
    cmap4 = _build_cmap_format4(
        segments=[
            (0x0041, 0x0041, 1 - 0x0041, 0),
            (0x4E2D, 0x4E2D, 0, 6),
            (0x677F, 0x677F, 3 - 0x677F, 0),
        ],
        glyph_id_array=[2],
    )
    ttf_bytes = _assemble_sfnt(
        [g0, g1, g2, g3],
        cmap_subtables=[(3, 1, cmap4)],
        index_to_loc_format=0,
    )
    font_file = tmp_path / "synth_short.ttf"
    font_file.write_bytes(ttf_bytes)

    reader = TrueTypeFontReader(font_file, cache_size=2)
    assert reader.index_to_loc_format == 0
    assert reader.cmap_formats == (4,)
    assert reader.get_glyph_id("A") == 1
    assert reader.get_glyph_id("中") == 2
    assert reader.get_glyph_id("板") == 3
    assert reader.get_glyph_id("电") == 0

    # Check quadratic Bezier midpoint at t=0.5 for (100,0)-(500,800)-(900,0) -> (500, 400)
    raw_a = reader.get_glyph_contours_raw(1, bezier_steps=4)
    assert len(raw_a) == 1
    assert any(abs(x - 500.0) < 1e-6 and abs(y - 400.0) < 1e-6 for x, y in raw_a[0])

    # Check consecutive off-curve implied midpoint (500, 700)
    raw_zhong = reader.get_glyph_contours_raw(2, bezier_steps=4)
    assert len(raw_zhong) == 1
    assert any(abs(x - 500.0) < 1e-6 and abs(y - 700.0) < 1e-6 for x, y in raw_zhong[0])

    # Check all-off-curve contour generates closed smooth curve passing through all 4 midpoints
    raw_ban = reader.get_glyph_contours_raw(3, bezier_steps=4)
    assert len(raw_ban) == 1
    assert len(raw_ban[0]) == 17  # 4 curves * 4 steps + start point
    assert raw_ban[0][0] == pytest.approx(raw_ban[0][-1])
    assert any(abs(x - 500.0) < 1e-6 and abs(y - 700.0) < 1e-6 for x, y in raw_ban[0])
    assert any(abs(x - 500.0) < 1e-6 and abs(y - 100.0) < 1e-6 for x, y in raw_ban[0])

    # Verify normalized bounds and LRU eviction with cache_size=2
    for ch in ("A", "中", "板"):
        norm = reader.get_glyph_polylines(ch, bezier_steps=4)
        assert len(norm) == 1
        for nx, ny in norm[0]:
            assert 0.0 <= nx <= 1.0
            assert -0.5 <= ny <= 0.5
    assert reader.cache_info()["size"] == 2
    reader.clear_cache()
    assert reader.cache_info()["size"] == 0


def test_synthetic_ttf_format12_long_loca_and_composite_transforms(tmp_path: Path) -> None:
    # Glyph 0: empty
    g0 = b""
    # Glyph 1: base unit square (0,0)-(100,0)-(100,100)-(0,100)
    g1 = _encode_simple_glyf([
        [(0, 0, True), (100, 0, True), (100, 100, True), (0, 100, True)],
    ])
    # Glyph 2: composite with 2 components:
    #   comp1: 16-bit XY offset (200, 100) + uniform scale 2.0 (0x0001 | 0x0002 | 0x0008)
    #   comp2: 8-bit XY offset (50, 40) + 2x2 matrix (0, 1, -1, 0) [90 deg CCW] (0x0002 | 0x0080)
    g2 = _encode_composite_glyf([
        (0x0001 | 0x0002 | 0x0008, 1, 200, 100, (1.5,)),
        (0x0002 | 0x0080, 1, 50, 40, (0.0, 1.0, -1.0, 0.0)),
    ])
    # Glyph 3: composite using X/Y scale (0x0001 | 0x0002 | 0x0040)
    g3 = _encode_composite_glyf([
        (0x0001 | 0x0002 | 0x0040, 1, 10, 20, (1.0, 0.5)),
    ])
    # Glyph 4: composite using SCALED_COMPONENT_OFFSET (0x0800) + matched-point alignment (no 0x0002)
    g4 = _encode_composite_glyf([
        (0x0001 | 0x0002 | 0x0008 | 0x0800, 1, 100, 50, (1.5,)),
        (0x0000, 1, 2, 0, None),  # align component point 0 (0,0) onto parent point 2 (300, 225)
    ])

    # Format 12 maps U+20000 (supplementary CJK Ext B!) -> gid 2, U+20001 -> gid 3, U+20002 -> gid 4
    cmap12 = _build_cmap_format12([
        (0x0041, 0x0041, 1),
        (0x20000, 0x20002, 2),
    ])
    ttf_bytes = _assemble_sfnt(
        [g0, g1, g2, g3, g4],
        cmap_subtables=[(3, 10, cmap12)],
        index_to_loc_format=1,
    )
    font_file = tmp_path / "synth_fmt12.ttf"
    font_file.write_bytes(ttf_bytes)

    reader = TrueTypeFontReader(font_file)
    assert reader.index_to_loc_format == 1
    assert reader.cmap_formats == (12,)
    assert reader.get_glyph_id(0x20000) == 2
    assert reader.get_glyph_id(chr(0x20001)) == 3

    raw_comp = reader.get_glyph_contours_raw(2)
    assert len(raw_comp) == 2
    # First component: (0..100)*1.5 + (200, 100) => x in [200, 350], y in [100, 250]
    c0_xs = [p[0] for p in raw_comp[0]]
    c0_ys = [p[1] for p in raw_comp[0]]
    assert min(c0_xs) == pytest.approx(200.0)
    assert max(c0_xs) == pytest.approx(350.0)
    assert min(c0_ys) == pytest.approx(100.0)
    assert max(c0_ys) == pytest.approx(250.0)
    # Second component: rotated 90 deg CCW (x'=-y+50, y'=x+40) => x in [-50, 50], y in [40, 140]
    c1_xs = [p[0] for p in raw_comp[1]]
    c1_ys = [p[1] for p in raw_comp[1]]
    assert min(c1_xs) == pytest.approx(-50.0)
    assert max(c1_xs) == pytest.approx(50.0)
    assert min(c1_ys) == pytest.approx(40.0)
    assert max(c1_ys) == pytest.approx(140.0)

    # Third glyph: X/Y scale (1.0, 0.5) + offset (10, 20) => x in [10, 110], y in [20, 70]
    raw_xy = reader.get_glyph_contours_raw(3)
    assert len(raw_xy) == 1
    assert max(p[0] for p in raw_xy[0]) == pytest.approx(110.0)
    assert max(p[1] for p in raw_xy[0]) == pytest.approx(70.0)

    # Fourth glyph: scaled offset 1.5*(100, 50)=(150,75) => comp0 box [150..300]x[75..225],
    # point 2 is (300, 225), comp1 point 0 snapped onto (300, 225) => [300..400]x[225..325]
    raw_mp = reader.get_glyph_contours_raw(4)
    assert len(raw_mp) == 2
    assert min(p[0] for p in raw_mp[0]) == pytest.approx(150.0)
    assert max(p[0] for p in raw_mp[0]) == pytest.approx(300.0)
    assert min(p[1] for p in raw_mp[0]) == pytest.approx(75.0)
    assert max(p[1] for p in raw_mp[0]) == pytest.approx(225.0)
    assert min(p[0] for p in raw_mp[1]) == pytest.approx(300.0)
    assert max(p[0] for p in raw_mp[1]) == pytest.approx(400.0)
    assert min(p[1] for p in raw_mp[1]) == pytest.approx(225.0)
    assert max(p[1] for p in raw_mp[1]) == pytest.approx(325.0)

    # Render non-BMP supplementary character via render_text_polylines with explicit font_path
    polys = render_text_polylines(chr(0x20000), 10.0, 5.0, 2.0, font_path=font_file)
    assert len(polys) == 2


def test_synthetic_ttc_collection_reads_multiple_subfonts(tmp_path: Path) -> None:
    g0 = b""
    g_tri = _encode_simple_glyf([[(100, 0, True), (500, 800, True), (900, 0, True)]])
    g_sq = _encode_simple_glyf([[(100, 100, True), (900, 100, True), (900, 700, True), (100, 700, True)]])

    cmap4 = _build_cmap_format4([(0x4E2D, 0x4E2D, 1 - 0x4E2D, 0)])
    sfnt_0 = _assemble_sfnt([g0, g_tri], cmap_subtables=[(3, 1, cmap4)])
    sfnt_1 = _assemble_sfnt([g0, g_sq], cmap_subtables=[(3, 1, cmap4)])
    ttc_path = tmp_path / "dual.ttc"
    ttc_path.write_bytes(_assemble_ttc([sfnt_0, sfnt_1]))

    r0 = TrueTypeFontReader(ttc_path, font_index=0)
    r1 = TrueTypeFontReader(ttc_path, font_index=1)
    assert r0.num_fonts == 2
    assert r1.num_fonts == 2
    assert len(r0.get_glyph_polylines("中")[0]) == 4  # closed triangle
    assert len(r1.get_glyph_polylines("中")[0]) == 5  # closed square

    with pytest.raises(ValidationError, match="out of range"):
        TrueTypeFontReader(ttc_path, font_index=2)


def test_truetype_reader_rejects_invalid_and_corrupt_files(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="does not exist"):
        TrueTypeFontReader(tmp_path / "missing.ttf")

    bad_file = tmp_path / "not_a_font.ttf"
    bad_file.write_bytes(b"NOT_A_VALID_TTF_FILE")
    with pytest.raises(ValidationError):
        TrueTypeFontReader(bad_file)

    otto_file = tmp_path / "cff_only.otf"
    # Minimal OTTO header with 0 tables -> missing required TrueType glyf/loca tables
    otto_file.write_bytes(struct.pack(">4sHHHH", b"OTTO", 0, 0, 0, 0))
    with pytest.raises(ValidationError, match="missing required TrueType tables"):
        TrueTypeFontReader(otto_file)


# ---------------------------------------------------------------------------
# 3. Pure-Python Built-In CJK Stroke Fallback Font Tests
# ---------------------------------------------------------------------------

def test_builtin_cjk_stroke_dictionary_covers_all_required_pcb_chars_uniquely() -> None:
    assert len(CJK_STROKE_GLYPHS) >= 52
    fallback_sig = _signature(FALLBACK_GLYPH)
    seen_sigs: dict[tuple[tuple[tuple[float, float], ...], ...], str] = {}

    for ch in REQUIRED_PCB_CJK_CHARS:
        assert ch in CJK_STROKE_GLYPHS, f"Missing required PCB CJK stroke glyph: {ch!r}"
        strokes = CJK_STROKE_GLYPHS[ch]
        assert len(strokes) >= 1
        for poly in strokes:
            assert len(poly) >= 2
            for gx, gy in poly:
                assert 0.0 <= gx <= 1.0, f"{ch!r} x={gx} out of [0, 1]"
                assert -0.5 <= gy <= 0.5, f"{ch!r} y={gy} out of [-0.5, 0.5]"
        sig = _signature(strokes)
        assert sig != fallback_sig, f"{ch!r} collapsed to fallback box!"
        assert sig not in seen_sigs, f"{ch!r} duplicates stroke geometry of {seen_sigs[sig]!r}"
        seen_sigs[sig] = ch


def test_builtin_cjk_stroke_fallback_renders_unique_multistroke_polylines() -> None:
    sample = "电源板子输入输出"
    cx, cy, height = 20.0, 10.0, 1.5
    text_w, text_h = text_metrics(sample, height)

    rendered = render_text_polylines(sample, cx, cy, height, use_system_font=False)
    assert len(rendered) >= 25  # rich multi-stroke characters, far more than 8 fallback boxes

    xs = [pt.x for poly in rendered for pt in poly]
    ys = [pt.y for poly in rendered for pt in poly]
    assert min(xs) >= cx - text_w * 0.5 - 1e-6
    assert max(xs) <= cx + text_w * 0.5 + 1e-6
    assert min(ys) >= cy - text_h * 0.5 - 1e-6
    assert max(ys) <= cy + text_h * 0.5 + 1e-6

    # Verify each unique character renders distinct multi-stroke geometry (not identical boxes)
    fallback_single = render_text_polylines("\u9fa0", 0.0, 0.0, 1.0, use_system_font=False)
    fallback_sig = tuple(tuple((round(p.x, 4), round(p.y, 4)) for p in poly) for poly in fallback_single)
    per_char_sigs = set()
    for ch in set(sample):
        single = render_text_polylines(ch, 0.0, 0.0, 1.0, use_system_font=False)
        assert len(single) >= 2
        sig = tuple(tuple((round(p.x, 4), round(p.y, 4)) for p in poly) for poly in single)
        assert sig != fallback_sig
        per_char_sigs.add(sig)
    assert len(per_char_sigs) == len(set(sample))

    # Rare unmapped CJK character still gracefully falls back to 5-point closed box
    assert len(fallback_single) == 1
    assert len(fallback_single[0]) == 5


# ---------------------------------------------------------------------------
# 4. ASCII, DRC009 Alignment, Rotation + Mirroring, Empty/Space & Fallbacks
# ---------------------------------------------------------------------------

def test_ascii_drc009_bbox_rotation_and_mirroring_order() -> None:
    assert "A" in ASCII_STROKE_GLYPHS
    # Centered "ABCDEFGHIJ" (len=10, h=1.0 -> w=6.0) at (10, 10) spans x=[7, 13], y=[9.5, 10.5]
    polys = render_text_polylines("ABCDEFGHIJ", 10.0, 10.0, 1.0, rotation_deg=0.0, mirrored=False)
    assert len(polys) >= 12
    xs = [pt.x for poly in polys for pt in poly]
    ys = [pt.y for poly in polys for pt in poly]
    assert min(xs) >= 7.0 - 1e-6
    assert max(xs) <= 13.0 + 1e-6
    assert (min(xs) + max(xs)) * 0.5 == pytest.approx(10.0, abs=0.05)
    assert min(ys) == pytest.approx(9.5, abs=1e-6)
    assert max(ys) == pytest.approx(10.5, abs=1e-6)

    # Rotation=90, mirrored=True reverses X before CCW 90 -> centered vertically within [10-half_w, 10+half_w]
    rot_polys = render_text_polylines("REV1", 10.0, 10.0, 1.0, rotation_deg=90.0, mirrored=True)
    assert len(rot_polys) >= 4
    r_xs = [pt.x for poly in rot_polys for pt in poly]
    r_ys = [pt.y for poly in rot_polys for pt in poly]
    half_w = 4 * 1.0 * 0.6 * 0.5
    assert min(r_xs) == pytest.approx(9.5, abs=1e-6)
    assert max(r_xs) == pytest.approx(10.5, abs=1e-6)
    assert min(r_ys) >= 10.0 - half_w - 1e-6
    assert max(r_ys) <= 10.0 + half_w + 1e-6
    # First char 'R' sits near +half_w (top), last char '1' near -half_w (bottom)
    assert rot_polys[0][0].y > rot_polys[-1][-1].y

    # CJK text rotated 90 deg + mirrored follows exact same order & bounds
    cjk_rot = render_text_polylines(
        "电源板", 10.0, 10.0, 2.0, rotation_deg=90.0, mirrored=True, use_system_font=False
    )
    cjk_half_w = 3 * 2.0 * 0.6 * 0.5
    c_xs = [pt.x for poly in cjk_rot for pt in poly]
    c_ys = [pt.y for poly in cjk_rot for pt in poly]
    assert min(c_xs) >= 9.0 - 1e-6
    assert max(c_xs) <= 11.0 + 1e-6
    assert min(c_ys) >= 10.0 - cjk_half_w - 1e-6
    assert max(c_ys) <= 10.0 + cjk_half_w + 1e-6
    assert cjk_rot[0][0].y > cjk_rot[-1][-1].y


def test_mixed_ascii_cjk_empty_space_and_invalid_font_path_fallback(tmp_path: Path) -> None:
    # Empty & whitespace strings return [] cleanly while text_metrics obeys DRC009 minimum width
    assert render_text_polylines("", 5.0, 5.0, 1.0) == []
    assert render_text_polylines("   ", 5.0, 5.0, 1.0) == []
    assert render_text_polylines("\u3000 ", 5.0, 5.0, 1.0) == []
    assert text_metrics("", 2.0) == (pytest.approx(1.2), pytest.approx(2.0))
    assert text_metrics("A", 2.0) == (pytest.approx(1.2), pytest.approx(2.0))
    assert text_metrics("电源板", 2.0) == (pytest.approx(3.6), pytest.approx(2.0))

    # Invalid explicit font_path gracefully falls back to built-in CJK stroke glyphs
    missing_font = tmp_path / "does_not_exist.ttf"
    corrupt_font = tmp_path / "corrupt.ttf"
    corrupt_font.write_bytes(b"corrupt")

    expected_fallback = render_text_polylines("电源板5V", 10.0, 10.0, 1.2, use_system_font=False)
    from_missing = render_text_polylines(
        "电源板5V", 10.0, 10.0, 1.2, use_system_font=True, font_path=missing_font
    )
    from_corrupt = render_text_polylines(
        "电源板5V", 10.0, 10.0, 1.2, use_system_font=True, font_path=corrupt_font
    )
    assert from_missing == expected_fallback
    assert from_corrupt == expected_fallback
    assert len(from_missing) >= 15

    # Boundary validation on invalid numeric parameters
    with pytest.raises(ValidationError):
        text_metrics("OK", 0.0)
    with pytest.raises(ValidationError):
        render_text_polylines("OK", math.nan, 0.0, 1.0)
    with pytest.raises(ValidationError):
        render_text_polylines("OK", 0.0, 0.0, -1.0)
    with pytest.raises(ValidationError):
        render_text_polylines("OK", 0.0, 0.0, 1.0, bezier_steps=0)
    with pytest.raises(ValidationError):
        render_text_polylines("OK", 0.0, 0.0, 1.0, bezier_steps=True)
