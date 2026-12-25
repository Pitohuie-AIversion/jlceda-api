"""Comprehensive unit and real-sample tests for native EasyEDA Pro core, JSONL, SQLite, and library mappers."""

from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import stat
import zipfile
from pathlib import Path

import pytest
from pydantic import ValidationError as PydanticValidationError

from jlceda.catalog import _scan_ast_stubs
from jlceda.core.errors import NotFoundError, SecurityError, ValidationError
from jlceda.core.geometry import Point2D, polygon_area, polygon_is_simple
from jlceda.core.validation import require_uuid
from jlceda.dmt import (
    DMT_Project,
    DMT_ProjectInfo,
    convert_project,
    inspect_archive,
    read_native_project,
    write_native_project,
)
from jlceda.dmt.native.jsonl import (
    detect_archive_format,
    parse_v2_jsonl,
    parse_v3_stream,
    serialize_v2_jsonl,
    serialize_v3_stream,
)
from jlceda.dmt.native.lib_mapper import (
    export_v2_footprint,
    export_v2_library,
    export_v2_symbol,
    export_v3_footprint_doc,
    export_v3_symbol_doc,
    import_native_library,
    import_v2_footprint,
    import_v2_symbol,
    import_v3_footprint_doc,
    import_v3_symbol_doc,
)
from jlceda.dmt.native.models import (
    NATIVE_HOLE_LAYER_ID,
    PCB_NATIVE_TO_MM,
    SCH_NATIVE_TO_MM,
    ArchiveFormat,
    NativeConversionWarning,
    NativeExportReport,
    NativeImportReport,
    arc_from_endpoints_and_sweep,
    arc_from_three_points,
    clean_simple_polygon,
    decode_v2_single_path,
    encode_v2_polyline_path,
    mm_to_pcb,
    mm_to_sch,
    mm_to_sch_y,
    pcb_to_mm,
    sanitize_uuid,
    sch_to_mm,
    sch_y_to_mm,
)
from jlceda.dmt.native.sqlite_reader import read_eprj2_sqlite
from jlceda.lib.models import (
    LIB_Classification,
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_Symbol,
    LIB_SymbolPin,
    PadShape,
    PadType,
    PinElectricalType,
)

SAMPLE_DIR = Path(r"X:\Users\Administrator\Documents\LCEDA-Pro\example-projects")
QUICKSTART_EPRJ2 = SAMPLE_DIR / "示例工程_快速入门.eprj2"
SHELL3D_EPRJ2 = SAMPLE_DIR / "示例工程_3D外壳设计.eprj2"
FPC_EPRJ2 = SAMPLE_DIR / "示例工程_FPC补强设计.eprj2"
COLORSILK_EPRJ2 = SAMPLE_DIR / "示例工程_彩色丝印设计.eprj2"
SAMPLE_41128_EPRO2 = (
    SAMPLE_DIR
    / "示例工程_3D外壳设计_backup"
    / "示例工程_3D外壳设计_2026-12-23-15-41.epro2"
)


# ---------------------------------------------------------------------------
# 1. models.py: constants, Pydantic models, unit conversions, UUIDs, geometry
# ---------------------------------------------------------------------------


def test_constants_and_archive_format_enum() -> None:
    assert SCH_NATIVE_TO_MM == pytest.approx(0.254)
    assert PCB_NATIVE_TO_MM == pytest.approx(0.0254)
    assert NATIVE_HOLE_LAYER_ID == 47
    assert [f.value for f in ArchiveFormat] == [
        "jlceda_epro",
        "native_epro_v2",
        "native_epro2",
        "native_eprj2",
        "native_eprj3",
    ]


def test_pydantic_models_strict_jlc_base() -> None:
    warn = NativeConversionWarning(code="TEST_WARN", message="Example warning", source="sheet1")
    assert warn.record_tag == ""
    with pytest.raises(PydanticValidationError):
        NativeConversionWarning(code="X", message="Y", unknown_field="nope")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        warn.code = "   "

    imp = NativeImportReport(
        source_path="demo.epro",
        source_format=ArchiveFormat.NATIVE_EPRO_V2,
        project_name="Demo",
        schematic_count=1,
        sheet_count=2,
        board_count=1,
        device_count=10,
        symbol_count=8,
        footprint_count=7,
        warnings=[warn],
    )
    assert imp.sheet_count == 2
    with pytest.raises(ValidationError):
        NativeImportReport(
            source_path="demo.epro",
            source_format=ArchiveFormat.NATIVE_EPRO_V2,
            project_name="Demo",
            device_count=-1,
        )
    with pytest.raises(ValidationError):
        NativeImportReport(
            source_path="demo.epro",
            source_format=ArchiveFormat.NATIVE_EPRO_V2,
            project_name="Demo",
            board_count=True,  # type: ignore[arg-type]
        )

    exp = NativeExportReport(
        output_path="out.epro",
        target_format=ArchiveFormat.NATIVE_EPRO_V2,
        project_name="Demo",
        entries_written=["project.json"],
    )
    assert exp.entries_written == ["project.json"]
    with pytest.raises(PydanticValidationError):
        NativeExportReport(
            output_path="out.epro",
            target_format=ArchiveFormat.NATIVE_EPRO_V2,
            project_name="Demo",
            extra_key=123,  # type: ignore[call-arg]
        )


def test_unit_and_y_axis_conversions() -> None:
    # A3 frame BBOX 1655 x 1170 in 10 mil -> 420.37 x 297.18 mm
    assert sch_to_mm(1655.0) == pytest.approx(420.37)
    assert sch_to_mm(1170.0) == pytest.approx(297.18)
    assert mm_to_sch(sch_to_mm(123.45)) == pytest.approx(123.45)

    # Y-up vs Y-down flip
    assert sch_y_to_mm(10.0, y_down=False) == pytest.approx(2.54)
    assert sch_y_to_mm(10.0, y_down=True) == pytest.approx(-2.54)
    assert mm_to_sch_y(-2.54, y_down=True) == pytest.approx(10.0)
    assert mm_to_sch_y(2.54, y_down=False) == pytest.approx(10.0)
    assert math.copysign(1.0, sch_y_to_mm(0.0, y_down=True)) > 0.0

    # PCB 1 mil = 0.0254 mm (HDR-TH 2.54mm pitch = 100 mil; 80x60 mm board)
    assert pcb_to_mm(100.0) == pytest.approx(2.54)
    assert pcb_to_mm(3149.6063) == pytest.approx(80.0, abs=1e-4)
    assert pcb_to_mm(2362.2047) == pytest.approx(60.0, abs=1e-4)
    assert mm_to_pcb(2.54) == pytest.approx(100.0)

    for bad in (float("nan"), float("inf"), float("-inf"), True):
        with pytest.raises(ValidationError):
            sch_to_mm(bad)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            pcb_to_mm(bad)  # type: ignore[arg-type]


def test_sanitize_uuid_determinism_and_constraints() -> None:
    hex32 = "888c79afffcf4073951b3891116f2507"
    assert sanitize_uuid(hex32) == hex32
    assert sanitize_uuid("ie_123-abc") == "ie_123-abc"

    tricky_ids = [
        "3c810a1544706db5_$30968987fbc1647d~ie0_$bbbca101b360e299",
        "1N4148TR.1@group",
        "中文 ID 空格",
        "",
        "x" * 200,
    ]
    outputs = set()
    for raw in tricky_ids:
        s1 = sanitize_uuid(raw, prefix="comp")
        s2 = sanitize_uuid(raw, prefix="comp")
        assert s1 == s2
        assert require_uuid(s1) == s1
        assert 1 <= len(s1) <= 128
        outputs.add(s1)
    assert len(outputs) == len(tricky_ids)


def test_clean_simple_polygon_collinear_and_invalid_cases() -> None:
    # Rectangle with redundant collinear midpoints, duplicates, and explicit closing vertex
    noisy_rect = [
        Point2D(x=0.0, y=0.0),
        Point2D(x=5.0, y=0.0),
        Point2D(x=10.0, y=0.0),
        Point2D(x=10.0, y=0.0),
        Point2D(x=10.0, y=5.0),
        Point2D(x=10.0, y=10.0),
        Point2D(x=0.0, y=10.0),
        Point2D(x=0.0, y=5.0),
        Point2D(x=0.0, y=0.0),
    ]
    cleaned = clean_simple_polygon(noisy_rect)
    assert cleaned is not None
    assert len(cleaned) == 4
    assert polygon_is_simple(cleaned)
    assert polygon_area(cleaned) == pytest.approx(100.0)

    # Zero-width foldback spike on an edge is stripped cleanly
    spiky = [
        Point2D(x=0.0, y=0.0),
        Point2D(x=10.0, y=0.0),
        Point2D(x=15.0, y=0.0),
        Point2D(x=10.0, y=0.0),
        Point2D(x=10.0, y=10.0),
        Point2D(x=0.0, y=10.0),
    ]
    cleaned_spiky = clean_simple_polygon(spiky)
    assert cleaned_spiky is not None
    assert polygon_is_simple(cleaned_spiky)
    assert polygon_area(cleaned_spiky) == pytest.approx(100.0)

    # Invalid cases: <3 pts, all collinear, self-intersecting bowtie
    assert clean_simple_polygon([Point2D(x=0.0, y=0.0), Point2D(x=1.0, y=0.0)]) is None
    assert (
        clean_simple_polygon(
            [Point2D(x=0.0, y=0.0), Point2D(x=5.0, y=0.0), Point2D(x=10.0, y=0.0)]
        )
        is None
    )
    bowtie = [
        Point2D(x=0.0, y=0.0),
        Point2D(x=10.0, y=10.0),
        Point2D(x=10.0, y=0.0),
        Point2D(x=0.0, y=10.0),
    ]
    assert clean_simple_polygon(bowtie) is None


def test_arc_geometry_helpers() -> None:
    # CCW +90 deg quarter-circle on unit circle from (1,0) to (0,1)
    res_ccw = arc_from_endpoints_and_sweep(Point2D(x=1.0, y=0.0), Point2D(x=0.0, y=1.0), 90.0)
    assert res_ccw is not None
    c, r, s, e = res_ccw
    assert c.x == pytest.approx(0.0, abs=1e-9)
    assert c.y == pytest.approx(0.0, abs=1e-9)
    assert r == pytest.approx(1.0)
    assert s == pytest.approx(0.0)
    assert e == pytest.approx(90.0)

    # CW -90 deg from (0,1) to (1,0)
    res_cw = arc_from_endpoints_and_sweep(Point2D(x=0.0, y=1.0), Point2D(x=1.0, y=0.0), -90.0)
    assert res_cw is not None
    c2, r2, s2, e2 = res_cw
    assert (c2.x, c2.y, r2) == pytest.approx((0.0, 0.0, 1.0), abs=1e-9)
    assert e2 - s2 == pytest.approx(-90.0)

    # Major CCW +270 deg from (1,0) to (0,-1)
    res_maj = arc_from_endpoints_and_sweep(Point2D(x=1.0, y=0.0), Point2D(x=0.0, y=-1.0), 270.0)
    assert res_maj is not None
    c3, r3, s3, e3 = res_maj
    assert (c3.x, c3.y, r3) == pytest.approx((0.0, 0.0, 1.0), abs=1e-9)
    assert e3 - s3 == pytest.approx(270.0)

    # Semicircle +180 deg
    res_semi = arc_from_endpoints_and_sweep(Point2D(x=1.0, y=0.0), Point2D(x=-1.0, y=0.0), 180.0)
    assert res_semi is not None
    assert res_semi[1] == pytest.approx(1.0)

    # Degenerate sweep inputs
    assert arc_from_endpoints_and_sweep(Point2D(x=0.0, y=0.0), Point2D(x=1.0, y=0.0), 0.0) is None
    assert arc_from_endpoints_and_sweep(Point2D(x=0.0, y=0.0), Point2D(x=1.0, y=0.0), 360.0) is None
    assert arc_from_endpoints_and_sweep(Point2D(x=1.0, y=1.0), Point2D(x=1.0, y=1.0), 90.0) is None

    # 3-point arc CCW through (0, 1) and CW through (0, -1)
    a_ccw = arc_from_three_points(Point2D(x=1.0, y=0.0), Point2D(x=0.0, y=1.0), Point2D(x=-1.0, y=0.0))
    assert a_ccw is not None
    assert (a_ccw[0].x, a_ccw[0].y, a_ccw[1]) == pytest.approx((0.0, 0.0, 1.0), abs=1e-9)
    assert a_ccw[3] - a_ccw[2] == pytest.approx(180.0)

    a_cw = arc_from_three_points(Point2D(x=1.0, y=0.0), Point2D(x=0.0, y=-1.0), Point2D(x=-1.0, y=0.0))
    assert a_cw is not None
    assert a_cw[3] - a_cw[2] == pytest.approx(-180.0)

    # Collinear 3-point arc -> None
    assert arc_from_three_points(Point2D(x=0.0, y=0.0), Point2D(x=1.0, y=0.0), Point2D(x=2.0, y=0.0)) is None


def test_decode_and_encode_v2_single_path() -> None:
    # Quickstart 80 x 60 mm board outline: (0,0) top-left -> [0,80] x [-60,0]
    rect_pts, rect_closed = decode_v2_single_path(["R", 0, 0, 3149.6063, 2362.2047, 0, 0])
    assert rect_closed is True
    assert len(rect_pts) == 4
    xs = [p.x for p in rect_pts]
    ys = [p.y for p in rect_pts]
    assert min(xs) == pytest.approx(0.0, abs=1e-4)
    assert max(xs) == pytest.approx(80.0, abs=1e-4)
    assert min(ys) == pytest.approx(-60.0, abs=1e-4)
    assert max(ys) == pytest.approx(0.0, abs=1e-4)

    # Rounded rectangle path (len=7 with non-zero corner radius)
    rrect_pts, rrect_closed = decode_v2_single_path(["R", 0, 1000, 1000, 1000, 0, 100], arc_segments=16)
    assert rrect_closed is True
    cleaned_rrect = clean_simple_polygon(rrect_pts)
    assert cleaned_rrect is not None
    assert len(cleaned_rrect) > 4

    # 9-element panel rect variant from real sample
    p9_pts, p9_closed = decode_v2_single_path(["R", 0, 0, 100, 100, 11.811, 11.811, 0, 0])
    assert p9_closed is True
    assert len(p9_pts) == 4

    # Circle path
    circ_pts, circ_closed = decode_v2_single_path(["CIRCLE", 100, 200, 50], arc_segments=24)
    assert circ_closed is True
    assert len(circ_pts) == 24
    cleaned_circ = clean_simple_polygon(circ_pts)
    assert cleaned_circ is not None
    cx_mm, cy_mm, r_mm = pcb_to_mm(100), pcb_to_mm(200), pcb_to_mm(50)
    for pt in circ_pts:
        assert math.hypot(pt.x - cx_mm, pt.y - cy_mm) == pytest.approx(r_mm, abs=1e-6)

    # Command-driven L + ARC path
    cmd_pts, cmd_closed = decode_v2_single_path(
        [0, 0, "L", 100, 0, "ARC", 90, 200, 100, "L", 0, 100, 0, 0],
        arc_segments=8,
    )
    assert cmd_closed is True
    cleaned_cmd = clean_simple_polygon(cmd_pts)
    assert cleaned_cmd is not None

    # Flat numeric vertex list
    flat_pts, flat_closed = decode_v2_single_path([0, 0, 100, 0, 100, 100, 0, 0])
    assert flat_closed is True
    assert len(flat_pts) == 4

    # Encode / decode roundtrip
    poly = [Point2D(x=0.0, y=0.0), Point2D(x=10.0, y=0.0), Point2D(x=10.0, y=5.0), Point2D(x=0.0, y=5.0)]
    encoded = encode_v2_polyline_path(poly, closed=True)
    assert encoded[2] == "L"
    decoded, dec_closed = decode_v2_single_path(encoded)
    assert dec_closed is True
    cleaned_dec = clean_simple_polygon(decoded)
    assert cleaned_dec is not None
    assert polygon_area(cleaned_dec) == pytest.approx(50.0, abs=1e-4)


# ---------------------------------------------------------------------------
# 2. jsonl.py: V2 JSONL, V3 log streams, archive detection & Zip Slip defense
# ---------------------------------------------------------------------------


def test_v2_jsonl_parse_serialize_and_errors() -> None:
    sample = (
        '\ufeff["DOCTYPE","SYMBOL","1.0"]\n'
        "\n"
        "[]\n"
        '["HEAD",{"originX":0,"originY":0,"symbolType":2}]\n'
        '["POLY","e1",[-5,-6,5,6],false,"st1",0]\n'
    )
    recs = parse_v2_jsonl(sample)
    assert len(recs) == 3
    assert recs[0] == ["DOCTYPE", "SYMBOL", "1.0"]

    serialized = serialize_v2_jsonl(recs)
    assert parse_v2_jsonl(serialized) == recs

    with pytest.raises(ValidationError):
        parse_v2_jsonl('["LINE","e1",NaN]\n')
    with pytest.raises(ValidationError):
        parse_v2_jsonl('["LINE","e1",Infinity]\n')
    with pytest.raises(ValidationError):
        parse_v2_jsonl('{"not":"array"}\n')
    with pytest.raises(ValidationError):
        serialize_v2_jsonl([["LINE", float("nan")]])


def test_v3_stream_eventual_consistency_deletion_and_roundtrip() -> None:
    stream = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"doc1","client":"client_b","updateTime":100,"version":"1"}|',
            '{"type":"META","id":"META","ticket":2}||{"title":"BoardA"}|',
            '{"type":"LINE","id":"e1","ticket":3}||{"startX":0,"startY":0,"endX":100,"endY":0,"width":10}|',
            '{"type":"LINE","id":"e2","ticket":4}||{"startX":0,"startY":10,"endX":50,"endY":10,"width":10}|',
            # Newer ticket updates e1
            '{"type":"LINE","id":"e1","ticket":5}||{"startX":0,"startY":0,"endX":200,"endY":0,"width":12}|',
            # Delete e2
            '{"type":"LINE","id":"e2","ticket":6}||""|',
            # Older ticket for e2 must NOT resurrect it
            '{"type":"LINE","id":"e2","ticket":5}||{"startX":1,"startY":1,"endX":2,"endY":2,"width":5}|',
            # Equal ticket tie-break: smaller client ("client_a" < "client_b") wins!
            '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"doc1","client":"client_a","updateTime":100,"version":"1"}|',
            '{"type":"LINE","id":"e1","ticket":5}||{"startX":0,"startY":0,"endX":300,"endY":0,"width":15}|',
            # Second document deleted via DELETE_DOC
            '{"type":"DOCHEAD","ticket":1}||{"docType":"SYMBOL","uuid":"deleted_sym","client":"c1","updateTime":100,"version":"1"}|',
            '{"type":"META","id":"META","ticket":2}||{"title":"Gone"}|',
            '{"type":"DELETE_DOC","ticket":3}||""|',
        ]
    )
    docs = parse_v3_stream(stream)
    assert len(docs) == 1
    doc = docs[0]
    assert doc["doc_head"]["uuid"] == "doc1"
    assert doc["doc_head"]["client"] == "client_a"
    assert ("LINE", "e2") not in doc["records"]
    assert doc["records"][("LINE", "e1")]["endX"] == 300
    assert doc["records"][("META", "META")]["title"] == "BoardA"
    assert [r["id"] for r in doc["ordered_records"]] == ["META", "e1"]

    # Roundtrip serialize -> parse
    dumped = serialize_v3_stream(docs)
    reparsed = parse_v3_stream(dumped)
    assert len(reparsed) == 1
    assert reparsed[0]["doc_head"]["uuid"] == "doc1"
    assert reparsed[0]["records"] == doc["records"]

    # Error cases
    with pytest.raises(ValidationError):
        parse_v3_stream('{"type":"LINE"} {"missing":"delimiter"}')
    with pytest.raises(ValidationError):
        parse_v3_stream('{"type":"LINE","id":"e1","ticket":1}||{"x":NaN}|')


def test_v3_stream_triple_pipe_tombstones_and_validation_errors() -> None:
    stream = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"pcb1","client":"c1","updateTime":10,"version":"1"}|',
            '{"type":"META","id":"META","ticket":2}||{"title":"Board3D"}|',
            '{"type":"RULE","ticket":10,"id":"[\\"RULE\\",\\"SAFE\\",\\"Common\\"]"}||{"clearance":10}|',
            '{"type":"RULE_SELECTOR","ticket":11,"id":"rs1"}||{"rule":"Common"}|',
            '{"type":"FOOTPRINT_NET","ticket":12,"id":"fn1"}||{"net":"GND"}|',
            '{"type":"LINE","ticket":13,"id":"l_keep"}||{"startX":0,"startY":0,"endX":10,"endY":0}|',
            # Real 4.1.128 empty-payload deletion tombstones ending in `|||`
            '{"type":"RULE","ticket":20,"id":"[\\"RULE\\",\\"SAFE\\",\\"Common\\"]","firstTicket":10}|||',
            '{"type":"RULE_SELECTOR","ticket":21,"id":"rs1"}|||',
            '{"type":"FOOTPRINT_NET","ticket":22,"id":"fn1"}|||',
            # Two-pipe empty payload without third pipe (`outer||`) must parse identically
            '{"type":"LINE","ticket":23,"id":"l_two_pipe"}||{"startX":1,"startY":1,"endX":2,"endY":2}|',
            '{"type":"LINE","ticket":24,"id":"l_two_pipe"}||',
            # Revive via strictly newer ticket after `|||` tombstone
            '{"type":"RULE","ticket":25,"id":"[\\"RULE\\",\\"REVIVED\\"]"}|||',
            '{"type":"RULE","ticket":26,"id":"[\\"RULE\\",\\"REVIVED\\"]"}||{"clearance":12}|',
            # Older ticket must NOT resurrect `|||` deleted record
            '{"type":"RULE_SELECTOR","ticket":15,"id":"rs1"}||{"rule":"Stale"}|',
            # Document deleted via DELETE_DOC|||
            '{"type":"DOCHEAD","ticket":1}||{"docType":"SYMBOL","uuid":"sym_del1","client":"c1","updateTime":10,"version":"1"}|',
            '{"type":"META","id":"META","ticket":2}||{"title":"DelSym1"}|',
            '{"type":"DELETE_DOC","ticket":3}|||',
            # Document deleted via DELETE_DOC|| (without third pipe)
            '{"type":"DOCHEAD","ticket":1}||{"docType":"SYMBOL","uuid":"sym_del2","client":"c1","updateTime":10,"version":"1"}|',
            '{"type":"META","id":"META","ticket":2}||{"title":"DelSym2"}|',
            '{"type":"DELETE_DOC","ticket":3}||',
        ]
    )
    docs = parse_v3_stream(stream)
    assert len(docs) == 1
    doc = docs[0]
    assert doc["doc_head"]["uuid"] == "pcb1"
    assert ("RULE", '["RULE","SAFE","Common"]') not in doc["records"]
    assert ("RULE_SELECTOR", "rs1") not in doc["records"]
    assert ("FOOTPRINT_NET", "fn1") not in doc["records"]
    assert ("LINE", "l_two_pipe") not in doc["records"]
    assert ("LINE", "l_keep") in doc["records"]
    assert doc["records"][("RULE", '["RULE","REVIVED"]')]["clearance"] == 12

    # DOCHEAD||| and DOCTYPE||| must still fail validation
    with pytest.raises(ValidationError):
        parse_v3_stream('{"type":"DOCHEAD","ticket":1}|||')
    with pytest.raises(ValidationError):
        parse_v3_stream('{"type":"DOCTYPE","ticket":1}|||')

    # Lines lacking `||` (including single trailing `|`) must still fail validation
    with pytest.raises(ValidationError):
        parse_v3_stream('{"type":"LINE","ticket":1}|')
    with pytest.raises(ValidationError):
        parse_v3_stream('{"type":"LINE","ticket":1}')


def test_detect_archive_format_all_five_formats_and_errors(tmp_path: Path) -> None:
    # 1. jlceda .epro
    jlc_zip = tmp_path / "jlceda.epro"
    with zipfile.ZipFile(jlc_zip, "w") as zf:
        zf.writestr(
            "project.json",
            json.dumps({"uuid": "p1", "name": "Demo", "schematics": [], "boards": []}),
        )
        zf.writestr("libraries/library.json", json.dumps({}))
    assert detect_archive_format(jlc_zip) == ArchiveFormat.JLCEDA_EPRO

    # 2. Native V2 .epro
    v2_zip = tmp_path / "native_v2.epro"
    with zipfile.ZipFile(v2_zip, "w") as zf:
        zf.writestr(
            "project.json",
            json.dumps({"config": {"title": "NativeV2"}, "schematics": {}, "boards": {}}),
        )
        zf.writestr("SHEET/s1/1.esch", '["DOCTYPE","SCH","1.1"]\n')
    assert detect_archive_format(v2_zip) == ArchiveFormat.NATIVE_EPRO_V2

    # 3. Native V3 .epro2
    v3_zip = tmp_path / "native_v3.epro2"
    with zipfile.ZipFile(v3_zip, "w") as zf:
        zf.writestr("project2.json", json.dumps({"title": "NativeV3"}))
        zf.writestr("NativeV3.epru", '{"type":"DOCHEAD","ticket":1}||{"docType":"CONFIG","uuid":"CONFIG"}|\n')
    assert detect_archive_format(v3_zip) == ArchiveFormat.NATIVE_EPRO2

    # 4. Native V4 .eprj3 directory
    v4_dir = tmp_path / "my_v4_proj"
    v4_dir.mkdir()
    (v4_dir / "my_v4_proj.eprj3").write_text("{}", encoding="utf-8")
    assert detect_archive_format(v4_dir) == ArchiveFormat.NATIVE_EPRJ3

    # 5. Native SQLite .eprj2
    sq_path = tmp_path / "proj.eprj2"
    con = sqlite3.connect(sq_path)
    con.execute("CREATE TABLE projects (uuid TEXT, name TEXT)")
    con.commit()
    con.close()
    assert detect_archive_format(sq_path) == ArchiveFormat.NATIVE_EPRJ2

    # Corrupt / ambiguous cases raise ValidationError or NotFoundError
    bad_epro2 = tmp_path / "missing_epru.epro2"
    with zipfile.ZipFile(bad_epro2, "w") as zf:
        zf.writestr("project2.json", json.dumps({"title": "Broken"}))
    with pytest.raises(ValidationError):
        detect_archive_format(bad_epro2)

    ambiguous = tmp_path / "ambiguous.epro"
    with zipfile.ZipFile(ambiguous, "w") as zf:
        zf.writestr("project.json", json.dumps({"unknown": 123}))
    with pytest.raises(ValidationError):
        detect_archive_format(ambiguous)

    random_db = tmp_path / "not_easyeda.sqlite"
    con = sqlite3.connect(random_db)
    con.execute("CREATE TABLE unrelated (id INTEGER)")
    con.commit()
    con.close()
    with pytest.raises(ValidationError):
        detect_archive_format(random_db)

    garbage = tmp_path / "garbage.epro"
    garbage.write_bytes(b"not a zip or sqlite")
    with pytest.raises(ValidationError):
        detect_archive_format(garbage)

    with pytest.raises(NotFoundError):
        detect_archive_format(tmp_path / "does_not_exist.epro")


@pytest.mark.parametrize(
    "bad_entry",
    [
        "../escape.txt",
        "sub/../../escape.txt",
        "/abs/path.json",
        "dir\\winpath.json",
        "C:drive.json",
        "bad\x00name.json",
    ],
)
def test_detect_archive_format_rejects_zip_slip(tmp_path: Path, bad_entry: str) -> None:
    evil_zip = tmp_path / "evil.epro"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("project.json", json.dumps({"schematics": {}, "boards": {}}))
        info = zipfile.ZipInfo("placeholder")
        info.filename = bad_entry
        info.orig_filename = bad_entry
        zf.writestr(info, "evil")
    with pytest.raises(SecurityError):
        detect_archive_format(evil_zip)


def test_detect_archive_format_rejects_symlink_entry(tmp_path: Path) -> None:
    sym_zip = tmp_path / "symlink.epro"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zf.writestr("project.json", json.dumps({"schematics": {}, "boards": {}}))
        info = zipfile.ZipInfo("SHEET/link.esch")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(SecurityError):
        detect_archive_format(sym_zip)


# ---------------------------------------------------------------------------
# 3. sqlite_reader.py: synthetic WAL DB, opaque V3 error, and real .eprj2 files
# ---------------------------------------------------------------------------


def _create_synthetic_eprj2(db_path: Path, *, opaque_v3_only: bool = False) -> None:
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE db_versions (key TEXT, value TEXT);
        CREATE TABLE projects (uuid TEXT, name TEXT, cbb_project INTEGER, boards TEXT);
        CREATE TABLE schematics (uuid TEXT, name TEXT, display_name TEXT, sort TEXT);
        CREATE TABLE documents (
            uuid TEXT, title TEXT, display_title TEXT, docType INTEGER,
            dataStr TEXT, sheet_id INTEGER, schematic_uuid TEXT
        );
        CREATE TABLE components (
            uuid TEXT, title TEXT, display_title TEXT, description TEXT,
            docType INTEGER, dataStr TEXT, source TEXT
        );
        CREATE TABLE devices (
            uuid TEXT, title TEXT, display_title TEXT, description TEXT,
            source TEXT, footprint_type INTEGER, symbol_type INTEGER
        );
        CREATE TABLE attributes (key TEXT, value TEXT, device_uuid TEXT);
        CREATE TABLE resources (hash TEXT, dataStr TEXT, filename TEXT);
        CREATE TABLE history_data (id INTEGER, uuid TEXT, dataStr TEXT);
        CREATE TABLE project_structures (
            id INTEGER, ticket INTEGER, project_uuid TEXT, branch_uuid TEXT, structure TEXT
        );
        """
    )
    con.execute("INSERT INTO db_versions VALUES ('version', '25.10.31.1')")
    if opaque_v3_only:
        con.execute("INSERT INTO projects VALUES ('p_opaque', 'Opaque3D', 0, '{}')")
        con.execute("INSERT INTO history_data VALUES (1, 'h1', 'BASE64_OPAQUE_BLOB')")
    else:
        boards_json = json.dumps([{"sch": "sch1", "name": "MainBoard", "pcb": "pcb1"}])
        con.execute("INSERT INTO projects VALUES ('p1', 'SynthProj', 0, ?)", (boards_json,))
        con.execute("INSERT INTO schematics VALUES ('sch1', 'main', 'MainSch', 'sheet2,sheet1')")
        con.execute(
            "INSERT INTO documents VALUES ('sheet1', 'p1', 'P1', 1, ?, 1, 'sch1')",
            ('["DOCTYPE","SCH","1.1"]\n',),
        )
        con.execute(
            "INSERT INTO documents VALUES ('sheet2', 'p2', 'P2', 1, ?, 2, 'sch1')",
            ('["DOCTYPE","SCH","1.1"]\n',),
        )
        con.execute(
            "INSERT INTO documents VALUES ('pcb1', 'pcb', 'PCB1', 3, ?, 1, '')",
            ('["DOCTYPE","PCB","1.7"]\n',),
        )
        sym_str = serialize_v2_jsonl(
            [
                ["DOCTYPE", "SYMBOL", "1.0"],
                ["HEAD", {"symbolType": 2, "originX": 0, "originY": 0}],
                ["ATTR", "e1", "", "Designator", "R?", 0, 0, None, None, 0, "st2", 0],
                ["PIN", "p1", 1, 0, -20, 0, 10, 0, None, 0, 0, 1],
                ["ATTR", "a1", "p1", "NUMBER", "1", 0, 1, None, None, 0, "st2", 0],
                ["ATTR", "a2", "p1", "NAME", "1", 0, 1, None, None, 0, "st2", 0],
                ["PIN", "p2", 1, 1, 20, 0, 10, 180, None, 0, 0, 1],
                ["ATTR", "a3", "p2", "NUMBER", "2", 0, 1, None, None, 0, "st2", 0],
                ["ATTR", "a4", "p2", "NAME", "2", 0, 1, None, None, 0, "st2", 0],
            ]
        )
        fp_str = serialize_v2_jsonl(
            [
                ["DOCTYPE", "FOOTPRINT", "1.3"],
                ["PAD", "pad1", 0, "", 1, "1", -30, 0, 0, None, ["RECT", 30, 35, 0], [], 0, 0, 0, 1, 0, 2, 2, 0, 0, 0],
                ["PAD", "pad2", 0, "", 1, "2", 30, 0, 0, None, ["RECT", 30, 35, 0], [], 0, 0, 0, 1, 0, 2, 2, 0, 0, 0],
            ]
        )
        con.execute(
            "INSERT INTO components VALUES ('sym1', 'res', 'RES_0603', 'Resistor', 2, ?, '')",
            (sym_str,),
        )
        con.execute(
            "INSERT INTO components VALUES ('fp1', 'r0603', 'R0603', '0603', 4, ?, '')",
            (fp_str,),
        )
        con.execute(
            "INSERT INTO devices VALUES ('dev1', 'r10k', 'R_10K', '10k resistor', '', 4, 2)"
        )
        for k, v in (
            ("Symbol", "sym1"),
            ("Footprint", "fp1"),
            ("Designator", "R?"),
            ("Supplier Part", "C25804"),
            ("Manufacturer", "UNI-ROYAL"),
        ):
            con.execute("INSERT INTO attributes VALUES (?, ?, 'dev1')", (k, v))
        con.execute("INSERT INTO resources VALUES ('hash1', '[\"BLOB\"]', 'logo.png')")
    con.commit()
    con.close()
    # Clean up WAL sidecars created during setup so we verify read_eprj2_sqlite creates none.
    for ext in ("-shm", "-wal"):
        sidecar = db_path.with_name(db_path.name + ext)
        if sidecar.exists():
            sidecar.unlink()


def test_read_eprj2_sqlite_synthetic_and_no_sidecars(tmp_path: Path) -> None:
    db_path = tmp_path / "synth.eprj2"
    _create_synthetic_eprj2(db_path, opaque_v3_only=False)

    bundle = read_eprj2_sqlite(db_path)
    assert bundle["project_name"] == "SynthProj"
    assert bundle["boards"] == {"MainBoard": {"schematic": "sch1", "pcb": "pcb1"}}
    # Respects schematic sort order: sheet2 before sheet1
    assert [s["uuid"] for s in bundle["schematics"]["sch1"]["sheets"]] == ["sheet2", "sheet1"]
    assert set(bundle["sheet_texts"].keys()) == {"sheet1", "sheet2"}
    assert set(bundle["pcb_texts"].keys()) == {"pcb1"}
    assert bundle["devices"]["dev1"]["attributes"]["Supplier Part"] == "C25804"
    assert "hash1" in bundle["raw_meta"]["resources"]

    # Confirm strict read-only immutable URI created ZERO -shm/-wal sidecars
    assert not db_path.with_name(db_path.name + "-shm").exists()
    assert not db_path.with_name(db_path.name + "-wal").exists()


def test_read_eprj2_sqlite_opaque_v3_raises_clear_diagnostic(tmp_path: Path) -> None:
    db_path = tmp_path / "opaque.eprj2"
    _create_synthetic_eprj2(db_path, opaque_v3_only=True)

    with pytest.raises(ValidationError) as exc_info:
        read_eprj2_sqlite(db_path)
    assert exc_info.value.code == "OPAQUE_V3_HISTORY_DATA"
    assert "history_data" in exc_info.value.message
    assert ".epro2" in exc_info.value.message
    assert not db_path.with_name(db_path.name + "-shm").exists()
    assert not db_path.with_name(db_path.name + "-wal").exists()


# ---------------------------------------------------------------------------
# 4. lib_mapper.py: V2 & V3 symbol/footprint/library roundtrips
# ---------------------------------------------------------------------------


def test_v2_symbol_import_export_roundtrip() -> None:
    records = [
        ["DOCTYPE", "SYMBOL", "1.0"],
        ["HEAD", {"symbolType": 2, "originX": 0, "originY": 0, "version": "0.13.0"}],
        ["LINESTYLE", "st1", None, None, None, None],
        ["FONTSTYLE", "st2", None, None, None, None, None, None, None, None, None, 0],
        ["PART", "1N4148TR.1", {"BBOX": [-5.5, -6.5, 5.5, 6.5]}],
        ["ATTR", "e1", "", "Symbol", "1N4148TR", False, False, None, None, 0, "st2", 0],
        ["ATTR", "e2", "", "Designator", "D?", False, False, None, None, 0, "st2", 0],
        ["PIN", "e3", 1, 0, 20, 0, 15, 180, None, 0, 0, 1],
        ["ATTR", "e4", "e3", "NAME", "A", False, False, None, None, 0, "st2", 0],
        ["ATTR", "e5", "e3", "NUMBER", "2", False, False, None, None, 0, "st2", 0],
        ["ATTR", "e6", "e3", "Pin Type", "1N", False, False, None, None, 0, "st2", 0],
        ["PIN", "e7", 1, 1, -20, 0, 15, 0, None, 0, 0, 1],
        ["ATTR", "e8", "e7", "NAME", "C", False, False, None, None, 0, "st2", 0],
        ["ATTR", "e9", "e7", "NUMBER", "1", False, False, None, None, 0, "st2", 0],
        ["ATTR", "e10", "e7", "Pin Type", "OUT", False, False, None, None, 0, "st2", 0],
        ["POLY", "e11", [-5, -6, -5, 6], False, "st1", 0],
        ["RECT", "e12", -5, -5, 5, 5, 0, 0, 0, "st1", 0],
        ["CIRCLE", "e13", 0, 0, 4, "st1", 0],
        ["ARC", "e14", 5, 0, 0, 5, -5, 0, "st1", 0],
        ["TEXT", "e15", 0, 8, 0, "DIODE", "st2", 0],
    ]
    warnings: list[NativeConversionWarning] = []
    sym, extra = import_v2_symbol(
        "888c79afffcf4073951b3891116f2507",
        {"title": "1n4148tr", "display_title": "1N4148TR", "type": 2},
        records,
        warnings=warnings,
    )
    assert warnings == []
    assert sym.name == "1N4148TR"
    assert sym.designator_prefix == "D"
    assert len(sym.pins) == 2
    p2 = sym.get_pin("2")
    assert p2.pin_name == "A"
    assert p2.electrical_type == PinElectricalType.INPUT
    assert p2.x == pytest.approx(20 * 0.254)
    assert p2.length == pytest.approx(15 * 0.254)
    assert p2.rotation == pytest.approx(180.0)
    assert len(sym.graphics) == 5

    # Re-export and re-import roundtrip
    v2_recs = export_v2_symbol(sym, extra)
    sym2, _ = import_v2_symbol(sym.uuid, {"display_title": sym.name, "type": 2}, v2_recs, warnings=[])
    assert sym2.designator_prefix == "D"
    assert len(sym2.pins) == 2
    assert sym2.get_pin("2").x == pytest.approx(p2.x, abs=1e-4)
    assert sym2.get_pin("1").electrical_type == PinElectricalType.OUTPUT
    assert len(sym2.graphics) == 5


def test_v2_footprint_smd_tht_slot_npth_poly_roundtrip() -> None:
    records = [
        ["DOCTYPE", "FOOTPRINT", "1.3"],
        ["CANVAS", 0, 0, "mm", 10, 10, 5, 5],
        # SMD RECT
        ["PAD", "p1", 0, "", 1, "1", -50, 0, 0, None, ["RECT", 40, 60, 0], [], 0, 0, 0, 1, 0, 2, 2, 0, 0, 0],
        # THT ROUND ELLIPSE
        ["PAD", "p2", 0, "", 12, "2", 50, 0, 0, ["ROUND", 39.4, 39.4], ["ELLIPSE", 63, 63], [], 0, 0, 0, 1, 0, 2, 2, 0, 0, 0],
        # THT SLOTTED OVAL (slot length=145.7 mil, slot width=31.5 mil inside 78.7x181.1 mil oval)
        ["PAD", "p3", 0, "", 12, "3", 124, 92.5, 0, ["SLOT", 145.7, 31.5], ["OVAL", 78.7, 181.1], [], 0, 0, 90, 1, 0, 2, 2, 0, 0, 0],
        # NPTH mounting hole (plated=0)
        ["PAD", "p4", 0, "", 12, "", 200, 0, 0, ["ROUND", 100, 100], ["ELLIPSE", 100, 100], [], 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
        # Polygon pad + duplicate pad number "1"
        ["PAD", "p5", 0, "", 1, "1", 0, 100, 0, None, ["POLY", [0, 0, "L", 40, 0, 40, 40, 0, 40, 0, 0]], [], 0, 0, 0, 1, 0, 2, 2, 0, 0, 0],
        # Silkscreen graphics
        ["LINE", "l1", 0, "", 3, -100, -100, 100, -100, 6, 0],
        ["POLY", "pl1", 0, "", 3, 6, [-100, 100, "L", 100, 100], 0],
        ["STRING", "s1", 0, 3, 0, 120, "J1", "default", 40, 6, 0, 0, 0, 0, 0, 0, 0, 0],
    ]
    warnings: list[NativeConversionWarning] = []
    fp, extra = import_v2_footprint("fp_demo_01", {"display_title": "DEMO_FP"}, records, warnings=warnings)
    warn_codes = {w.code for w in warnings}
    assert {"SLOTTED_PAD_DRILL", "UNNUMBERED_PAD", "DUPLICATE_PAD_NUMBER", "POLYGON_PAD_ENVELOPE"} <= warn_codes
    assert fp.validate_footprint() == []
    assert len(fp.pads) == 5
    assert fp.get_pad("1").pad_type == PadType.SMD
    assert fp.get_pad("2").pad_type == PadType.THT
    assert fp.get_pad("2").shape == PadShape.ROUND
    assert fp.get_pad("3").pad_type == PadType.THT
    assert fp.get_pad("3").drill_diameter == pytest.approx(pcb_to_mm(31.5))
    assert fp.get_pad("M1").pad_type == PadType.NPTH
    assert fp.get_pad("1__2").shape == PadShape.POLYGON
    assert fp.courtyard is not None
    assert len(fp.silkscreen) == 3

    # Export preserves raw SLOT hole and raw POLY pad
    exported = export_v2_footprint(fp, extra)
    pad_rows = [r for r in exported if r[0] == "PAD"]
    assert len(pad_rows) == 5
    slot_row = next(r for r in pad_rows if r[5] == "3")
    assert slot_row[9][0] == "SLOT"
    poly_row = next(r for r in pad_rows if r[10][0] == "POLY")
    assert poly_row[5] == "1"


def test_import_export_native_library_disambiguation_and_virtual_fallback() -> None:
    sym_recs = [
        ["DOCTYPE", "SYMBOL", "1.0"],
        ["HEAD", {"symbolType": 2}],
        ["ATTR", "e1", "", "Designator", "R?", 0, 0, None, None, 0, "st2", 0],
        ["PIN", "p1", 1, 0, -20, 0, 10, 0, None, 0, 0, 1],
        ["ATTR", "a1", "p1", "NUMBER", "1", 0, 1, None, None, 0, "st2", 0],
        ["PIN", "p2", 1, 1, 20, 0, 10, 180, None, 0, 0, 1],
        ["ATTR", "a2", "p2", "NUMBER", "2", 0, 1, None, None, 0, "st2", 0],
    ]
    fp_recs = [
        ["DOCTYPE", "FOOTPRINT", "1.3"],
        ["PAD", "pad1", 0, "", 1, "1", -30, 0, 0, None, ["RECT", 30, 35, 0], [], 0, 0, 0, 1, 0, 2, 2, 0, 0, 0],
        ["PAD", "pad2", 0, "", 1, "2", 30, 0, 0, None, ["RECT", 30, 35, 0], [], 0, 0, 0, 1, 0, 2, 2, 0, 0, 0],
    ]
    fp_one_pad = [
        ["DOCTYPE", "FOOTPRINT", "1.3"],
        ["PAD", "pad1", 0, "", 1, "1", 0, 0, 0, None, ["RECT", 30, 35, 0], [], 0, 0, 0, 1, 0, 2, 2, 0, 0, 0],
    ]

    warnings: list[NativeConversionWarning] = []
    registry, meta = import_native_library(
        devices_meta={
            "dev_a": {
                "title": "R_10K",
                "display_title": "R_10K",
                "attributes": {"Symbol": "sym_a", "Footprint": "fp_a", "Designator": "R?", "Supplier Part": "C1"},
            },
            "dev_b": {
                "title": "R_10K",
                "display_title": "R_10K",
                "attributes": {"Symbol": "sym_b", "Footprint": "fp_b", "Designator": "R?"},
            },
        },
        symbols_meta={
            "sym_a": {"display_title": "RES", "type": 2},
            "sym_b": {"display_title": "RES", "type": 2},
        },
        footprints_meta={
            "fp_a": {"display_title": "0603", "type": 4},
            "fp_b": {"display_title": "0603", "type": 4},
        },
        symbol_records={"sym_a": sym_recs, "sym_b": sym_recs},
        footprint_records={"fp_a": fp_recs, "fp_b": fp_one_pad},
        warnings=warnings,
    )
    warn_codes = {w.code for w in warnings}
    assert {
        "SYMBOL_NAME_DISAMBIGUATED",
        "FOOTPRINT_NAME_DISAMBIGUATED",
        "DEVICE_NAME_DISAMBIGUATED",
        "DEVICE_PIN_MAP_INCOMPLETE",
    } <= warn_codes

    dev_a = registry.get_device("dev_a")
    dev_b = registry.get_device("dev_b")
    assert dev_a.is_virtual is False
    assert dev_a.pin_map == {"1": "1", "2": "2"}
    assert dev_a.classification == LIB_Classification.RESISTOR
    assert dev_a.lcsc_part == "C1"
    assert dev_b.is_virtual is True
    assert dev_b.footprint_uuid == "fp_b"

    exported = export_v2_library(registry, meta)
    assert set(exported["devices"].keys()) == {"dev_a", "dev_b"}
    assert exported["devices"]["dev_a"]["attributes"]["Symbol"] == "sym_a"
    assert exported["devices"]["dev_a"]["attributes"]["Footprint"] == "fp_a"
    assert len(exported["symbol_records"]["sym_a"]) >= 6
    assert len(exported["footprint_records"]["fp_a"]) >= 4


@pytest.mark.parametrize("y_down", [True, False])
def test_v3_symbol_doc_roundtrip_y_axis_and_pin_rotation(y_down: bool) -> None:
    original = LIB_Symbol(
        uuid="sym-v3-roundtrip",
        name="OPAMP_TEST",
        designator_prefix="U",
        pins=[
            LIB_SymbolPin(
                pin_number="1",
                pin_name="IN+",
                electrical_type=PinElectricalType.INPUT,
                x=-5.08,
                y=2.54,
                rotation=0.0,
                length=2.54,
            ),
            LIB_SymbolPin(
                pin_number="2",
                pin_name="OUT",
                electrical_type=PinElectricalType.OUTPUT,
                x=5.08,
                y=-2.54,
                rotation=180.0,
                length=2.54,
            ),
        ],
        graphics=[
            {"type": "rect", "id": "r1", "x1": -2.54, "y1": -2.54, "x2": 2.54, "y2": 2.54, "rx": 0.0, "ry": 0.0, "rotation": 0.0},
            {"type": "poly", "id": "pl1", "points": [[-2.54, 0.0], [2.54, 2.54]], "closed": False},
            {"type": "circle", "id": "c1", "cx": 0.0, "cy": 1.27, "r": 0.508},
            {"type": "arc", "id": "a1", "start": [2.54, 0.0], "refer": [0.0, 2.54], "end": [-2.54, 0.0]},
            {"type": "text", "id": "t1", "x": 0.0, "y": 5.08, "rotation": 0.0, "text": "AMP"},
        ],
    )
    v3_doc = export_v3_symbol_doc(original, y_down=y_down)

    # Verify V3 disk conventions directly on the exported payload!
    pin_recs = [r["data"] for r in v3_doc["ordered_records"] if r["type"] == "PIN"]
    assert pin_recs[0]["rotation"] == pytest.approx(180.0)  # (0 + 180) % 360
    assert pin_recs[1]["rotation"] == pytest.approx(0.0)  # (180 + 180) % 360
    expected_y = -10.0 if y_down else 10.0
    assert pin_recs[0]["y"] == pytest.approx(expected_y)

    # Full stream serialize -> parse -> import roundtrip
    stream = serialize_v3_stream([v3_doc])
    parsed_docs = parse_v3_stream(stream)
    assert len(parsed_docs) == 1
    reimported, _ = import_v3_symbol_doc(parsed_docs[0], y_down=y_down, warnings=[])
    assert reimported.name == "OPAMP_TEST"
    assert reimported.designator_prefix == "U"
    p1 = reimported.get_pin("1")
    p2 = reimported.get_pin("2")
    assert p1.x == pytest.approx(-5.08, abs=1e-4)
    assert p1.y == pytest.approx(2.54, abs=1e-4)
    assert p1.rotation == pytest.approx(0.0)
    assert p2.y == pytest.approx(-2.54, abs=1e-4)
    assert p2.rotation == pytest.approx(180.0)
    assert len(reimported.graphics) == 5


def test_v3_footprint_doc_roundtrip() -> None:
    original = LIB_Footprint(
        uuid="fp-v3-roundtrip",
        name="HDR_2P_V3",
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.RECT,
                pad_type=PadType.THT,
                x=-1.27,
                y=0.0,
                width=1.8,
                height=1.8,
                drill_diameter=1.0,
                layer=12,
                rotation=0.0,
            ),
            LIB_FootprintPad(
                pad_number="2",
                shape=PadShape.ROUND,
                pad_type=PadType.SMD,
                x=1.27,
                y=0.0,
                width=1.2,
                height=1.2,
                drill_diameter=0.0,
                layer=1,
                rotation=90.0,
            ),
            LIB_FootprintPad(
                pad_number="M1",
                shape=PadShape.ROUND,
                pad_type=PadType.NPTH,
                x=0.0,
                y=2.54,
                width=2.0,
                height=2.0,
                drill_diameter=2.0,
                layer=12,
                rotation=0.0,
            ),
        ],
        silkscreen=[
            {"type": "line", "id": "l1", "layer": 3, "x1": -2.0, "y1": -1.5, "x2": 2.0, "y2": -1.5, "width": 0.15},
            {"type": "text", "id": "t1", "layer": 3, "x": 0.0, "y": -2.0, "text": "P1", "height": 1.0, "stroke_width": 0.15, "rotation": 0.0},
        ],
    )
    v3_doc = export_v3_footprint_doc(original)
    stream = serialize_v3_stream([v3_doc])
    parsed = parse_v3_stream(stream)
    assert len(parsed) == 1

    warnings: list[NativeConversionWarning] = []
    reimported, _ = import_v3_footprint_doc(parsed[0], warnings=warnings)
    assert warnings == []
    assert reimported.name == "HDR_2P_V3"
    assert len(reimported.pads) == 3
    assert reimported.get_pad("1").pad_type == PadType.THT
    assert reimported.get_pad("1").drill_diameter == pytest.approx(1.0, abs=1e-3)
    assert reimported.get_pad("2").pad_type == PadType.SMD
    assert reimported.get_pad("2").shape == PadShape.ROUND
    assert reimported.get_pad("M1").pad_type == PadType.NPTH
    assert len(reimported.silkscreen) == 2


# ---------------------------------------------------------------------------
# 5. AST zero-stub invariant on all native core modules
# ---------------------------------------------------------------------------


def test_zero_ast_stubs_in_native_core_modules() -> None:
    package_root = Path(__file__).resolve().parents[1] / "src" / "jlceda"
    stubs = _scan_ast_stubs(package_root)
    owned = {
        "dmt/native/models.py",
        "dmt/native/jsonl.py",
        "dmt/native/sqlite_reader.py",
        "dmt/native/lib_mapper.py",
    }
    owned_stubs = [s for s in stubs if s["file"] in owned]
    assert owned_stubs == []


# ---------------------------------------------------------------------------
# 6. Real EasyEDA Pro 4.1.128 .eprj2 sample tests (guarded with skipif)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not QUICKSTART_EPRJ2.exists(), reason="Real EasyEDA Pro Quickstart .eprj2 not present")
def test_real_quickstart_eprj2_readonly_and_library_import(tmp_path: Path) -> None:
    # Copy to isolated temp directory to prove zero -shm/-wal sidecars are created on open.
    local_copy = tmp_path / QUICKSTART_EPRJ2.name
    shutil.copy2(QUICKSTART_EPRJ2, local_copy)

    assert detect_archive_format(local_copy) == ArchiveFormat.NATIVE_EPRJ2
    bundle = read_eprj2_sqlite(local_copy)

    assert not local_copy.with_name(local_copy.name + "-shm").exists()
    assert not local_copy.with_name(local_copy.name + "-wal").exists()

    assert bundle["project_name"] == "示例工程_快速入门"
    assert len(bundle["schematics"]) == 1
    assert len(bundle["sheet_texts"]) == 1
    assert len(bundle["pcbs"]) == 1
    assert len(bundle["boards"]) == 1
    assert len(bundle["devices"]) == 26
    assert len(bundle["symbols"]) == 26
    assert len(bundle["footprints"]) == 19

    sym_recs = {k: parse_v2_jsonl(v) for k, v in bundle["symbol_texts"].items() if v.strip()}
    fp_recs = {k: parse_v2_jsonl(v) for k, v in bundle["footprint_texts"].items() if v.strip()}
    warnings: list[NativeConversionWarning] = []
    registry, meta = import_native_library(
        bundle["devices"],
        bundle["symbols"],
        bundle["footprints"],
        sym_recs,
        fp_recs,
        warnings=warnings,
    )
    exported_lib = registry.export_library()
    assert len(exported_lib["devices"]) == 26
    assert len(exported_lib["symbols"]) == 26
    assert len(exported_lib["footprints"]) == 19

    v2_out = export_v2_library(registry, meta)
    assert len(v2_out["devices"]) == 26
    assert len(v2_out["symbol_records"]) == 26
    assert len(v2_out["footprint_records"]) == 19


@pytest.mark.skipif(not SHELL3D_EPRJ2.exists(), reason="Real EasyEDA Pro 3D Shell .eprj2 not present")
def test_real_3d_shell_eprj2_raises_clear_diagnostic_without_sidecars(tmp_path: Path) -> None:
    local_copy = tmp_path / SHELL3D_EPRJ2.name
    shutil.copy2(SHELL3D_EPRJ2, local_copy)

    assert detect_archive_format(local_copy) == ArchiveFormat.NATIVE_EPRJ2
    with pytest.raises(ValidationError) as exc_info:
        read_eprj2_sqlite(local_copy)

    assert exc_info.value.code == "OPAQUE_V3_HISTORY_DATA"
    assert "history_data" in exc_info.value.message
    assert ".epro2" in exc_info.value.message
    assert not local_copy.with_name(local_copy.name + "-shm").exists()
    assert not local_copy.with_name(local_copy.name + "-wal").exists()


@pytest.mark.skipif(
    not (FPC_EPRJ2.exists() and COLORSILK_EPRJ2.exists()),
    reason="Real EasyEDA Pro FPC/ColorSilk .eprj2 samples not present",
)
def test_real_fpc_and_colorsilk_eprj2_load_cleanly(tmp_path: Path) -> None:
    for sample in (FPC_EPRJ2, COLORSILK_EPRJ2):
        local_copy = tmp_path / sample.name
        shutil.copy2(sample, local_copy)
        bundle = read_eprj2_sqlite(local_copy)
        assert not local_copy.with_name(local_copy.name + "-shm").exists()
        assert not local_copy.with_name(local_copy.name + "-wal").exists()
        sym_recs = {k: parse_v2_jsonl(v) for k, v in bundle["symbol_texts"].items() if v.strip()}
        fp_recs = {k: parse_v2_jsonl(v) for k, v in bundle["footprint_texts"].items() if v.strip()}
        registry, meta = import_native_library(
            bundle["devices"],
            bundle["symbols"],
            bundle["footprints"],
            sym_recs,
            fp_recs,
            warnings=[],
        )
        v2_out = export_v2_library(registry, meta)
        assert len(v2_out["devices"]) == len(bundle["devices"])


# ---------------------------------------------------------------------------
# 7. EasyEDA Pro 4.1.128 project2.json compatibility & real .epro2 sample
# ---------------------------------------------------------------------------


def _make_minimal_project(
    name: str = "CompatProj",
    *,
    description: str = "",
    project2_meta: dict[str, object] | None = None,
) -> DMT_ProjectInfo:
    dmt = DMT_Project()
    info = dmt.create_project(name, description=description)
    sch = dmt.create_schematic("MainSch")
    dmt.create_board("MainPCB", schematic_uuid=sch.uuid)
    if project2_meta is not None:
        info.native_metadata = {"project2_meta": dict(project2_meta)}
    return info


@pytest.mark.parametrize(
    ("raw_cbb", "expected_cbb"),
    [
        (None, 0),
        (0, 0),
        (1, 1),
        (False, 0),
        (True, 1),
        ("0", 0),
        ("1", 1),
        ("true", 1),
        ("TRUE", 1),
        ("false", 0),
    ],
)
def test_write_native_epro2_project2_cbb_project_and_no_uuid(
    tmp_path: Path, raw_cbb: object, expected_cbb: int
) -> None:
    meta: dict[str, object] = {"uuid": "legacy-top-uuid-must-be-omitted"}
    if raw_cbb is not None:
        meta["cbb_project"] = raw_cbb
    info = _make_minimal_project("CbbCompat", project2_meta=meta)
    out = tmp_path / "cbb_compat.epro2"
    write_native_project(info, out, target_format=ArchiveFormat.NATIVE_EPRO2)

    with zipfile.ZipFile(out, "r") as zf:
        p2 = json.loads(zf.read("project2.json").decode("utf-8"))

    assert "uuid" not in p2
    assert type(p2["cbb_project"]) is int
    assert p2["cbb_project"] == expected_cbb
    assert p2["custom_tags"] == "[]"


@pytest.mark.parametrize(
    ("raw_tags", "expected_tags_str"),
    [
        (None, "[]"),
        ("", "[]"),
        ("   ", "[]"),
        ("[]", "[]"),
        ([], "[]"),
        (["tag1"], '["tag1"]'),
        ('["tag1", "tag2"]', '["tag1","tag2"]'),
        ("plain-tag", '["plain-tag"]'),
        ("{not-valid-json", '["{not-valid-json"]'),
    ],
)
def test_write_native_epro2_project2_custom_tags_normalization(
    tmp_path: Path, raw_tags: object, expected_tags_str: str
) -> None:
    meta: dict[str, object] = {}
    if raw_tags is not None:
        meta["custom_tags"] = raw_tags
    info = _make_minimal_project("TagsCompat", project2_meta=meta)
    out = tmp_path / "tags_compat.epro2"
    write_native_project(info, out, target_format=ArchiveFormat.NATIVE_EPRO2)

    with zipfile.ZipFile(out, "r") as zf:
        p2 = json.loads(zf.read("project2.json").decode("utf-8"))

    assert "uuid" not in p2
    assert isinstance(p2["custom_tags"], str)
    assert p2["custom_tags"] == expected_tags_str
    parsed = json.loads(p2["custom_tags"])
    assert isinstance(parsed, list)


def test_roundtrip_41128_and_legacy_epro2_archives(tmp_path: Path) -> None:
    epru_41128 = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1}||{"docType":"CONFIG","uuid":"CONFIG","client":"c1","updateTime":1,"version":"1"}|',
            '{"type":"CONFIG","id":"DEFAULT","ticket":2}||{"title":"Proj41128"}|',
            '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"pcb1","client":"c1","updateTime":1,"version":"1"}|',
            '{"type":"META","id":"META","ticket":2}||{"board":"brd1","title":"MainPCB"}|',
            '{"type":"RULE","id":"[\\"RULE\\",\\"SAFE\\",\\"Common\\"]","ticket":3}||{"clearance":10}|',
            '{"type":"RULE","id":"[\\"RULE\\",\\"SAFE\\",\\"Common\\"]","ticket":4}||',
            '{"type":"FOOTPRINT_NET","id":"fn1","ticket":5}|||',
        ]
    ) + "\n"

    # 1. 4.1.128 format: cbb_project=0, custom_tags="[]", no top-level uuid
    src_41128 = tmp_path / "src_41128.epro2"
    with zipfile.ZipFile(src_41128, "w") as zf:
        zf.writestr(
            "project2.json",
            json.dumps(
                {
                    "title": "Proj41128",
                    "cbb_project": 0,
                    "editorVersion": "4.1.128",
                    "introduction": "",
                    "description": "v41128",
                    "custom_tags": "[]",
                },
                ensure_ascii=False,
            ),
        )
        zf.writestr("Proj41128.epru", epru_41128)

    # 2. Legacy format: cbb_project=False, custom_tags=[], top-level uuid
    src_legacy = tmp_path / "src_legacy.epro2"
    with zipfile.ZipFile(src_legacy, "w") as zf:
        zf.writestr(
            "project2.json",
            json.dumps(
                {
                    "uuid": "legacy-project-uuid",
                    "title": "ProjLegacy",
                    "cbb_project": False,
                    "editorVersion": "2.2.0",
                    "introduction": "",
                    "description": "legacy",
                    "custom_tags": ["demo"],
                },
                ensure_ascii=False,
            ),
        )
        zf.writestr("ProjLegacy.epru", epru_41128)

    for src_path, expected_tags in [
        (src_41128, "[]"),
        (src_legacy, '["demo"]'),
    ]:
        proj, report = read_native_project(src_path)
        proj_second, _ = read_native_project(src_path)
        ins_first = inspect_archive(src_path)
        ins_second = inspect_archive(src_path)
        assert report.source_format == ArchiveFormat.NATIVE_EPRO2
        assert proj.uuid
        assert proj.uuid == proj_second.uuid == ins_first["uuid"] == ins_second["uuid"]

        rt_path = tmp_path / f"rt_{src_path.name}"
        write_native_project(proj, rt_path, target_format=ArchiveFormat.NATIVE_EPRO2)
        with zipfile.ZipFile(rt_path, "r") as zf:
            p2 = json.loads(zf.read("project2.json").decode("utf-8"))
        assert "uuid" not in p2
        assert type(p2["cbb_project"]) is int
        assert p2["cbb_project"] == 0
        assert p2["custom_tags"] == expected_tags

        reloaded, _ = read_native_project(rt_path)
        reloaded_again, _ = read_native_project(rt_path)
        assert reloaded.name == proj.name
        assert reloaded.uuid
        assert reloaded.uuid == reloaded_again.uuid == inspect_archive(rt_path)["uuid"]


@pytest.mark.skipif(
    not SAMPLE_41128_EPRO2.exists(),
    reason="Real EasyEDA Pro 4.1.128 .epro2 sample not present",
)
def test_real_41128_epro2_sample_parse_roundtrip_and_zero_sidecars(tmp_path: Path) -> None:
    def _sidecar_files() -> set[Path]:
        found: set[Path] = set()
        for pat in ("*-shm", "*-wal", "*-journal"):
            found.update(SAMPLE_DIR.rglob(pat))
        return found

    before_sidecars = _sidecar_files()

    assert detect_archive_format(SAMPLE_41128_EPRO2) == ArchiveFormat.NATIVE_EPRO2
    with zipfile.ZipFile(SAMPLE_41128_EPRO2, "r") as zf:
        epru_names = [n for n in zf.namelist() if n.endswith(".epru")]
        assert len(epru_names) == 1
        epru_text = zf.read(epru_names[0]).decode("utf-8")

    lines = epru_text.splitlines()
    assert len(lines) == 21855
    assert sum(1 for ln in lines if ln.endswith("|||")) == 34

    parsed_docs = parse_v3_stream(epru_text)
    assert len(parsed_docs) >= 210
    doc_types = [str(d["doc_head"].get("docType", "")) for d in parsed_docs]
    assert doc_types.count("DEVICE") == 85
    assert doc_types.count("SYMBOL") == 80
    assert doc_types.count("FOOTPRINT") == 46
    assert doc_types.count("PCB") == 2

    proj, report = read_native_project(SAMPLE_41128_EPRO2)
    assert report.source_format == ArchiveFormat.NATIVE_EPRO2
    assert proj.name == "示例工程_3D外壳设计"
    assert report.device_count == 85
    assert report.symbol_count >= 80
    assert report.footprint_count == 46
    assert report.board_count == 2

    # Roundtrip writeout preserves 4.1.128 project2.json schema
    rt_out = tmp_path / "rt_3d_shell.epro2"
    write_native_project(proj, rt_out, target_format=ArchiveFormat.NATIVE_EPRO2)
    with zipfile.ZipFile(rt_out, "r") as zf:
        p2 = json.loads(zf.read("project2.json").decode("utf-8"))
        rt_epru = zf.read(next(n for n in zf.namelist() if n.endswith(".epru"))).decode("utf-8")
    assert "uuid" not in p2
    assert type(p2["cbb_project"]) is int
    assert p2["cbb_project"] == 0
    assert p2["custom_tags"] == "[]"

    rt_docs = parse_v3_stream(rt_epru)
    hex32 = re.compile(r"^[0-9a-f]{32}$")
    for doc in rt_docs:
        head = doc["doc_head"]
        assert head.get("editVersion")
        if head.get("docType") not in ("CONFIG", "FONT"):
            uid = str(head.get("uuid", ""))
            assert hex32.fullmatch(uid), f"Expected 32-hex UUID for {head.get('docType')}, got {uid!r}"

    after_sidecars = _sidecar_files()
    assert after_sidecars == before_sidecars
    assert len(after_sidecars) == 0


def test_write_native_epro2_normalizes_uuids_edit_version_and_symbol_part(tmp_path: Path) -> None:
    from jlceda.dmt.project import DMT_Project
    from jlceda.lib.registry import LIB_LibrariesList

    dmt = DMT_Project()
    info = dmt.create_project("StdUuidCheck")
    sch = dmt.create_schematic("Main")
    dmt.create_board("MainPCB", schematic_uuid=sch.uuid)
    lib = LIB_LibrariesList(include_standard_parts=True)
    info.libraries = lib.export_library()

    out = tmp_path / "std_uuid_check.epro2"
    write_native_project(info, out, target_format=ArchiveFormat.NATIVE_EPRO2)

    with zipfile.ZipFile(out, "r") as zf:
        epru = zf.read(next(n for n in zf.namelist() if n.endswith(".epru"))).decode("utf-8")
    docs = parse_v3_stream(epru)
    hex32 = re.compile(r"^[0-9a-f]{32}$")
    sym_part_checked = 0
    for doc in docs:
        head = doc["doc_head"]
        dt = str(head.get("docType", ""))
        assert head.get("editVersion") == "4.1.128"
        if dt not in ("CONFIG", "FONT"):
            uid = str(head.get("uuid", ""))
            assert hex32.fullmatch(uid), f"Non-32-hex UUID for {dt}: {uid!r}"
        if dt == "SYMBOL":
            part_recs = [r for r in doc["ordered_records"] if r["type"] == "PART"]
            assert part_recs
            assert part_recs[0]["id"].endswith(".1")
            assert part_recs[0]["id"] != "part1"
            assert "title" in part_recs[0]["data"] and "BBOX" in part_recs[0]["data"]
            sym_part_checked += 1
    assert sym_part_checked > 0

    reloaded, report = read_native_project(out)
    assert report.source_format == ArchiveFormat.NATIVE_EPRO2
    assert reloaded.name == "StdUuidCheck"


def test_write_native_epro2_sch_net_flags_have_valid_symbol_and_device_refs(tmp_path: Path) -> None:
    from jlceda.eda import EdaAPI

    api = EdaAPI(workspace_root=tmp_path)
    info = api.dmt_Project.create_project("FlagRefCheck")
    sch = api.dmt_Project.create_schematic("Main")
    brd = api.dmt_Project.create_board("MainPCB", schematic_uuid=sch.uuid)
    api.bind_schematic(sch.pages[0].uuid)

    lib = api.lib_LibrariesList
    doc = api.sch_Document
    r_dev = lib.standard_part_for_value("R_0603", "1k")
    d_dev = lib.get_device("LED_0603")
    r1 = doc.place_device(r_dev, lib.get_symbol(r_dev.symbol_uuid), "R1", x=0.0, y=0.0, value="1k")
    d1 = doc.place_device(d_dev, lib.get_symbol(d_dev.symbol_uuid), "D1", x=30.0, y=0.0)
    doc.create_wire([r1.world_pin_position("2"), d1.world_pin_position("1")], net_name="LED_DRIVE")
    doc.create_net_flag("VCC_3V3", *r1.world_pin_position("1").to_tuple(), flag_type="POWER")
    doc.create_net_flag("GND", *d1.world_pin_position("2").to_tuple(), flag_type="GND")
    doc.create_net_flag("VCC_1V8", 15.0, 20.0, flag_type="POWER")

    api.bind_board(brd.uuid)
    api.pcb_Document.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    api.sync_schematic_to_pcb(auto_place_missing=True)
    api.sync_active_to_project()

    out = tmp_path / "flag_ref_check.epro2"
    write_native_project(info, out, target_format=ArchiveFormat.NATIVE_EPRO2)

    with zipfile.ZipFile(out, "r") as zf:
        epru = zf.read(next(n for n in zf.namelist() if n.endswith(".epru"))).decode("utf-8")
    docs = parse_v3_stream(epru)
    sym_uuids = {d["doc_head"]["uuid"] for d in docs if d["doc_head"].get("docType") == "SYMBOL"}
    dev_meta_by_uuid = {
        d["doc_head"]["uuid"]: next(
            r["data"] for r in d["ordered_records"] if r["type"] == "META"
        )
        for d in docs
        if d["doc_head"].get("docType") == "DEVICE"
    }
    sch_page = next(d for d in docs if d["doc_head"].get("docType") == "SCH_PAGE")
    attrs_by_parent: dict[str, dict[str, str]] = {}
    for rec in sch_page["ordered_records"]:
        if rec["type"] == "ATTR":
            pid = str(rec["data"].get("parentId", ""))
            attrs_by_parent.setdefault(pid, {})[str(rec["data"]["key"])] = str(rec["data"]["value"])

    components = [r for r in sch_page["ordered_records"] if r["type"] == "COMPONENT"]
    assert len(components) == 5
    flag_nets: dict[str, dict[str, str]] = {}
    for comp in components:
        cid = comp["id"]
        attrs = attrs_by_parent.get(cid, {})
        sym_ref = attrs.get("Symbol", "")
        dev_ref = attrs.get("Device", "")
        assert sym_ref in sym_uuids, f"Component {cid} has missing/dangling Symbol attr: {sym_ref!r}"
        assert dev_ref in dev_meta_by_uuid, f"Component {cid} has missing/dangling Device attr: {dev_ref!r}"
        assert dev_meta_by_uuid[dev_ref]["attributes"]["Symbol"] == sym_ref
        if "Global Net Name" in attrs:
            flag_nets[attrs["Global Net Name"]] = attrs

    assert set(flag_nets) == {"VCC_3V3", "GND", "VCC_1V8"}
    for net_name, attrs in flag_nets.items():
        assert attrs.get("Name") == net_name

    # Round-trip re-import keeps all flags classified as SCH_PrimitiveNetFlag
    reloaded, _ = read_native_project(out)
    from jlceda.sch.document import SCH_Document

    rt_doc = SCH_Document.from_dict(reloaded.schematics[0].pages[0].document_data)
    assert len(rt_doc.list_primitives("component")) == 2
    rt_flags = {f.net_name: f.flag_type for f in rt_doc.list_primitives("net_flag")}
    assert rt_flags == {"VCC_3V3": "POWER", "GND": "GND", "VCC_1V8": "POWER"}
