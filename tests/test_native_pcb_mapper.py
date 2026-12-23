"""Comprehensive tests for jlceda.dmt.native.pcb_mapper (V2 .epcb & V3 .epru/.epcb2)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from jlceda.core.geometry import Point2D, polygon_area
from jlceda.dmt.native.jsonl import (
    parse_v2_jsonl,
    parse_v3_stream,
    serialize_v2_jsonl,
    serialize_v3_stream,
)
from jlceda.dmt.native.lib_mapper import import_native_library
from jlceda.dmt.native.models import (
    NATIVE_HOLE_LAYER_ID,
    NativeConversionWarning,
    mm_to_pcb,
    pcb_to_mm,
)
from jlceda.dmt.native.pcb_mapper import (
    export_v2_pcb,
    export_v3_pcb,
    import_v2_pcb,
    import_v3_pcb,
)
from jlceda.dmt.native.sqlite_reader import read_eprj2_sqlite
from jlceda.lib.models import (
    LIB_Device,
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_Symbol,
    LIB_SymbolPin,
    PadShape,
    PadType,
)
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.primitives import (
    PCB_PrimitiveArc,
    PCB_PrimitiveComponent,
    PCB_PrimitiveHole,
    PCB_PrimitiveLine,
    PCB_PrimitivePad,
    PCB_PrimitivePour,
    PCB_PrimitiveRegion,
    PCB_PrimitiveText,
    PCB_PrimitiveVia,
)

_SAMPLE_DIR = Path(r"X:\Users\Administrator\Documents\LCEDA-Pro\example-projects")


def _make_test_library() -> tuple[LIB_LibrariesList, LIB_Footprint, LIB_Device]:
    lib = LIB_LibrariesList(include_standard_parts=False)
    sym = LIB_Symbol(
        uuid="sym-r-0603",
        name="SYM_R_0603",
        designator_prefix="R",
        pins=[
            LIB_SymbolPin(pin_number="1", pin_name="1", x=-2.54, y=0.0),
            LIB_SymbolPin(pin_number="2", pin_name="2", x=2.54, y=0.0),
        ],
    )
    fp = LIB_Footprint(
        uuid="fp-0603-custom",
        name="R0603",
        pads=[
            LIB_FootprintPad(
                pad_number="1",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=-0.8,
                y=0.0,
                width=0.8,
                height=0.9,
                layer=1,
            ),
            LIB_FootprintPad(
                pad_number="2",
                shape=PadShape.RECT,
                pad_type=PadType.SMD,
                x=0.8,
                y=0.0,
                width=0.8,
                height=0.9,
                layer=1,
            ),
        ],
    )
    dev = LIB_Device(
        uuid="dev-r-10k",
        name="R_10K",
        lcsc_part="C25804",
        symbol_uuid=sym.uuid,
        footprint_uuid=fp.uuid,
        pin_map={"1": "1", "2": "2"},
        attributes={"value": "10k"},
    )
    lib.register_symbol(sym)
    lib.register_footprint(fp)
    lib.register_device(dev)
    return lib, fp, dev


# ---------------------------------------------------------------------------
# 1. Layer-11 Board Outline & Inner Cutout Tests
# ---------------------------------------------------------------------------


def test_v2_outline_rect_top_left_convention() -> None:
    """Native 'R' rect (x, y, w, h) is TOP-LEFT spanning [x, x+w] x [y-h, y]."""
    lib, _, _ = _make_test_library()
    warnings: list[NativeConversionWarning] = []
    # Quickstart 80mm x 60mm rect at top-left (0, 0)
    records = [
        ["DOCTYPE", "PCB", "1.7"],
        ["POLY", "e102", 0, "", 11, 10, ["R", 0, 0, 3149.6063, 2362.2047, 0, 0], 1],
    ]
    board, _ = import_v2_pcb(records, doc_uuid="pcb-rect", name="RectBoard", lib_registry=lib, warnings=warnings)
    assert warnings == []
    outline = board.get_board_outline()
    assert len(outline) == 5
    xs = [p.x for p in outline]
    ys = [p.y for p in outline]
    assert min(xs) == pytest.approx(0.0, abs=1e-3)
    assert max(xs) == pytest.approx(80.0, abs=1e-3)
    assert min(ys) == pytest.approx(-60.0, abs=1e-3)
    assert max(ys) == pytest.approx(0.0, abs=1e-3)
    assert polygon_area(outline[:-1]) == pytest.approx(4800.0, rel=1e-4)


def test_v2_outline_chained_unordered_lines_arcs_and_cutout() -> None:
    """Unordered LINE+ARC segments on layer 11 chain into outer outline + inner CUTOUT region."""
    lib, _, _ = _make_test_library()
    warnings: list[NativeConversionWarning] = []
    # Outer stadium shape: straight top & bottom (x: 1000..3000, y: 0..2000) + two 180-deg semicircles
    # Plus an inner rectangular cutout made of 4 unordered/reversed LINE segments (1500..2500 x 500..1500)
    records = [
        ["DOCTYPE", "PCB", "1.7"],
        # Outer segments in scrambled order and mixed directions
        ["LINE", "o2", 0, "", 11, 3000, 2000, 1000, 2000, 10, 0],  # top edge right->left
        ["ARC", "o3", 0, "", 11, 3000, 0, 3000, 2000, 180, 10, 0],  # right semicircle CCW
        ["LINE", "o1", 0, "", 11, 1000, 0, 3000, 0, 10, 0],  # bottom edge left->right
        ["ARC", "o4", 0, "", 11, 1000, 2000, 1000, 0, 180, 10, 0],  # left semicircle CCW
        # Inner cutout segments (scrambled & reversed)
        ["LINE", "c3", 0, "", 11, 2500, 1500, 1500, 1500, 10, 0],
        ["LINE", "c1", 0, "", 11, 1500, 500, 2500, 500, 10, 0],
        ["LINE", "c4", 0, "", 11, 1500, 500, 1500, 1500, 10, 0],  # reversed direction
        ["LINE", "c2", 0, "", 11, 2500, 1500, 2500, 500, 10, 0],  # reversed direction
    ]
    board, meta = import_v2_pcb(records, doc_uuid="pcb-chain", name="ChainBoard", lib_registry=lib, warnings=warnings)
    assert warnings == []

    outline = board.get_board_outline()
    assert len(outline) >= 10
    # Expected stadium area = rect(2000x2000 mil) + pi * 1000^2 mil^2
    rect_mm2 = pcb_to_mm(2000) * pcb_to_mm(2000)
    circ_mm2 = math.pi * (pcb_to_mm(1000) ** 2)
    assert polygon_area(outline[:-1]) == pytest.approx(rect_mm2 + circ_mm2, rel=0.03)

    cutouts = [
        p for p in board.list_primitives(kind="region")
        if isinstance(p, PCB_PrimitiveRegion) and p.region_type == "CUTOUT"
    ]
    assert len(cutouts) == 1
    assert cutouts[0].layer == int(PCB_LayerId.BOARD_OUTLINE)
    expected_cutout_area = pcb_to_mm(1000) * pcb_to_mm(1000)
    assert polygon_area(cutouts[0].points) == pytest.approx(expected_cutout_area, rel=1e-4)

    # Roundtrip V2 and V3 preserve outline + cutout!
    v2_rt_recs = export_v2_pcb(board, lib_registry=lib, pcb_native_meta=meta)
    rt_warns: list[NativeConversionWarning] = []
    board_v2, _ = import_v2_pcb(v2_rt_recs, doc_uuid="pcb-chain", name="ChainBoard", lib_registry=lib, warnings=rt_warns)
    assert rt_warns == []
    assert len(board_v2.get_board_outline()) == len(outline)
    assert len([p for p in board_v2.list_primitives(kind="region") if p.region_type == "CUTOUT"]) == 1

    v3_doc = export_v3_pcb(board, pcb_uuid="pcb-chain", board_uuid="b1", lib_registry=lib, pcb_native_meta=meta)
    v3_stream = serialize_v3_stream([v3_doc])
    v3_parsed = parse_v3_stream(v3_stream)
    v3_warns: list[NativeConversionWarning] = []
    board_v3, _ = import_v3_pcb(v3_parsed[0], doc_uuid="pcb-chain", name="ChainBoard", lib_registry=lib, warnings=v3_warns)
    assert v3_warns == []
    assert len(board_v3.get_board_outline()) == len(outline)
    assert len([p for p in board_v3.list_primitives(kind="region") if p.region_type == "CUTOUT"]) == 1


def test_v2_outline_two_open_polylines_and_stray_unclosed_segment() -> None:
    """Two open POLY chains meeting at both endpoints close into outline; stray segment warns & stashes."""
    lib, _, _ = _make_test_library()
    warnings: list[NativeConversionWarning] = []
    records = [
        ["DOCTYPE", "PCB", "1.7"],
        ["POLY", "p1", 0, "", 11, 10, [0, 0, "L", 0, 1000, 1000, 1000], 0],
        ["POLY", "p2", 0, "", 11, 10, [0, 0, "L", 1000, 0, 1000, 1000], 0],
        ["LINE", "stray", 0, "", 11, 5000, 5000, 6000, 5000, 10, 0],
    ]
    board, meta = import_v2_pcb(records, doc_uuid="pcb-open", name="OpenPoly", lib_registry=lib, warnings=warnings)
    assert len(board.get_board_outline()) == 5
    assert polygon_area(board.get_board_outline()[:-1]) == pytest.approx(pcb_to_mm(1000) ** 2, rel=1e-4)
    assert any(w.code == "UNCLOSED_OUTLINE_SEGMENT" for w in warnings)
    assert any(isinstance(r, list) and r[1] == "stray" for r in meta["unmapped_v2_records"])


# ---------------------------------------------------------------------------
# 2. CRITICAL Layer 47 (HOLE) vs REGION (KEEPOUT) Tests
# ---------------------------------------------------------------------------


def test_critical_layer_47_hole_never_imported_as_keepout() -> None:
    """Layer 47 is HOLE (not KEEPOUT): circular -> PCB_PrimitiveHole; non-circular -> stashed with warning."""
    lib, _, _ = _make_test_library()
    warnings: list[NativeConversionWarning] = []
    records = [
        ["DOCTYPE", "PCB", "1.7"],
        # Circular hole on layer 47 (POLY) -> PCB_PrimitiveHole
        ["POLY", "h47_poly", 0, "", 47, 10, ["CIRCLE", 500, 500, 60], 0],
        # Circular hole on layer 47 (FILL) -> PCB_PrimitiveHole
        ["FILL", "h47_fill", 0, "", 47, 1, 0, [["CIRCLE", 1000, 500, 50]], 0],
        # Circular mounting hole on layer 12 (FILL, unnetted, like Quickstart) -> PCB_PrimitiveHole
        ["FILL", "h12_fill", 0, "", 12, 1, 0, [["CIRCLE", 1500, 500, 61.0236]], 1],
        # Non-circular shapes on layer 47 -> MUST stash with warning, NEVER import as KEEPOUT
        ["POLY", "slot47", 0, "", 47, 10, ["R", 100, 200, 300, 100, 0, 0], 0],
        ["LINE", "line47", 0, "", 47, 0, 0, 100, 0, 10, 0],
        ["ARC", "arc47", 0, "", 47, 0, 0, 100, 100, 90, 10, 0],
        ["STRING", "str47", 0, 47, 10, 10, "HOLE_NOTE", "Arial", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
    ]
    board, meta = import_v2_pcb(records, doc_uuid="pcb-l47", name="HoleLayerBoard", lib_registry=lib, warnings=warnings)

    holes = board.list_primitives(kind="hole")
    assert len(holes) == 3
    radii_mm = sorted(h.diameter / 2.0 for h in holes if isinstance(h, PCB_PrimitiveHole))
    assert radii_mm == pytest.approx(
        sorted([pcb_to_mm(60), pcb_to_mm(50), pcb_to_mm(61.0236)]), abs=1e-4
    )

    # CRITICAL ASSERTION: ZERO KEEPOUT regions from layer 47!
    regions = board.list_primitives(kind="region")
    assert regions == []

    # Non-circular layer-47 records stashed verbatim with warnings
    non_circ_warns = [w for w in warnings if w.code == "NON_CIRCULAR_HOLE_LAYER"]
    assert len(non_circ_warns) == 4
    stashed_ids = {r[1] for r in meta["unmapped_v2_records"] if isinstance(r, list) and len(r) > 1}
    assert {"slot47", "line47", "arc47", "str47"}.issubset(stashed_ids)

    # Export preserves layer 47 on POLY holes and layer 12 on FILL mounting hole + stashed non-circular records
    exported = export_v2_pcb(board, lib_registry=lib, pcb_native_meta=meta)
    assert any(r[0] == "POLY" and r[4] == 47 and r[6][0] == "CIRCLE" for r in exported)
    assert any(r[0] == "FILL" and r[4] == 12 and r[7][0][0] == "CIRCLE" for r in exported)
    assert any(r[0] == "POLY" and r[1] == "slot47" and r[4] == 47 for r in exported)


def test_critical_region_keepout_v2_v3_and_layer_47_to_12_export_mapping() -> None:
    """Native REGION imports as KEEPOUT; exporting jlceda layer-47 KEEPOUT maps to native layer 12 (NOT 47)."""
    lib, _, _ = _make_test_library()

    # 1. Import V2 REGION keepout on layer 1, unmodeled layer 14, and constraint region [9]
    warnings: list[NativeConversionWarning] = []
    v2_records = [
        ["DOCTYPE", "PCB", "1.7"],
        ["REGION", "r_top", 0, 1, 10, [1, 3, 4], [[0, 0, "L", 500, 0, 500, 500, 0, 500, 0, 0]], 0, "NO_CU_TOP"],
        ["REGION", "r_unmod", 0, 14, 10, [2], [[1000, 0, "L", 1500, 0, 1500, 500, 1000, 500, 1000, 0]], 0],
        ["REGION", "r_const", 0, 1, 10, [9], [[2000, 0, "L", 2500, 0, 2500, 500, 2000, 500, 2000, 0]], 0],
    ]
    board, meta = import_v2_pcb(v2_records, doc_uuid="pcb-ko", name="KeepoutBoard", lib_registry=lib, warnings=warnings)
    keepouts = [p for p in board.list_primitives(kind="region") if isinstance(p, PCB_PrimitiveRegion)]
    assert len(keepouts) == 2
    assert all(k.region_type == "KEEPOUT" for k in keepouts)
    layers = sorted(k.layer for k in keepouts)
    assert layers == [1, int(PCB_LayerId.KEEPOUT)]
    assert any(w.code == "KEEPOUT_UNMODELED_LAYER_MAPPED" for w in warnings)
    assert any(w.code == "CONSTRAINT_REGION_STASHED" for w in warnings)

    # 2. Fresh jlceda PCB_PrimitiveRegion(region_type="KEEPOUT", layer=47) MUST export on layer 12 (MULTI_LAYER)!
    fresh_board = PCB_Document(doc_uuid="pcb-fresh-ko", name="FreshKO", copper_layers=2)
    fresh_board.create_region(
        [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)],
        region_type="KEEPOUT",
        layer=int(PCB_LayerId.KEEPOUT),  # 47!
    )
    fresh_board.create_region(
        [(20.0, 0.0), (30.0, 0.0), (30.0, 10.0), (20.0, 10.0)],
        region_type="KEEPOUT",
        layer=int(PCB_LayerId.TOP_LAYER),  # 1
    )

    v2_out = export_v2_pcb(fresh_board)
    v2_regions = [r for r in v2_out if r[0] == "REGION"]
    assert len(v2_regions) == 2
    assert all(r[3] != NATIVE_HOLE_LAYER_ID for r in v2_regions)  # NEVER layer 47!
    assert sorted(r[3] for r in v2_regions) == [1, 12]
    assert all(r[5] == [1, 3, 4] for r in v2_regions)

    v3_doc = export_v3_pcb(fresh_board, pcb_uuid="pcb-fresh-ko", board_uuid="b1")
    v3_regions = [r for r in v3_doc["ordered_records"] if r["type"] == "REGION"]
    assert len(v3_regions) == 2
    assert all(r["data"]["layerId"] != NATIVE_HOLE_LAYER_ID for r in v3_regions)  # NEVER layer 47!
    assert sorted(r["data"]["layerId"] for r in v3_regions) == [1, 12]
    assert all(r["data"]["regionType"] == "PROHIBIT" for r in v3_regions)
    assert all(r["data"]["prohibitType"] == ["TRACK", "VIA", "COPPER", "FILL"] for r in v3_regions)

    # Re-importing V3 keepouts brings them back as KEEPOUT on layers 1 and 12
    v3_warns: list[NativeConversionWarning] = []
    re_board, _ = import_v3_pcb(
        parse_v3_stream(serialize_v3_stream([v3_doc]))[0],
        doc_uuid="pcb-fresh-ko",
        name="FreshKO",
        lib_registry=lib,
        warnings=v3_warns,
    )
    assert v3_warns == []
    re_kos = [p for p in re_board.list_primitives(kind="region") if p.region_type == "KEEPOUT"]
    assert sorted(r.layer for r in re_kos) == [1, 12]


# ---------------------------------------------------------------------------
# 3. Copper Layer Stackup {2, 4, 6} + Inner5+ Clamping Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("active_inner_layers", "expected_copper", "expect_warn"),
    [
        ([], 2, False),
        ([15, 16], 4, False),
        ([15, 16, 17, 18], 6, False),
        ([15, 16, 17, 18, 19, 20], 6, True),
    ],
)
def test_copper_layer_stackup_detection_and_inner5_stash(
    active_inner_layers: list[int],
    expected_copper: int,
    expect_warn: bool,
) -> None:
    lib, _, _ = _make_test_library()
    warnings: list[NativeConversionWarning] = []
    records: list[list[Any]] = [
        ["DOCTYPE", "PCB", "1.7"],
        ["LAYER", 1, "TOP", "Top Layer", 3, "#ff0000", 1, "#7f0000", 0.5],
        ["LAYER", 2, "BOTTOM", "Bottom Layer", 3, "#0000ff", 1, "#00007f", 0.5],
    ]
    for lid in active_inner_layers:
        records.append(["LAYER", lid, "SIGNAL", f"Inner{lid - 14}", 3, "#808000", 1, "#404000", 0.5])
        records.append(["LINE", f"trk_{lid}", 0, "SIG", lid, 0, 0, 500, 0, 10, 0])

    board, meta = import_v2_pcb(records, doc_uuid="pcb-stack", name="StackBoard", lib_registry=lib, warnings=warnings)
    assert board.copper_layers == expected_copper
    if expect_warn:
        assert any(w.code == "UNSUPPORTED_COPPER_LAYER" for w in warnings)
        assert any(w.code == "UNMODELED_LAYER" for w in warnings)
        # Inner1..4 tracks imported; Inner5..6 tracks stashed verbatim
        imported_layers = {p.layer for p in board.list_primitives(kind="line")}
        assert imported_layers == {15, 16, 17, 18}
        stashed_ids = {r[1] for r in meta["unmapped_v2_records"] if isinstance(r, list) and len(r) > 1}
        assert {"trk_19", "trk_20"}.issubset(stashed_ids)
        # Roundtrip preserves stashed Inner5/6 tracks!
        v2_out = export_v2_pcb(board, pcb_native_meta=meta)
        assert any(r[0] == "LINE" and r[1] == "trk_19" and r[4] == 19 for r in v2_out)
    else:
        assert not any(w.code == "UNSUPPORTED_COPPER_LAYER" for w in warnings)
        assert len(board.list_primitives(kind="line")) == len(active_inner_layers)


# ---------------------------------------------------------------------------
# 4. Collinear & Non-Simple Polygon Cleanup Tests (POUR & REGION & FILL)
# ---------------------------------------------------------------------------


def test_collinear_vertices_cleaned_and_bowtie_stashed() -> None:
    """Collinear edge vertices on POUR/REGION are stripped; self-intersecting bowtie is stashed."""
    lib, _, _ = _make_test_library()
    warnings: list[NativeConversionWarning] = []
    # Rectangle with collinear midpoint on every edge (would fail polygon_is_simple without cleanup!)
    collinear_path = [
        0, 0, "L",
        500, 0, 1000, 0,
        1000, 500, 1000, 1000,
        500, 1000, 0, 1000,
        0, 500, 0, 0,
    ]
    bowtie_path = [0, 0, "L", 1000, 1000, 1000, 0, 0, 1000, 0, 0]

    records = [
        ["DOCTYPE", "PCB", "1.7"],
        ["POUR", "pour_col", 0, "GND", 1, 10, "P1", 0, [collinear_path], ["SOLID", 6], 0, 0],
        ["POUR", "pour_bow", 0, "GND", 1, 10, "P2", 1, [bowtie_path], ["SOLID", 6], 0, 0],
        ["REGION", "reg_col", 0, 1, 10, [1, 3, 4], [collinear_path], 0],
        ["REGION", "reg_bow", 0, 1, 10, [1, 3, 4], [bowtie_path], 0],
    ]
    board, meta = import_v2_pcb(records, doc_uuid="pcb-poly", name="PolyBoard", lib_registry=lib, warnings=warnings)

    pours = board.list_primitives(kind="pour")
    assert len(pours) == 1
    assert len(pours[0].points) == 4

    regions = board.list_primitives(kind="region")
    assert len(regions) == 1
    assert len(regions[0].points) == 4

    warn_codes = {w.code for w in warnings}
    assert "NON_SIMPLE_POUR_POLYGON" in warn_codes
    assert "NON_SIMPLE_REGION_POLYGON" in warn_codes
    stashed_ids = {r[1] for r in meta["unmapped_v2_records"] if isinstance(r, list) and len(r) > 1}
    assert {"pour_bow", "reg_bow"}.issubset(stashed_ids)


# ---------------------------------------------------------------------------
# 5. Full V2 & V3 Primitive Suite + Component Designator / Footprint / PAD_NET
# ---------------------------------------------------------------------------


def test_component_designator_synthesis_device_fallback_and_pad_net() -> None:
    """Test missing/duplicate designator synthesis, Device->Footprint fallback, and PAD_NET binding."""
    lib, fp, dev = _make_test_library()
    warnings: list[NativeConversionWarning] = []
    records = [
        ["DOCTYPE", "PCB", "1.7"],
        ["NET", "VCC", None, None, 1, None, 0, None],
        ["NET", "GND", None, None, 1, None, 0, None],
        # Component 1: resolves footprint via Device only (no Footprint ATTR), like Quickstart!
        ["COMPONENT", "c1", 0, 1, 1000, 1000, 90, {"Unique ID": "gge1"}, 0],
        ["ATTR", "a1", 0, "c1", 3, 1000, 1100, "Designator", "R1", 0, 1, "Arial", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
        ["ATTR", "a2", 0, "c1", 3, None, None, "Device", dev.uuid, 0, 0, "default", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
        ["PAD_NET", "c1", "1", "VCC", "p1"],
        ["PAD_NET", "c1", "2", "GND", "p2"],
        # Component 2: duplicate designator "R1", BottomLayer, explicit Footprint
        ["COMPONENT", "c2", 0, 2, 2000, 1000, 180, {}, 1],
        ["ATTR", "a3", 0, "c2", 4, 2000, 1100, "Designator", "R1", 0, 1, "Arial", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
        ["ATTR", "a4", 0, "c2", 4, None, None, "Footprint", fp.uuid, 0, 0, "default", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
        ["ATTR", "a5", 0, "c2", 4, None, None, "Value", "4.7k", 0, 0, "default", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
        # Component 3: missing designator (mechanical part) + missing footprint -> fallback footprint & M1
        ["COMPONENT", "c3", 0, 1, 3000, 1000, 0, {}, 0],
        ["ATTR", "a6", 0, "c3", 3, None, None, "Footprint", "unknown-mech-fp", 0, 0, "default", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
        ["PAD_NET", "c3", "1", "GND", "mp1"],
    ]
    board, meta = import_v2_pcb(records, doc_uuid="pcb-comps", name="CompBoard", lib_registry=lib, warnings=warnings)

    comps = {c.designator: c for c in board.list_primitives(kind="component") if isinstance(c, PCB_PrimitiveComponent)}
    assert set(comps.keys()) == {"R1", "R1_2", "M1"}

    r1 = comps["R1"]
    assert r1.footprint_uuid == fp.uuid
    assert r1.lcsc_part == "C25804"
    assert r1.value == "10k"
    assert r1.rotation == pytest.approx(90.0)
    assert r1.x == pytest.approx(pcb_to_mm(1000), abs=1e-4)
    assert r1.get_pad("1").net_name == "VCC"
    assert r1.get_pad("2").net_name == "GND"
    assert ("R1", "1") in board.get_net("VCC").nodes
    assert ("R1", "2") in board.get_net("GND").nodes

    r1_dup = comps["R1_2"]
    assert r1_dup.layer == 2
    assert r1_dup.locked is True
    assert r1_dup.value == "4.7k"
    assert r1_dup.attributes["native_raw_designator"] == "R1"

    mech = comps["M1"]
    assert mech.attributes["native_raw_designator"] == ""
    assert mech.get_pad("1").net_name == "GND"

    warn_codes = {w.code for w in warnings}
    assert {"DUPLICATE_DESIGNATOR", "SYNTHESIZED_DESIGNATOR", "MISSING_FOOTPRINT"}.issubset(warn_codes)


def test_full_v2_and_v3_roundtrip_all_primitives_and_verbatim_preservation() -> None:
    """Comprehensive V2 -> PCB -> V2, V2 -> V3 -> PCB -> V3 roundtrip with all primitive kinds & unmapped records."""
    lib, fp, dev = _make_test_library()
    board = PCB_Document(doc_uuid="pcb-full", name="FullBoard", copper_layers=4)
    board.set_board_outline([(0.0, 0.0), (50.0, 0.0), (50.0, 30.0), (0.0, 30.0)], auto_close=True)
    comp = board.place_component(
        "R1", fp, x=10.0, y=15.0, rotation=90.0, layer=1, value="10k", lcsc_part="C25804"
    )
    comp.get_pad("1").net_name = "VCC"
    comp.get_pad("2").net_name = "GND"

    # Standalone SMD, THT, NPTH pads
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="TP1", shape=PadShape.ROUND, pad_type=PadType.SMD,
            layer=1, x=20.0, y=15.0, width=1.2, height=1.2, net_name="VCC",
        )
    )
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="MH1", shape=PadShape.OVAL, pad_type=PadType.THT,
            layer=12, x=25.0, y=15.0, width=2.4, height=1.8, drill_diameter=1.0, net_name="GND",
        )
    )
    board.create_track((10.0, 15.0), (20.0, 15.0), width=0.25, layer=1, net_name="VCC")
    board.create_track((10.0, 10.0), (30.0, 10.0), width=0.2, layer=15, net_name="GND")
    board.create_arc((30.0, 15.0), radius=3.0, start_angle=0.0, end_angle=90.0, width=0.25, layer=1, net_name="VCC")
    board.create_arc((35.0, 15.0), radius=1.5, start_angle=0.0, end_angle=360.0, width=0.15, layer=3)
    board.create_via(20.0, 15.0, diameter=0.6, drill_diameter=0.3, net_name="VCC")
    board.create_pour([(2.0, 2.0), (48.0, 2.0), (48.0, 28.0), (2.0, 28.0)], net_name="GND", layer=2, priority=1)
    board.create_region([(5.0, 5.0), (9.0, 5.0), (9.0, 9.0), (5.0, 9.0)], region_type="KEEPOUT", layer=47)
    board.create_region([(40.0, 20.0), (45.0, 20.0), (45.0, 25.0), (40.0, 25.0)], region_type="CUTOUT", layer=11)
    board.create_region([(32.0, 5.0), (36.0, 5.0), (36.0, 9.0), (32.0, 9.0)], region_type="SOLID", layer=3)
    board.create_hole(4.0, 26.0, diameter=3.2, plated=False)
    board.create_text("REV 1.0", x=12.0, y=26.0, layer=3, height=1.5, stroke_width=0.2, rotation=15.0, mirrored=False)

    # --- V2 Roundtrip via JSONL ---
    v2_recs = export_v2_pcb(board, lib_registry=lib)
    # Must NOT emit standalone PADs for component pads!
    assert sum(1 for r in v2_recs if r[0] == "PAD") == 2
    # Full-360 arc exported as POLY CIRCLE (not invalid ARC with angle=360)
    assert sum(1 for r in v2_recs if r[0] == "ARC") == 1
    assert any(r[0] == "POLY" and r[4] == 3 and r[6][0] == "CIRCLE" for r in v2_recs)

    v2_text = serialize_v2_jsonl(v2_recs)
    v2_warns: list[NativeConversionWarning] = []
    b2, meta2 = import_v2_pcb(parse_v2_jsonl(v2_text), doc_uuid="pcb-full", name="FullBoard", lib_registry=lib, warnings=v2_warns)
    assert v2_warns == []
    assert b2.copper_layers == 4
    assert polygon_area(b2.get_board_outline()[:-1]) == pytest.approx(1500.0, rel=1e-4)
    assert len(b2.list_primitives(kind="component")) == 1
    assert len([p for p in b2.list_primitives() if isinstance(p, PCB_PrimitivePad)]) == 2
    assert len(b2.list_primitives(kind="line")) == 2
    assert len(b2.list_primitives(kind="arc")) == 2
    assert len(b2.list_primitives(kind="via")) == 1
    assert len(b2.list_primitives(kind="pour")) == 1
    assert len(b2.list_primitives(kind="hole")) == 1
    assert len(b2.list_primitives(kind="text")) == 1
    assert len(b2.list_primitives(kind="region")) == 3  # KEEPOUT + CUTOUT + SOLID

    # Check exact coordinates after V2 roundtrip
    via2 = b2.list_primitives(kind="via")[0]
    assert isinstance(via2, PCB_PrimitiveVia)
    assert via2.x == pytest.approx(20.0, abs=1e-3)
    assert via2.diameter == pytest.approx(0.6, abs=1e-3)
    assert via2.drill_diameter == pytest.approx(0.3, abs=1e-3)
    assert via2.net_name == "VCC"

    hole2 = b2.list_primitives(kind="hole")[0]
    assert isinstance(hole2, PCB_PrimitiveHole)
    assert hole2.x == pytest.approx(4.0, abs=1e-3)
    assert hole2.y == pytest.approx(26.0, abs=1e-3)
    assert hole2.diameter == pytest.approx(3.2, abs=1e-3)

    txt2 = b2.list_primitives(kind="text")[0]
    assert isinstance(txt2, PCB_PrimitiveText)
    assert txt2.text == "REV 1.0"
    assert txt2.rotation == pytest.approx(15.0)
    assert txt2.height == pytest.approx(1.5, abs=1e-3)

    # --- V3 Roundtrip via V3 stream ---
    v3_doc = export_v3_pcb(board, pcb_uuid="pcb-full", board_uuid="board-1", lib_registry=lib)
    v3_text = serialize_v3_stream([v3_doc])
    v3_parsed = parse_v3_stream(v3_text)
    assert len(v3_parsed) == 1
    assert v3_parsed[0]["doc_head"]["docType"] == "PCB"
    assert v3_parsed[0]["doc_head"]["uuid"] == "pcb-full"

    v3_warns: list[NativeConversionWarning] = []
    b3, meta3 = import_v3_pcb(v3_parsed[0], doc_uuid="pcb-full", name="FullBoard", lib_registry=lib, warnings=v3_warns)
    assert v3_warns == []
    assert b3.copper_layers == 4
    assert polygon_area(b3.get_board_outline()[:-1]) == pytest.approx(1500.0, rel=1e-4)
    assert len(b3.list_primitives(kind="component")) == 1
    assert len([p for p in b3.list_primitives() if isinstance(p, PCB_PrimitivePad)]) == 2
    assert len(b3.list_primitives(kind="line")) == 2
    assert len(b3.list_primitives(kind="arc")) == 2
    assert len(b3.list_primitives(kind="via")) == 1
    assert len(b3.list_primitives(kind="pour")) == 1
    assert len(b3.list_primitives(kind="hole")) == 1
    assert len(b3.list_primitives(kind="text")) == 1
    assert len(b3.list_primitives(kind="region")) == 3

    comp3 = b3.list_primitives(kind="component")[0]
    assert isinstance(comp3, PCB_PrimitiveComponent)
    assert comp3.designator == "R1"
    assert comp3.get_pad("1").net_name == "VCC"
    assert comp3.get_pad("2").net_name == "GND"

    # Re-export V3 -> V3 preserves metadata cleanly
    v3_doc2 = export_v3_pcb(b3, pcb_uuid="pcb-full", board_uuid="board-1", lib_registry=lib, pcb_native_meta=meta3)
    assert serialize_v3_stream([v3_doc2]).startswith('{"type":"DOCHEAD"')


def test_verbatim_unmapped_records_and_zero_id_collisions() -> None:
    """Unmodeled layers & verbatim V2 records survive roundtrip with zero ID collisions when adding new primitives."""
    lib, _, _ = _make_test_library()
    warnings: list[NativeConversionWarning] = []
    records: list[list[Any]] = [
        ["DOCTYPE", "PCB", "1.7"],
        ["CANVAS", 10, 20, "mil", 5, 5, 5, 5],
        ["LAYER", 1, "TOP", "Top Layer", 3, "#ff0000", 1, "#7f0000", 0.5],
        ["LAYER", 2, "BOTTOM", "Bottom Layer", 3, "#0000ff", 1, "#00007f", 0.5],
        ["LAYER_PHYS", 1, "Copper", 1.379, None, None, 0],
        ["RULE", "DEFAULT", {"clearance": 6}],
        ["PREFERENCE", {"unit": "mm"}],
        ["PRIMITIVE", "LINE", {"width": 10}],
        ["SILK_OPTS", 3, {"size": 45}],
        ["TEARDROP", "e1", "e2", 1, []],
        ["CONNECT", "e3", "GND", 0, 0, 100, 100],
        ["FPC_FILL", "e4", 0, 58, "PI", 0.15, [["R", 0, 0, 100, 100, 0, 0]], 0],
        ["PANELIZE", {"enabled": False}],
        ["OBJ", "e5", "logo", 0, 0, 100, 100, 0, 0, "blob:abc", 0],
        ["IMAGE", "e6", 0, 3, "blob:img", [["R", 0, 0, 100, 100, 0, 0]], 0],
        ["PROP", "e7", "color", "#ff00ff"],
        ["GROUP", "g1", "Group1"],
        # Primitive on unmodeled Mechanical layer 14 -> stashed verbatim with warning
        ["LINE", "e2", 0, "", 14, 0, 0, 100, 100, 5, 0],
    ]
    board, meta = import_v2_pcb(records, doc_uuid="pcb-verb", name="VerbatimBoard", lib_registry=lib, warnings=warnings)
    assert any(w.code == "UNMODELED_LAYER" for w in warnings)

    # Add brand-new tracks whose allocated IDs MUST NOT collide with e1..e7!
    board.create_track((0.0, 0.0), (5.0, 0.0), width=0.2, layer=1)
    board.create_track((5.0, 0.0), (10.0, 0.0), width=0.2, layer=1)

    exported = export_v2_pcb(board, lib_registry=lib, pcb_native_meta=meta)
    exported_tags = {r[0] for r in exported}
    for expected_tag in (
        "CANVAS",
        "LAYER_PHYS",
        "RULE",
        "PREFERENCE",
        "PRIMITIVE",
        "SILK_OPTS",
        "TEARDROP",
        "CONNECT",
        "FPC_FILL",
        "PANELIZE",
        "OBJ",
        "IMAGE",
        "PROP",
        "GROUP",
    ):
        assert expected_tag in exported_tags

    # Verify the stashed layer-14 LINE ("e2") is intact and newly created tracks got non-colliding IDs
    line_ids = [r[1] for r in exported if r[0] == "LINE"]
    assert "e2" in line_ids
    assert len(line_ids) == 3
    assert len(set(line_ids)) == 3
    new_line_ids = set(line_ids) - {"e2"}
    assert new_line_ids.isdisjoint({"e1", "e2", "e3", "e4", "e5", "e6", "e7"})


def test_pad_edge_cases_slotted_polygon_empty_number_and_tht_clamping() -> None:
    """Empty padNumber, slotted drill, polygon pad, and zero-annular-ring THT pad all import safely."""
    lib, _, _ = _make_test_library()
    warnings: list[NativeConversionWarning] = []
    records = [
        ["DOCTYPE", "PCB", "1.7"],
        # Empty padNumber (like Quickstart e313)
        ["PAD", "p_empty", 0, "VCC", 12, "", 100, 100, 0, ["ROUND", 36, 36], ["ELLIPSE", 60, 60], [], 0, 0, 0, 1, 0],
        # Slotted hole + THT drill >= pad size (annular clamping!)
        ["PAD", "p_slot", 0, "GND", 12, "S1", 200, 100, 0, ["SLOT", 80, 40], ["OVAL", 35, 35], [], 0, 0, 0, 1, 0],
        # Polygon pad
        ["PAD", "p_poly", 0, "SIG", 1, "P1", 300, 100, 0, None, ["POLYGON", [0, 0, "L", 40, 0, 40, 40, 0, 40, 0, 0]], [], 0, 0, 0, 0, 0],
        # NPTH pad with zero padDef size
        ["PAD", "p_npth", 0, "", 12, "H1", 400, 100, 0, ["ROUND", 120, 120], ["ELLIPSE", 0, 0], [], 0, 0, 0, 0, 0],
    ]
    board, _ = import_v2_pcb(records, doc_uuid="pcb-pads", name="PadEdgeBoard", lib_registry=lib, warnings=warnings)
    pads = {p.pad_number: p for p in board.list_primitives() if isinstance(p, PCB_PrimitivePad)}
    assert set(pads.keys()) == {"p_empty", "S1", "P1", "H1"}
    assert pads["p_empty"].pad_type == PadType.THT
    assert pads["S1"].drill_diameter < min(pads["S1"].width, pads["S1"].height)
    assert pads["P1"].shape == PadShape.POLYGON
    assert pads["H1"].pad_type == PadType.NPTH
    warn_codes = {w.code for w in warnings}
    assert {"SLOTTED_OR_NONROUND_PAD_HOLE", "PAD_ANNULAR_CLAMPED", "POLYGON_PAD_APPROXIMATED"}.issubset(warn_codes)


# ---------------------------------------------------------------------------
# 6. Real EasyEDA Pro 4.1.128 Sample .eprj2 Projects
# ---------------------------------------------------------------------------


def _load_real_sample(filename: str) -> tuple[dict[str, Any], LIB_LibrariesList]:
    sample_path = _SAMPLE_DIR / filename
    bundle = read_eprj2_sqlite(sample_path)
    lib_warnings: list[NativeConversionWarning] = []
    sym_recs = {k: parse_v2_jsonl(v) for k, v in bundle["symbol_texts"].items()}
    fp_recs = {k: parse_v2_jsonl(v) for k, v in bundle["footprint_texts"].items()}
    lib_reg, _ = import_native_library(
        bundle["devices"],
        bundle["symbols"],
        bundle["footprints"],
        sym_recs,
        fp_recs,
        warnings=lib_warnings,
    )
    return bundle, lib_reg


@pytest.mark.skipif(
    not (_SAMPLE_DIR / "示例工程_快速入门.eprj2").exists(),
    reason="EasyEDA Pro example projects not available",
)
def test_real_sample_quickstart_pcb_import_and_v2_v3_roundtrip() -> None:
    """Import real 示例工程_快速入门.eprj2 PCB: 80x60mm outline, 33 comps, 4 holes, GND pour, PAD_NET, V2/V3 RT."""
    bundle, lib_reg = _load_real_sample("示例工程_快速入门.eprj2")
    assert len(bundle["pcbs"]) == 1
    pcb_uid, pcb_title = next(iter(bundle["pcbs"].items()))
    raw_recs = parse_v2_jsonl(bundle["pcb_texts"][pcb_uid])

    warnings: list[NativeConversionWarning] = []
    board, meta = import_v2_pcb(raw_recs, doc_uuid=pcb_uid, name=pcb_title, lib_registry=lib_reg, warnings=warnings)
    assert warnings == []
    assert board.copper_layers == 2

    # 80 mm x 60 mm board outline
    outline = board.get_board_outline()
    assert len(outline) == 5
    assert polygon_area(outline[:-1]) == pytest.approx(4800.0, rel=1e-3)

    # Components, PAD_NET, mounting holes, GND pour, standalone pad, texts
    comps = {c.designator: c for c in board.list_primitives(kind="component") if isinstance(c, PCB_PrimitiveComponent)}
    assert len(comps) == 33
    assert "DC1" in comps
    assert comps["DC1"].get_pad("1").net_name == "VCC_IN"
    assert comps["DC1"].get_pad("2").net_name == "GND"
    assert comps["DC1"].get_pad("3").net_name == "GND"

    assert len(board.list_primitives(kind="hole")) == 4
    pours = board.list_primitives(kind="pour")
    assert len(pours) == 1
    assert pours[0].net_name == "GND"
    assert len([p for p in board.list_primitives() if isinstance(p, PCB_PrimitivePad)]) == 1
    assert len(board.list_primitives(kind="text")) == 19

    # PCB_Document to_dict / from_dict serialization check
    cloned = PCB_Document.from_dict(board.to_dict())
    assert len(cloned.list_primitives(kind="component")) == 33

    # V2 roundtrip preserves TEARDROP, CONNECT, IMAGE, GROUP, RULE* verbatim + identical primitive counts
    v2_out = export_v2_pcb(board, lib_registry=lib_reg, pcb_native_meta=meta)
    v2_tags = {r[0] for r in v2_out}
    assert {"TEARDROP", "CONNECT", "IMAGE", "GROUP", "RULE", "PREFERENCE"}.issubset(v2_tags)
    rt_warns: list[NativeConversionWarning] = []
    b2, _ = import_v2_pcb(
        parse_v2_jsonl(serialize_v2_jsonl(v2_out)),
        doc_uuid=pcb_uid,
        name=pcb_title,
        lib_registry=lib_reg,
        warnings=rt_warns,
    )
    assert rt_warns == []
    assert len(b2.list_primitives(kind="component")) == 33
    assert len(b2.list_primitives(kind="hole")) == 4
    assert len(b2.list_primitives(kind="pour")) == 1
    assert len(b2.list_primitives(kind="line")) == len(board.list_primitives(kind="line"))

    # V3 roundtrip via stream
    v3_doc = export_v3_pcb(board, pcb_uuid=pcb_uid, board_uuid="b1", lib_registry=lib_reg, pcb_native_meta=meta)
    v3_warns: list[NativeConversionWarning] = []
    b3, _ = import_v3_pcb(
        parse_v3_stream(serialize_v3_stream([v3_doc]))[0],
        doc_uuid=pcb_uid,
        name=pcb_title,
        lib_registry=lib_reg,
        warnings=v3_warns,
    )
    assert v3_warns == []
    assert len(b3.list_primitives(kind="component")) == 33
    assert len(b3.list_primitives(kind="hole")) == 4
    assert len(b3.list_primitives(kind="pour")) == 1


@pytest.mark.skipif(
    not (_SAMPLE_DIR / "示例工程_FPC补强设计.eprj2").exists(),
    reason="EasyEDA Pro example projects not available",
)
def test_real_sample_fpc_stiffener_pcb_chained_outline_and_fpc_fill_preserved() -> None:
    """Import real 示例工程_FPC补强设计.eprj2: 2 open POLY outline chains closed + FPC_FILL preserved."""
    bundle, lib_reg = _load_real_sample("示例工程_FPC补强设计.eprj2")
    assert len(bundle["pcbs"]) == 1
    pcb_uid, pcb_title = next(iter(bundle["pcbs"].items()))
    raw_recs = parse_v2_jsonl(bundle["pcb_texts"][pcb_uid])

    warnings: list[NativeConversionWarning] = []
    board, meta = import_v2_pcb(raw_recs, doc_uuid=pcb_uid, name=pcb_title, lib_registry=lib_reg, warnings=warnings)
    assert warnings == []
    assert len(board.get_board_outline()) >= 10
    assert polygon_area(board.get_board_outline()[:-1]) > 0.0
    assert len(board.list_primitives(kind="component")) == 2

    v2_out = export_v2_pcb(board, lib_registry=lib_reg, pcb_native_meta=meta)
    assert sum(1 for r in v2_out if r[0] == "FPC_FILL") == 2

    v3_doc = export_v3_pcb(board, pcb_uuid=pcb_uid, board_uuid="b1", lib_registry=lib_reg, pcb_native_meta=meta)
    v3_warns: list[NativeConversionWarning] = []
    b3, _ = import_v3_pcb(
        parse_v3_stream(serialize_v3_stream([v3_doc]))[0],
        doc_uuid=pcb_uid,
        name=pcb_title,
        lib_registry=lib_reg,
        warnings=v3_warns,
    )
    assert v3_warns == []
    assert len(b3.get_board_outline()) == len(board.get_board_outline())
    assert len(b3.list_primitives(kind="component")) == 2


@pytest.mark.skipif(
    not (_SAMPLE_DIR / "示例工程_彩色丝印设计.eprj2").exists(),
    reason="EasyEDA Pro example projects not available",
)
def test_real_sample_color_silkscreen_both_pcbs_rect_and_circle_outlines() -> None:
    """Import real 示例工程_彩色丝印设计.eprj2: rect outline & circular outline PCBs, OBJ/PROP preserved."""
    bundle, lib_reg = _load_real_sample("示例工程_彩色丝印设计.eprj2")
    assert len(bundle["pcbs"]) == 2
    for pcb_uid, pcb_title in bundle["pcbs"].items():
        raw_recs = parse_v2_jsonl(bundle["pcb_texts"][pcb_uid])
        warnings: list[NativeConversionWarning] = []
        board, meta = import_v2_pcb(
            raw_recs, doc_uuid=pcb_uid, name=pcb_title, lib_registry=lib_reg, warnings=warnings
        )
        assert warnings == []
        assert len(board.get_board_outline()) >= 5
        assert len(board.list_primitives(kind="via")) == 2
        assert len(board.list_primitives(kind="component")) == 2

        v2_out = export_v2_pcb(board, lib_registry=lib_reg, pcb_native_meta=meta)
        assert any(r[0] == "OBJ" for r in v2_out)
        assert any(r[0] == "PROP" for r in v2_out)


@pytest.mark.skipif(
    not (_SAMPLE_DIR / "示例工程_面板打印设计.eprj2").exists(),
    reason="EasyEDA Pro example projects not available",
)
def test_real_sample_panel_print_project_has_no_crash() -> None:
    """示例工程_面板打印设计.eprj2 contains panel documents (0 PCB docs); loads cleanly without errors."""
    bundle = read_eprj2_sqlite(_SAMPLE_DIR / "示例工程_面板打印设计.eprj2")
    assert isinstance(bundle["pcbs"], dict)
    assert len(bundle["raw_meta"]["panels"]) >= 1


def test_v3_layer47_hole_region_board_dedup_and_edge_cases() -> None:
    """V3 import handles BOARD+POLY outline dedup, Layer-47 HOLE vs REGION PROHIBIT/CONSTRAINT, 8L clamp, CARC/CENT."""
    lib, _, _ = _make_test_library()
    collinear_path = [0, 0, "L", 250, 0, 500, 0, 500, 500, 0, 500, 0, 0]
    bowtie_path = [0, 0, "L", 500, 500, 500, 0, 0, 500, 0, 0]
    outer_rect = ["R", 0, 2000, 3000, 2000, 0, 0]
    cutout_rect = ["R", 500, 1500, 400, 400, 0, 0]

    v3_doc: dict[str, Any] = {
        "doc_head": {"docType": "PCB", "uuid": "v3-edge-pcb", "client": "testclient"},
        "records": {},
        "ordered_records": [
            {"type": "META", "id": "META", "ticket": 2, "data": {"title": "V3Edge", "board": "b1", "parent": ""}},
            {"type": "LAYER", "id": '["LAYER",1]', "ticket": 3, "data": {"layerId": 1, "layerType": "TOP", "layerName": "Top", "use": True, "show": True, "locked": False}},
            {"type": "LAYER", "id": '["LAYER",2]', "ticket": 4, "data": {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bot", "use": True, "show": True, "locked": False}},
            {"type": "LAYER", "id": '["LAYER",19]', "ticket": 5, "data": {"layerId": 19, "layerType": "SIGNAL", "layerName": "Inner5", "use": True, "show": True, "locked": False}},
            # Both BOARD and duplicate POLY(BOARD_OUTLINE) for same outer rect -> MUST NOT create duplicate cutout
            {"type": "BOARD", "id": "BOARD", "ticket": 6, "data": {"path": [outer_rect, cutout_rect]}},
            {"type": "POLY", "id": "dup_out", "ticket": 7, "data": {"layerId": 11, "polyType": "BOARD_OUTLINE", "width": 10, "netName": "", "path": outer_rect, "locked": False}},
            # Layer 47 circular POLY -> hole; non-circular FILL -> stashed (NEVER KEEPOUT)
            {"type": "POLY", "id": "h47", "ticket": 8, "data": {"layerId": 47, "polyType": "NORMAL", "width": 10, "netName": "", "path": ["CIRCLE", 200, 200, 50], "locked": False}},
            {"type": "FILL", "id": "slot47", "ticket": 9, "data": {"layerId": 47, "fillStyle": "SOLID", "width": 10, "netName": "", "path": [["R", 100, 100, 50, 20, 0, 0]], "locked": False}},
            # REGION PROHIBIT vs CONSTRAINT
            {"type": "REGION", "id": "ko1", "ticket": 10, "data": {"layerId": 12, "width": 10, "regionType": "PROHIBIT", "prohibitType": ["TRACK", "VIA"], "path": [collinear_path], "name": "KO1", "locked": False}},
            {"type": "REGION", "id": "cn1", "ticket": 11, "data": {"layerId": 1, "width": 10, "regionType": "CONSTRAINT", "prohibitType": [], "path": [collinear_path], "name": "CN1", "locked": False}},
            # Collinear POUR vs bowtie POUR
            {"type": "POUR", "id": "p_ok", "ticket": 12, "data": {"layerId": 1, "netName": "GND", "width": 10, "name": "P1", "order": 0, "path": [collinear_path], "pourType": {"pourType": "SOLID", "fineness": 6}, "keepIsland": False, "locked": False}},
            {"type": "POUR", "id": "p_bad", "ticket": 13, "data": {"layerId": 1, "netName": "GND", "width": 10, "name": "P2", "order": 1, "path": [bowtie_path], "pourType": {"pourType": "SOLID", "fineness": 6}, "keepIsland": False, "locked": False}},
            # CENT arc on layer 1 + track on Inner5 (stashed)
            {"type": "ARC", "id": "a_cent", "ticket": 14, "data": {"layerId": 1, "netName": "SIG", "startX": 100, "startY": 100, "endX": 200, "endY": 200, "angle": 90, "width": 10, "arcType": "CENT", "locked": False}},
            {"type": "LINE", "id": "l_in5", "ticket": 15, "data": {"layerId": 19, "netName": "SIG", "startX": 0, "startY": 0, "endX": 100, "endY": 0, "width": 10, "locked": False}},
            # V3 slotted pad + empty num
            {"type": "PAD", "id": "v3_pad", "ticket": 16, "data": {"layerId": 12, "netName": "GND", "num": "", "centerX": 500, "centerY": 500, "padAngle": 0, "hole": {"holeType": "SLOT", "width": 80, "height": 40}, "defaultPad": {"padType": "OVAL", "width": 120, "height": 80}, "plated": True, "locked": False}},
            # Unmapped passthrough TEARDROP
            {"type": "TEARDROP", "id": "td1", "ticket": 17, "data": {"groupId": 0, "layerId": 1}},
        ],
    }

    warnings: list[NativeConversionWarning] = []
    board, meta = import_v3_pcb(v3_doc, doc_uuid="v3-edge-pcb", name="V3Edge", lib_registry=lib, warnings=warnings)
    assert board.copper_layers == 6  # Clamped from Inner5!
    assert len(board.get_board_outline()) == 5
    regions = board.list_primitives(kind="region")
    cutouts = [r for r in regions if isinstance(r, PCB_PrimitiveRegion) and r.region_type == "CUTOUT"]
    keepouts = [r for r in regions if isinstance(r, PCB_PrimitiveRegion) and r.region_type == "KEEPOUT"]
    assert len(cutouts) == 1  # Duplicate outer POLY was deduplicated!
    assert len(keepouts) == 1
    assert keepouts[0].layer == 12
    assert len(board.list_primitives(kind="hole")) == 1
    assert len(board.list_primitives(kind="pour")) == 1
    assert len(board.list_primitives(kind="arc")) == 1
    assert len([p for p in board.list_primitives() if isinstance(p, PCB_PrimitivePad)]) == 1

    warn_codes = {w.code for w in warnings}
    assert {
        "UNSUPPORTED_COPPER_LAYER",
        "NON_CIRCULAR_HOLE_LAYER",
        "CONSTRAINT_REGION_STASHED",
        "NON_SIMPLE_POUR_POLYGON",
        "UNMODELED_LAYER",
        "SLOTTED_OR_NONROUND_PAD_HOLE",
    }.issubset(warn_codes)

    # Re-export V3 preserves TEARDROP, Inner5 track, slot47, constraint region, and emits valid V3 stream
    v3_out = export_v3_pcb(board, pcb_uuid="v3-edge-pcb", board_uuid="b1", lib_registry=lib, pcb_native_meta=meta)
    out_ids = {(r["type"], r["id"]) for r in v3_out["ordered_records"]}
    assert ("TEARDROP", "td1") in out_ids
    assert ("LINE", "l_in5") in out_ids
    assert ("FILL", "slot47") in out_ids
    assert ("REGION", "cn1") in out_ids
    stream = serialize_v3_stream([v3_out])
    assert len(parse_v3_stream(stream)) == 1


def test_v2_and_v3_component_lcsc_part_and_attributes_edits_survive_roundtrip() -> None:
    """Edits to comp.lcsc_part and comp.attributes sync into raw_attr_records & inline attrs on V2/V3 export."""
    lib, fp, _ = _make_test_library()

    # --- V2 import with existing Supplier Part + custom ATTR + inline Supplier Part ---
    v2_records = [
        ["DOCTYPE", "PCB", "1.7"],
        ["COMPONENT", "c1", 0, 1, 1000, 1000, 0, {"Supplier Part": "C111111", "value": "1k"}, 0],
        ["ATTR", "a1", 0, "c1", 3, 1000, 1100, "Designator", "R1", 0, 1, "Arial", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
        ["ATTR", "a2", 0, "c1", 3, None, None, "Footprint", fp.uuid, 0, 0, "default", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
        ["ATTR", "a3", 0, "c1", 3, None, None, "Supplier Part", "C111111", 0, 0, "default", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
        ["ATTR", "a4", 0, "c1", 3, None, None, "Manufacturer", "OldMfg", 0, 0, "default", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
        ["ATTR", "a5", 0, "c1", 3, None, None, "Value", "1k", 0, 0, "default", 45, 6, 0, 0, 3, 0, 0, 0, 0, 0],
    ]
    w1: list[NativeConversionWarning] = []
    board_v2, meta_v2 = import_v2_pcb(v2_records, doc_uuid="pcb-attr-v2", name="AttrV2", lib_registry=lib, warnings=w1)
    assert w1 == []
    comp_v2 = board_v2.list_primitives(kind="component")[0]
    assert isinstance(comp_v2, PCB_PrimitiveComponent)
    assert comp_v2.lcsc_part == "C111111"
    assert comp_v2.attributes["Manufacturer"] == "OldMfg"

    # Mutate lcsc_part, value, existing ATTR attribute, and add a new attribute
    comp_v2.lcsc_part = "C888888"
    comp_v2.value = "4.7k"
    comp_v2.attributes["Manufacturer"] = "Yageo"
    comp_v2.attributes["Note"] = "DNP"

    # V2 -> V2 re-export & re-import
    exported_v2 = export_v2_pcb(board_v2, lib_registry=lib, pcb_native_meta=meta_v2)
    comp_rec_v2 = next(r for r in exported_v2 if r[0] == "COMPONENT")
    assert comp_rec_v2[7]["Supplier Part"] == "C888888"
    assert comp_rec_v2[7]["value"] == "4.7k"
    assert comp_rec_v2[7]["Note"] == "DNP"

    w2: list[NativeConversionWarning] = []
    re_v2, _ = import_v2_pcb(exported_v2, doc_uuid="pcb-attr-v2", name="AttrV2", lib_registry=lib, warnings=w2)
    assert w2 == []
    re_comp_v2 = re_v2.list_primitives(kind="component")[0]
    assert isinstance(re_comp_v2, PCB_PrimitiveComponent)
    assert re_comp_v2.lcsc_part == "C888888"
    assert re_comp_v2.value == "4.7k"
    assert re_comp_v2.attributes["Supplier Part"] == "C888888"
    assert re_comp_v2.attributes["Manufacturer"] == "Yageo"
    assert re_comp_v2.attributes["Note"] == "DNP"

    # Cross-format V2 -> V3 export & re-import
    exported_v3_from_v2 = export_v3_pcb(
        board_v2, pcb_uuid="pcb-attr-v3", board_uuid="b1", lib_registry=lib, pcb_native_meta=meta_v2
    )
    w3: list[NativeConversionWarning] = []
    board_v3, meta_v3 = import_v3_pcb(
        parse_v3_stream(serialize_v3_stream([exported_v3_from_v2]))[0],
        doc_uuid="pcb-attr-v3",
        name="AttrV3",
        lib_registry=lib,
        warnings=w3,
    )
    assert w3 == []
    comp_v3 = board_v3.list_primitives(kind="component")[0]
    assert isinstance(comp_v3, PCB_PrimitiveComponent)
    assert comp_v3.lcsc_part == "C888888"
    assert comp_v3.value == "4.7k"
    assert comp_v3.attributes["Manufacturer"] == "Yageo"
    assert comp_v3.attributes["Note"] == "DNP"

    # --- V3 -> V3 mutation (including preserved V3 raw_attr_records with Supplier Part + LCSC Part) ---
    # Add a native V3 ATTR with Manufacturer and mutate lcsc_part + Manufacturer on V3 board
    v3_with_attrs: dict[str, Any] = {
        "doc_head": {"docType": "PCB", "uuid": "pcb-attr-v3-direct", "client": "testclient"},
        "records": {},
        "ordered_records": [
            {"type": "META", "id": "META", "ticket": 2, "data": {"title": "AttrV3Direct", "board": "b1", "parent": ""}},
            {
                "type": "COMPONENT",
                "id": "vc1",
                "ticket": 3,
                "data": {
                    "partitionId": None,
                    "groupId": 0,
                    "layerId": 1,
                    "locked": False,
                    "zIndex": -1,
                    "x": 500,
                    "y": 500,
                    "angle": 0,
                    "attrs": {"Supplier Part": "C111111"},
                },
            },
            {"type": "ATTR", "id": "va1", "ticket": 4, "data": {"parentId": "vc1", "layerId": 3, "key": "Designator", "value": "R2", "x": 500, "y": 550}},
            {"type": "ATTR", "id": "va2", "ticket": 5, "data": {"parentId": "vc1", "layerId": 3, "key": "Footprint", "value": fp.uuid, "x": None, "y": None}},
            {"type": "ATTR", "id": "va3", "ticket": 6, "data": {"parentId": "vc1", "layerId": 3, "key": "Supplier Part", "value": "C111111", "x": None, "y": None}},
            {"type": "ATTR", "id": "va4", "ticket": 7, "data": {"parentId": "vc1", "layerId": 3, "key": "Tolerance", "value": "5%", "x": None, "y": None}},
        ],
    }
    w4: list[NativeConversionWarning] = []
    b_v3_dir, meta_v3_dir = import_v3_pcb(
        v3_with_attrs, doc_uuid="pcb-attr-v3-direct", name="AttrV3Direct", lib_registry=lib, warnings=w4
    )
    assert w4 == []
    c_v3_dir = b_v3_dir.list_primitives(kind="component")[0]
    assert isinstance(c_v3_dir, PCB_PrimitiveComponent)
    assert c_v3_dir.lcsc_part == "C111111"
    c_v3_dir.lcsc_part = "C999999"
    c_v3_dir.attributes["Tolerance"] = "1%"
    c_v3_dir.attributes["Extra"] = "RevB"

    re_v3_doc = export_v3_pcb(
        b_v3_dir, pcb_uuid="pcb-attr-v3-direct", board_uuid="b1", lib_registry=lib, pcb_native_meta=meta_v3_dir
    )
    w5: list[NativeConversionWarning] = []
    b_v3_after, meta_v3_after = import_v3_pcb(
        parse_v3_stream(serialize_v3_stream([re_v3_doc]))[0],
        doc_uuid="pcb-attr-v3-direct",
        name="AttrV3Direct",
        lib_registry=lib,
        warnings=w5,
    )
    assert w5 == []
    c_v3_after = b_v3_after.list_primitives(kind="component")[0]
    assert isinstance(c_v3_after, PCB_PrimitiveComponent)
    assert c_v3_after.lcsc_part == "C999999"
    assert c_v3_after.attributes["Supplier Part"] == "C999999"
    assert c_v3_after.attributes["Tolerance"] == "1%"
    assert c_v3_after.attributes["Extra"] == "RevB"

    # Clearing lcsc_part to None removes stale Supplier Part ATTR and inline key
    c_v3_after.lcsc_part = None
    re_v3_cleared = export_v3_pcb(
        b_v3_after, pcb_uuid="pcb-attr-v3-direct", board_uuid="b1", lib_registry=lib, pcb_native_meta=meta_v3_after
    )
    w6: list[NativeConversionWarning] = []
    b_v3_cleared, _ = import_v3_pcb(
        parse_v3_stream(serialize_v3_stream([re_v3_cleared]))[0],
        doc_uuid="pcb-attr-v3-direct",
        name="AttrV3Direct",
        lib_registry=lib,
        warnings=w6,
    )
    assert w6 == []
    c_v3_cleared = b_v3_cleared.list_primitives(kind="component")[0]
    assert isinstance(c_v3_cleared, PCB_PrimitiveComponent)
    assert c_v3_cleared.lcsc_part is None


def test_pcb_mapper_has_zero_ast_stubs() -> None:
    """Verify src/jlceda/dmt/native/pcb_mapper.py passes strict zero-stub AST scan."""
    import ast

    mapper_path = Path(__file__).resolve().parents[1] / "src" / "jlceda" / "dmt" / "native" / "pcb_mapper.py"
    tree = ast.parse(mapper_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = list(node.body)
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body = body[1:]
            assert body, f"Empty function body: {node.name}"
            assert not (len(body) == 1 and isinstance(body[0], ast.Pass)), f"pass stub: {node.name}"
            assert not (
                len(body) == 1
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and body[0].value.value is Ellipsis
            ), f"ellipsis stub: {node.name}"
            for sub in ast.walk(node):
                if isinstance(sub, ast.Raise) and sub.exc is not None:
                    if isinstance(sub.exc, ast.Name):
                        assert sub.exc.id != "NotImplementedError"
                    elif isinstance(sub.exc, ast.Call) and isinstance(sub.exc.func, ast.Name):
                        assert sub.exc.func.id != "NotImplementedError"

