"""Comprehensive deterministic tests for Deep Gerber/Excellon Inspection and Complex Board DFM Review."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from pydantic import ValidationError as PydanticValidationError

from jlceda.core.errors import ValidationError
from jlceda.core.geometry import BBox
from jlceda.lib.models import LIB_Footprint, LIB_FootprintPad, PadShape, PadType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb.dfm_deep import (
    DeepDfmIssue,
    DeepDfmRules,
    DrillLayerAnalysis,
    FabCapabilityProfile,
    FabTier,
    GerberGeometryLayer,
    PCB_DfmReviewer,
    PrototypeReviewReport,
    extract_gerber_geometry,
    format_prototype_review_markdown,
    review_board_dfm,
    review_manufacturing_bundle,
)
from jlceda.pcb.dfm_verify import parse_gerber
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.pcb.primitives import PCB_PrimitivePad


def _build_clean_multilayer_board(copper_layers: int = 2) -> tuple[PCB_Document, LIB_LibrariesList]:
    lib = LIB_LibrariesList()
    fp_0603 = lib.get_footprint("0603_SMD")
    fp_hdr = lib.get_footprint("HDR_1x4_2.54MM")

    board = PCB_Document(name=f"Clean{copper_layers}L", copper_layers=copper_layers)
    board.set_board_outline([(0, 0), (60, 0), (60, 50), (0, 50)], auto_close=True)

    r1 = board.place_component("R1", fp_0603, x=15.0, y=25.0, value="10k", lcsc_part="C25804")
    j1 = board.place_component("J1", fp_hdr, x=32.0, y=25.0, value="HDR4", lcsc_part="C492401")
    r1.get_pad("1").net_name = "VCC"
    r1.get_pad("2").net_name = "SIG"
    j1.get_pad("1").net_name = "VCC"
    j1.get_pad("2").net_name = "SIG"

    p_r1_1 = r1.world_pad_position("1")
    p_j1_1 = j1.world_pad_position("1")
    # Route VCC with a safe 45-degree mitered bend (135 deg interior angle)
    board.create_track(p_r1_1, (p_r1_1.x, 30.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")
    board.create_track((p_r1_1.x, 30.0), (p_r1_1.x + 2.0, 32.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")
    board.create_track((p_r1_1.x + 2.0, 32.0), (p_j1_1.x, 32.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")
    board.create_track((p_j1_1.x, 32.0), p_j1_1, width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="VCC")

    p_r1_2 = r1.world_pad_position("2")
    p_j1_2 = j1.world_pad_position("2")
    board.create_track(p_r1_2, (20.0, 18.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="SIG")
    board.create_via(20.0, 18.0, diameter=0.60, drill_diameter=0.30, net_name="SIG", start_layer=1, end_layer=2)
    board.create_track((20.0, 18.0), (p_j1_2.x, 18.0), width=0.25, layer=PCB_LayerId.BOTTOM_LAYER, net_name="SIG")
    board.create_track((p_j1_2.x, 18.0), p_j1_2, width=0.25, layer=PCB_LayerId.BOTTOM_LAYER, net_name="SIG")

    if copper_layers >= 4:
        board.create_track((22.0, 12.0), (32.0, 12.0), width=0.25, layer=PCB_LayerId.INNER_1, net_name="GND_IN")
        board.create_track((22.0, 14.0), (32.0, 14.0), width=0.25, layer=PCB_LayerId.INNER_2, net_name="PWR_IN")
    if copper_layers == 6:
        board.create_track((22.0, 10.0), (32.0, 10.0), width=0.25, layer=PCB_LayerId.INNER_3, net_name="SIG3")
        board.create_track((22.0, 8.0), (32.0, 8.0), width=0.25, layer=PCB_LayerId.INNER_4, net_name="SIG4")

    board.create_hole(5.0, 5.0, diameter=2.0, plated=False)
    board.create_text("REV-1.0", 30.0, 42.0, layer=PCB_LayerId.TOP_SILK, height=1.0, stroke_width=0.15)
    return board, lib


def _write_gerber_file(path: Path, body_lines: list[str]) -> None:
    lines = [
        "G04 Test Gerber*",
        "%FSLAX46Y46*%",
        "%MOMM*%",
        "%LPD*%",
        *body_lines,
        "M02*",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. RS-274X Arc BBox, %AM Macros, Multi-Contour G36/G37 & Boolean LPC/IPNEG
# ---------------------------------------------------------------------------


def test_parse_gerber_arc_bbox_exactness() -> None:
    # Semicircle arc centered at (10, 10), radius 5 mm, from (5, 10) to (15, 10) via top (10, 15) using G02 CW
    gerber = "\n".join(
        [
            "%FSLAX46Y46*%",
            "%MOMM*%",
            "%LPD*%",
            "%ADD10C,0.2000*%",
            "D10*",
            "G75*",
            "X5000000Y10000000D02*",
            "G02X15000000Y10000000I5000000J0D01*",
            "M02*",
        ]
    )
    summary = parse_gerber(gerber, filename="arc_test.GTL")
    assert summary.syntax_errors == []
    assert summary.draw_count == 1
    assert summary.bbox is not None
    assert summary.bbox.min_x == pytest.approx(5.0, abs=1e-4)
    assert summary.bbox.max_x == pytest.approx(15.0, abs=1e-4)
    assert summary.bbox.min_y == pytest.approx(10.0, abs=1e-4)
    # Cardinal top peak (10, 15) is captured even though endpoints both had y=10!
    assert summary.bbox.max_y == pytest.approx(15.0, abs=1e-4)

    # G74 single-quadrant quarter arc from (15, 10) to (10, 15) CCW (G03) around (10, 10)
    g74_gerber = "\n".join(
        [
            "%FSLAX46Y46*%",
            "%MOMM*%",
            "%LPD*%",
            "%ADD10C,0.2000*%",
            "D10*",
            "G74*",
            "X15000000Y10000000D02*",
            "G03X10000000Y15000000I5000000J0D01*",
            "M02*",
        ]
    )
    g74_sum = parse_gerber(g74_gerber, filename="g74.GTL")
    assert g74_sum.bbox is not None
    assert g74_sum.bbox.min_x == pytest.approx(10.0, abs=1e-4)
    assert g74_sum.bbox.max_x == pytest.approx(15.0, abs=1e-4)
    assert g74_sum.bbox.min_y == pytest.approx(10.0, abs=1e-4)
    assert g74_sum.bbox.max_y == pytest.approx(15.0, abs=1e-4)


def test_extract_gerber_geometry_macros_multicontour_and_lpc() -> None:
    # Macro with $n arithmetic, vector line (20), center rect (21), circle exposure=0 hole (1), outline (4)
    gerber = "\n".join(
        [
            "%FSLAX46Y46*%",
            "%MOMM*%",
            "%AMCUSTOMPAD*",
            "0 Macro test*",
            "$4=$2/2*",
            "21,1,$1,$2,0,0,45*",
            "1,0,$4,0,0*",
            "%",
            "%ADD10CUSTOMPAD,2.0X1.0*%",
            "%ADD11C,0.2500*%",
            "%LPD*%",
            "D10*",
            "X10000000Y10000000D03*",
            "D11*",
            "X10000000Y10000000D02*",
            "X15000000Y10000000D01*",
            "G75*",
            "G03X15000000Y15000000I0J2500000D01*",
            "G01*",
            # Multi-contour G36/G37 split by D02
            "G36*",
            "X20000000Y20000000D02*",
            "X24000000Y20000000D01*",
            "X24000000Y24000000D01*",
            "X20000000Y24000000D01*",
            "X20000000Y20000000D01*",
            "X30000000Y20000000D02*",
            "X34000000Y20000000D01*",
            "X34000000Y24000000D01*",
            "X30000000Y24000000D01*",
            "X30000000Y20000000D01*",
            "G37*",
            "M02*",
        ]
    )
    geom = extract_gerber_geometry(gerber, filename="macro.GTL")
    assert isinstance(geom, GerberGeometryLayer)
    assert geom.role == "top_copper"
    assert geom.syntax_errors == []
    assert geom.flash_count == 1
    assert geom.arc_count == 1
    assert geom.region_count == 1
    assert geom.min_trace_width_mm == pytest.approx(0.25)
    assert geom.min_spacing_mm is not None and geom.min_spacing_mm > 4.0


def test_extract_gerber_geometry_negative_plane_and_touch_grouping() -> None:
    # Touching LPD segments + pad must group together -> no zero-clearance spacing issue
    # Separated copper at 0.30 mm -> min_spacing_mm == 0.30
    gerber = "\n".join(
        [
            "%FSLAX46Y46*%",
            "%MOMM*%",
            "%LPD*%",
            "%ADD10C,0.2000*%",
            "%ADD11C,1.0000*%",
            "D11*",
            "X10000000Y10000000D03*",
            "D10*",
            "X10000000Y10000000D02*",
            "X15000000Y10000000D01*",
            "X15000000Y14000000D01*",
            # Separate pad at (10, 11.3): center dist 1.3, radius 0.5 + 0.5 -> edge gap = 0.30 mm
            "D11*",
            "X10000000Y11300000D03*",
            "M02*",
        ]
    )
    geom = extract_gerber_geometry(gerber, filename="touch.GTL")
    assert geom.min_spacing_mm == pytest.approx(0.30, abs=1e-3)

    # %IPNEG*% negative plane test
    neg_gerber = "\n".join(
        [
            "%FSLAX46Y46*%",
            "%MOMM*%",
            "%IPNEG*%",
            "%ADD10C,1.2000*%",
            "D10*",
            "X10000000Y10000000D03*",
            "M02*",
        ]
    )
    neg_geom = extract_gerber_geometry(neg_gerber, filename="plane.G1")
    assert neg_geom.role == "inner_copper"
    assert neg_geom.syntax_errors == []


# ---------------------------------------------------------------------------
# 2. Clean 2 / 4 / 6 Layer Boards & Capability Tiering
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("layers", [2, 4, 6])
def test_clean_multilayer_boards_pass_prototype_review(tmp_path: Path, layers: int) -> None:
    board, lib = _build_clean_multilayer_board(copper_layers=layers)
    reviewer = PCB_DfmReviewer()
    out_dir = tmp_path / f"mfg_{layers}l"
    report = reviewer.review_prototype(board, output_dir=out_dir, lib_registry=lib)
    assert isinstance(report, PrototypeReviewReport)
    assert report.passed is True, [i.model_dump() for i in report.issues if i.severity == "ERROR"]
    assert report.summary.copper_layers == layers
    assert report.summary.recommended_fab_tier == FabTier.STANDARD
    assert report.summary.error_count == 0
    assert report.summary.bom_rows > 0
    assert report.summary.cpl_rows > 0

    md = format_prototype_review_markdown(report)
    assert "PASSED" in md
    assert f"{layers}-layer" in md


def test_capability_tier_classification_standard_precision_advanced_beyond() -> None:
    lib = LIB_LibrariesList()
    fp_0603 = lib.get_footprint("0603_SMD")

    def _board_with_trace_and_via(trace_w: float, via_d: float, via_drill: float) -> PCB_Document:
        b = PCB_Document(name="TierTest", copper_layers=2)
        b.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
        r1 = b.place_component("R1", fp_0603, x=15.0, y=15.0, lcsc_part="C25804")
        r1.get_pad("1").net_name = "N1"
        p1 = r1.world_pad_position("1")
        b.create_track(p1, (p1.x, 22.0), width=trace_w, layer=PCB_LayerId.TOP_LAYER, net_name="N1")
        b.create_via(p1.x, 22.0, diameter=via_d, drill_diameter=via_drill, net_name="N1")
        return b

    # Precision tier: 0.10 mm trace (< 0.127 standard, >= 0.09 precision), 0.20 mm via drill
    b_prec = _board_with_trace_and_via(0.10, 0.35, 0.20)
    rep_prec_std = PCB_DfmReviewer(FabCapabilityProfile.standard()).review_board(b_prec)
    assert rep_prec_std.passed is False
    assert rep_prec_std.summary.recommended_fab_tier == FabTier.PRECISION

    rep_prec_ok = PCB_DfmReviewer(FabCapabilityProfile.precision()).review_board(b_prec)
    assert rep_prec_ok.passed is True
    assert rep_prec_ok.summary.recommended_fab_tier == FabTier.PRECISION

    # Advanced tier: 0.07 mm trace (< 0.09 precision, >= 0.06)
    b_adv = _board_with_trace_and_via(0.07, 0.25, 0.15)
    rep_adv = PCB_DfmReviewer(FabCapabilityProfile.precision()).review_board(b_adv)
    assert rep_adv.summary.recommended_fab_tier == FabTier.ADVANCED

    # Beyond capability: 0.04 mm trace (< 0.06)
    b_beyond = _board_with_trace_and_via(0.04, 0.20, 0.08)
    rep_beyond = PCB_DfmReviewer(FabCapabilityProfile.precision()).review_board(b_beyond)
    assert rep_beyond.summary.recommended_fab_tier == FabTier.BEYOND_CAPABILITY


# ---------------------------------------------------------------------------
# 3. Deterministic Injection Tests for DFM101 - DFM114
# ---------------------------------------------------------------------------


def test_dfm101_to_dfm114_all_rules_triggered_deterministically(tmp_path: Path) -> None:
    board, _ = _build_clean_multilayer_board(copper_layers=2)
    mfg = PCB_ManufactureData()

    def _fresh(name: str) -> Path:
        d = tmp_path / name
        mfg.export_all(board, d)
        return d

    # DFM101: Open / non-closed outline in GKO
    d101 = _fresh("d101")
    _write_gerber_file(
        d101 / "Gerber_BoardOutlineLayer.GKO",
        [
            "%ADD10C,0.1000*%",
            "D10*",
            "X0Y0D02*",
            "X50000000Y0D01*",
            "X50000000Y40000000D01*",
        ],
    )
    r101 = review_manufacturing_bundle(d101)
    assert not r101.passed
    assert any(i.code == "DFM101" for i in r101.issues)

    # DFM102: Copper & drill inside internal BOARD_CUTOUT polygon of GKO
    d102 = _fresh("d102")
    _write_gerber_file(
        d102 / "Gerber_BoardOutlineLayer.GKO",
        [
            "%ADD10C,0.1000*%",
            "D10*",
            "X0Y0D02*",
            "X60000000Y0D01*",
            "X60000000Y50000000D01*",
            "X0Y50000000D01*",
            "X0Y0D01*",
            # Cutout around (15, 25) where R1 pads are located
            "X12000000Y22000000D02*",
            "X18000000Y22000000D01*",
            "X18000000Y28000000D01*",
            "X12000000Y28000000D01*",
            "X12000000Y22000000D01*",
        ],
    )
    r102 = review_manufacturing_bundle(d102)
    assert any(i.code == "DFM102" for i in r102.issues)

    # DFM103: Narrow Gerber drawn trace (0.08 mm < 0.127 mm)
    d103 = _fresh("d103")
    gtl = d103 / "Gerber_TopLayer.GTL"
    gtl.write_text(
        gtl.read_text(encoding="utf-8").replace(
            "M02*",
            "%ADD90C,0.0800*%\nD90*\nX10000000Y10000000D02*\nX20000000Y10000000D01*\nM02*",
        ),
        encoding="utf-8",
    )
    r103 = review_manufacturing_bundle(d103)
    assert any(i.code == "DFM103" and i.measured_mm == pytest.approx(0.08) for i in r103.issues)

    # DFM104: Gerber copper-to-copper spacing < 0.127 mm (two parallel traces 0.05 mm apart)
    d104 = _fresh("d104")
    gtl = d104 / "Gerber_TopLayer.GTL"
    gtl.write_text(
        gtl.read_text(encoding="utf-8").replace(
            "M02*",
            "%ADD91C,0.2000*%\nD91*\nX8000000Y8000000D02*\nX14000000Y8000000D01*\n"
            "X8000000Y8250000D02*\nX14000000Y8250000D01*\nM02*",
        ),
        encoding="utf-8",
    )
    r104 = review_manufacturing_bundle(d104)
    assert any(i.code == "DFM104" and i.measured_mm == pytest.approx(0.05, abs=1e-3) for i in r104.issues)

    # DFM105: Solder mask bridge < 0.08 mm (two GTS flashes with 0.04 mm dam)
    d105 = _fresh("d105")
    gts = d105 / "Gerber_TopSolderMaskLayer.GTS"
    gts.write_text(
        gts.read_text(encoding="utf-8").replace(
            "M02*",
            "%ADD92R,0.5000X0.5000*%\nD92*\nX45000000Y10000000D03*\nX45540000Y10000000D03*\nM02*",
        ),
        encoding="utf-8",
    )
    r105 = review_manufacturing_bundle(d105)
    assert any(i.code == "DFM105" and i.measured_mm == pytest.approx(0.04, abs=1e-3) for i in r105.issues)

    # DFM106: Silkscreen over solder mask opening
    d106 = _fresh("d106")
    gto = d106 / "Gerber_TopSilkscreenLayer.GTO"
    # R1 pad 1 is around (14.2, 25.0)
    gto.write_text(
        gto.read_text(encoding="utf-8").replace(
            "M02*",
            "%ADD93C,0.1500*%\nD93*\nX13500000Y25000000D02*\nX15500000Y25000000D01*\nM02*",
        ),
        encoding="utf-8",
    )
    r106 = review_manufacturing_bundle(d106)
    assert any(i.code == "DFM106" for i in r106.issues)

    # DFM107: Undrilled circular flash + rotated G36/G37 pad without mask opening vs allowed tented via
    d107 = _fresh("d107")
    gtl = d107 / "Gerber_TopLayer.GTL"
    gtl.write_text(
        gtl.read_text(encoding="utf-8").replace(
            "M02*",
            # Undrilled D03 pad at (48, 42)
            "%ADD94C,1.0000*%\nD94*\nX48000000Y42000000D03*\n"
            # Undrilled rotated 45-deg G36/G37 pad at (48, 35)
            "G36*\nX47500000Y35000000D02*\nX48000000Y34500000D01*\n"
            "X48500000Y35000000D01*\nX48000000Y35500000D01*\nX47500000Y35000000D01*\nG37*\n"
            # Tented via at (20, 18) -> drilled in Drill_Through.drl, no GTS opening -> ALLOWED!
            "M02*",
        ),
        encoding="utf-8",
    )
    r107 = review_manufacturing_bundle(d107)
    d107_errors = [i for i in r107.issues if i.code == "DFM107" and i.severity == "ERROR"]
    assert len(d107_errors) == 2
    assert any(i.location and abs(i.location.y - 42.0) < 0.1 for i in d107_errors)
    assert any(i.location and abs(i.location.y - 35.0) < 0.1 for i in d107_errors)
    # Tented via (20, 18) is NOT flagged as error, only INFO when report_tented_vias=True
    assert not any(i.location and abs(i.location.x - 20.0) < 0.1 for i in d107_errors)
    r107_info = review_manufacturing_bundle(d107, rules=DeepDfmRules(report_tented_vias=True))
    assert any(i.code == "DFM107" and i.severity == "INFO" for i in r107_info.issues)

    # DFM108: Insufficient annular ring (< 0.075 mm) + blind drill missing endpoint pad
    d108 = _fresh("d108")
    drl = d108 / "Drill_Through.drl"
    # Via at (20, 18) has diameter 0.60; enlarge drill to 0.50 -> ring 0.05 < 0.075
    drl.write_text(drl.read_text(encoding="utf-8").replace("T01C0.3000", "T01C0.5000"), encoding="utf-8")
    r108 = review_manufacturing_bundle(d108)
    assert any(i.code == "DFM108" and i.severity == "ERROR" for i in r108.issues)

    # Single-sided THT pad (only on .GTL, missing on .GBL) passes when require_all_layer_pads=False, warns when True
    d108_single = _fresh("d108_single")
    gbl_single = d108_single / "Gerber_BottomLayer.GBL"
    gbl_single.write_text(
        gbl_single.read_text(encoding="utf-8").replace("X32000000Y25000000D03*", ""),
        encoding="utf-8",
    )
    r_clean = review_manufacturing_bundle(d108_single)
    assert not any(i.code == "DFM108" for i in r_clean.issues)
    r_req_all = review_manufacturing_bundle(d108_single, rules=DeepDfmRules(require_all_layer_pads=True))
    assert any(i.code == "DFM108" and i.severity == "WARNING" for i in r_req_all.issues)

    # Blind drill Drill_Blind_1_15.drl missing copper pad on endpoint .G1 triggers DFM108 ERROR
    d108_blind = _fresh("d108_blind")
    _write_gerber_file(
        d108_blind / "Gerber_InnerLayer1.G1",
        ["%ADD10C,0.2500*%", "D10*", "X10000000Y10000000D03*"],
    )
    _write_gerber_file(
        d108_blind / "Gerber_InnerLayer2.G2",
        ["%ADD10C,0.2500*%", "D10*", "X10000000Y10000000D03*"],
    )
    (d108_blind / "Drill_Blind_1_15.drl").write_text(
        "M48\nMETRIC,TZ\nT01C0.2500\n%\nG90\n; PLATED\nT01\nX40.0000Y40.0000\nM30\n",
        encoding="utf-8",
    )
    r_blind = review_manufacturing_bundle(d108_blind)
    assert any(i.code == "DFM108" and i.severity == "ERROR" for i in r_blind.issues)

    # DFM109: NPTH G85 routed slot violating copper clearance + METRIC,LZ decoding
    d109 = _fresh("d109")
    # Place a routed NPTH slot right near R1 pad (14.2, 25.0)
    (d109 / "NPTH_Slot.drl").write_text(
        "\n".join(
            [
                "M48",
                "METRIC,LZ,000.000",
                "T01C0.8000",
                "%",
                "G90",
                "; NON_PLATED",
                "T01",
                "X01420Y02550G85X01600Y02550",
                "M30",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    r109 = review_manufacturing_bundle(d109)
    assert any(i.code == "DFM109" for i in r109.issues)
    assert any(dl.slot_count == 1 for dl in r109.drill_layers)

    # DFM110: Duplicate drill hit & hole-to-hole wall clearance violation
    d110 = _fresh("d110")
    drl = d110 / "Drill_Through.drl"
    drl.write_text(
        drl.read_text(encoding="utf-8").replace(
            "X20.0000Y18.0000",
            "X20.0000Y18.0000\nX20.0000Y18.0000\nX20.4000Y18.0000",
        ),
        encoding="utf-8",
    )
    r110 = review_manufacturing_bundle(d110)
    assert sum(1 for i in r110.issues if i.code == "DFM110") >= 2
    assert any(dl.duplicate_hits >= 1 for dl in r110.drill_layers)

    # DFM111: Drill aspect ratio > 10.0:1 (1.6 / 0.14 = 11.43)
    d111 = _fresh("d111")
    drl = d111 / "Drill_Through.drl"
    drl.write_text(drl.read_text(encoding="utf-8").replace("T01C0.3000", "T01C0.1400"), encoding="utf-8")
    r111 = review_manufacturing_bundle(d111)
    assert any(i.code == "DFM111" and i.measured_mm and i.measured_mm > 10.0 for i in r111.issues)

    # DFM112: Incomplete inner layer pair (.G1 without .G2)
    d112 = _fresh("d112")
    _write_gerber_file(d112 / "Gerber_InnerLayer1.G1", ["%ADD10C,0.2500*%", "D10*", "X10000000Y10000000D03*"])
    r112 = review_manufacturing_bundle(d112)
    assert any(i.code == "DFM112" for i in r112.issues)

    # DFM113: Acute interior angle (< 45 deg) acid trap vs safe pad-entry exemption
    d113 = _fresh("d113")
    gtl = d113 / "Gerber_TopLayer.GTL"
    gtl.write_text(
        gtl.read_text(encoding="utf-8").replace(
            "M02*",
            # Sharp hairpin foldback at (40, 10) -> ~14 deg interior angle in open space
            "%ADD95C,0.2000*%\nD95*\nX35000000Y10000000D02*\nX40000000Y10000000D01*\nX35000000Y11250000D01*\n"
            # Acute junction INSIDE a large 3.0 mm pad at (45, 25) -> EXEMPTED!
            "%ADD96C,3.0000*%\nD96*\nX45000000Y25000000D03*\n"
            "D95*\nX44000000Y25000000D02*\nX45000000Y25000000D01*\nX44000000Y25200000D01*\nM02*",
        ),
        encoding="utf-8",
    )
    r113 = review_manufacturing_bundle(d113)
    d113_issues = [i for i in r113.issues if i.code == "DFM113"]
    assert len(d113_issues) == 1
    assert d113_issues[0].location is not None
    assert d113_issues[0].location.x == pytest.approx(40.0, abs=0.05)

    # DFM114: CPL component missing from BOM + BOM missing LCSC Part
    d114 = _fresh("d114")
    (d114 / "BOM.csv").write_text(
        "Designator,Quantity,Name,Value,FootprintUUID,LCSC Part\nR1,1,0603_SMD,10k,std-fp-0603,\n",
        encoding="utf-8",
    )
    r114 = review_manufacturing_bundle(d114)
    assert any(i.code == "DFM114" and i.severity == "ERROR" for i in r114.issues)
    assert any(i.code == "DFM114" and i.severity == "WARNING" for i in r114.issues)


def test_dfm109_lpc_antipad_clears_npth_copper_cleanly(tmp_path: Path) -> None:
    """Painter's-algorithm %LPC*% clearance around NPTH hole prevents false DFM109 errors."""
    board, lib = _build_clean_multilayer_board(copper_layers=2)
    # Add a GND pour covering the board (inset 1 mm from edge) with %LPC*% moat around mounting hole (5, 5)
    board.create_pour(
        [(1.0, 1.0), (59.0, 1.0), (59.0, 49.0), (1.0, 49.0)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.40,
        thermal_relief=False,
    )
    # Anchor pour to GND far from hole
    board.create_via(50.0, 40.0, diameter=0.60, drill_diameter=0.30, net_name="GND")

    rep = PCB_DfmReviewer().review_prototype(board, output_dir=tmp_path / "lpc_clean", lib_registry=lib)
    assert not any(i.code == "DFM109" for i in rep.issues)
    assert not any(i.code == "DFM104" for i in rep.issues)


# ---------------------------------------------------------------------------
# 4. Deterministic Injection Tests for DFM201 - DFM210 & Reviewer Contracts
# ---------------------------------------------------------------------------


def test_dfm201_to_dfm210_board_checks() -> None:
    lib = LIB_LibrariesList()
    fp_0603 = lib.get_footprint("0603_SMD")

    # DFM202: 6-layer blind/buried via index mapping + non-adjacent buried warning + aspect ratio error
    b202 = PCB_Document(name="Stackup6L", copper_layers=6)
    b202.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    # Non-adjacent buried via INNER_1 (15) -> INNER_3 (17)
    b202.create_via(
        10.0,
        15.0,
        diameter=0.50,
        drill_diameter=0.30,
        start_layer=PCB_LayerId.INNER_1,
        end_layer=PCB_LayerId.INNER_3,
        net_name="N1",
    )
    # Excessive aspect ratio via (1.6 / 0.12 = 13.33 > 10.0)
    b202.create_via(
        20.0,
        15.0,
        diameter=0.30,
        drill_diameter=0.12,
        start_layer=PCB_LayerId.TOP_LAYER,
        end_layer=PCB_LayerId.BOTTOM_LAYER,
        net_name="N2",
    )
    r202 = review_board_dfm(b202)
    assert r202.summary.blind_buried_vias == 1
    assert any(i.code == "DFM202" and i.severity == "WARNING" for i in r202.issues)
    assert any(i.code == "DFM202" and i.severity == "ERROR" for i in r202.issues)

    # DFM203: Dead copper island & insufficient thermal spokes
    b203 = PCB_Document(name="DeadIsland", copper_layers=2)
    b203.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    b203.create_pour([(2, 2), (38, 2), (38, 28), (2, 28)], net_name="GND", layer=1, clearance_mm=0.25, thermal_relief=True)
    b203.create_pad(PCB_PrimitivePad(pad_number="G1", x=10.0, y=15.0, width=1.6, height=1.2, net_name="GND"))
    # Foreign tracks blocking 3 of 4 spokes around (10, 15) and splitting right island at x=20
    b203.create_track((20.0, 1.0), (20.0, 29.0), width=0.5, layer=1, net_name="SIG")
    b203.create_track((11.2, 13.0), (11.2, 17.0), width=0.3, layer=1, net_name="VCC")
    b203.create_track((8.8, 13.0), (8.8, 17.0), width=0.3, layer=1, net_name="VCC")
    b203.create_track((8.0, 16.2), (12.0, 16.2), width=0.3, layer=1, net_name="VCC")
    r203 = review_board_dfm(b203)
    assert r203.summary.dead_copper_islands >= 1
    assert any(i.code == "DFM203" and "island" in i.message.lower() for i in r203.issues)
    assert any(i.code == "DFM203" and "spokes" in i.message.lower() for i in r203.issues)

    # DFM204: Board-level acute trace acid trap
    b204 = PCB_Document(name="BoardAcid", copper_layers=2)
    b204.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    b204.create_track((10.0, 10.0), (20.0, 10.0), width=0.25, layer=1, net_name="SIG")
    b204.create_track((20.0, 10.0), (10.0, 12.0), width=0.25, layer=1, net_name="SIG")
    r204 = review_board_dfm(b204)
    assert any(i.code == "DFM204" for i in r204.issues)

    # DFM205 & DFM209: Fine-pitch component (< 0.08 mm solder mask bridge & missing fiducials)
    fp_fine = LIB_Footprint(
        name="FINE_QFN",
        pads=[
            LIB_FootprintPad(pad_number=str(i + 1), x=-1.5 + i * 0.40, y=0.0, width=0.25, height=0.80, layer=1)
            for i in range(6)
        ],
    )
    b205 = PCB_Document(name="FinePitch", copper_layers=2)
    b205.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    # Gap = 0.40 - 0.25 = 0.15 mm; bridge = 0.15 - 2*0.05 = 0.05 < 0.08 mm!
    b205.place_component("U1", fp_fine, x=20.0, y=15.0)
    r205 = review_board_dfm(b205)
    assert any(i.code == "DFM205" for i in r205.issues)
    assert any(i.code == "DFM209" and "fiducial" in i.message.lower() for i in r205.issues)
    assert any(i.code == "DFM209" and "LCSC" in i.message for i in r205.issues)

    # Adding 2 fiducials satisfies fiducial requirement
    b205.create_pad(PCB_PrimitivePad(pad_number="FID1", shape=PadShape.ROUND, x=3.0, y=3.0, width=1.0, height=1.0))
    b205.create_pad(PCB_PrimitivePad(pad_number="FID2", shape=PadShape.ROUND, x=37.0, y=27.0, width=1.0, height=1.0))
    r205_fid = review_board_dfm(b205)
    assert not any(i.code == "DFM209" and "fiducial" in i.message.lower() for i in r205_fid.issues)

    # DFM206: Courtyard collision using lib_registry
    b206 = PCB_Document(name="CourtyardClash", copper_layers=2)
    b206.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    b206.place_component("R1", fp_0603, x=15.0, y=15.0, lcsc_part="C25804")
    b206.place_component("R2", fp_0603, x=17.5, y=15.0, lcsc_part="C25804")  # 0603 courtyard +/-1.45 overlaps!
    r206 = review_board_dfm(b206, lib_registry=lib)
    assert any(i.code == "DFM206" and i.severity == "ERROR" for i in r206.issues)

    # DFM207 & DFM208: NPTH-to-copper & Silkscreen readability
    b207 = PCB_Document(name="NpthSilk", copper_layers=2)
    b207.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    b207.create_hole(15.0, 15.0, diameter=2.0, plated=False)
    b207.create_track((16.1, 10.0), (16.1, 20.0), width=0.20, layer=1, net_name="N1")  # 0.0 < 0.25
    b207.create_text("TINY", 25.0, 20.0, layer=PCB_LayerId.TOP_SILK, height=0.50, stroke_width=0.08)
    r207 = review_board_dfm(b207)
    assert any(i.code == "DFM207" and i.severity == "ERROR" for i in r207.issues)
    assert any(i.code == "DFM208" and i.severity == "WARNING" for i in r207.issues)

    # DFM210: Rotated 45-deg pad edge & mask overlap check
    b210 = PCB_Document(name="RotatedPad", copper_layers=2)
    b210.set_board_outline([(0, 0), (30, 0), (30, 30), (0, 30)], auto_close=True)
    b210.create_pad(PCB_PrimitivePad(pad_number="P1", x=1.0, y=1.0, width=2.0, height=1.0, rotation=45.0))
    b210.create_pad(PCB_PrimitivePad(pad_number="P2", x=15.0, y=15.0, width=1.2, height=0.8, rotation=45.0))
    b210.create_pad(PCB_PrimitivePad(pad_number="P3", x=15.8, y=15.8, width=1.2, height=0.8, rotation=45.0))
    r210 = review_board_dfm(b210)
    assert sum(1 for i in r210.issues if i.code == "DFM210") >= 2


def test_reviewer_missing_outline_no_crash_and_cross_pass_dedup(tmp_path: Path) -> None:
    # 1. Missing outline does NOT raise ExportError; returns failed report with DFM201/DRC001
    empty_board = PCB_Document(name="MissingOutline")
    reviewer = PCB_DfmReviewer()
    rep_no_out = reviewer.review_prototype(empty_board, output_dir=tmp_path / "no_out")
    assert rep_no_out.passed is False
    assert any(i.code == "DFM201" and "DRC001" in i.message for i in rep_no_out.issues)
    assert rep_no_out.gerber_layers == []

    # 2. Negative solder_mask_expansion_mm rejected
    board, lib = _build_clean_multilayer_board(copper_layers=2)
    with pytest.raises(ValidationError):
        reviewer.review_prototype(board, solder_mask_expansion_mm=-0.05)

    # 3. Cross-pass deduplication: thin track flagged by DRC002 & DFM103 at same (x, y) is deduplicated
    board.create_track((8.0, 38.0), (14.0, 38.0), width=0.08, layer=PCB_LayerId.TOP_LAYER, net_name="THIN")
    rep_dedup = reviewer.review_prototype(board, output_dir=tmp_path / "dedup", lib_registry=lib)
    assert rep_dedup.passed is False
    thin_matches = [
        i
        for i in rep_dedup.issues
        if (i.code == "DFM201" and "[DRC002]" in i.message) or i.code == "DFM103"
    ]
    assert len(thin_matches) == 1
    assert "Gerber corroborated: DFM103" in thin_matches[0].message


def test_deep_dfm_model_validation() -> None:
    with pytest.raises(PydanticValidationError):
        DeepDfmRules(unknown_flag=True)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        FabCapabilityProfile(min_trace_width_mm=-0.1)
    with pytest.raises(ValidationError):
        DeepDfmRules(outline_margin_tol_mm=-0.2)
    with pytest.raises(PydanticValidationError):
        DeepDfmIssue(code="DFM101", severity="FATAL", category="outline", message="bad")  # type: ignore[arg-type]


def test_split_copper_pour_no_false_dfm107_and_rotated_pad_with_trace_still_flagged(
    tmp_path: Path,
) -> None:
    """Challenge Bug 1 regression: split pour secondary face <= 36 mm^2 must not trigger DFM107,
    while an actual rotated undrilled SMD pad with an entering trace missing mask STILL triggers DFM107."""
    board = PCB_Document(name="SplitPourMfg", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    board.create_pour(
        [(2.0, 5.0), (26.0, 5.0), (26.0, 11.0), (2.0, 11.0)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.3,
        thermal_relief=False,
    )
    # Anchor left face with via and right small face (~26 mm^2) with trace
    board.create_via(6.0, 8.0, diameter=0.60, drill_diameter=0.30, net_name="GND")
    board.create_track((21.0, 2.0), (21.0, 20.0), width=0.50, layer=PCB_LayerId.TOP_LAYER, net_name="SIG1")
    board.create_track((34.0, 8.0), (24.0, 8.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="GND")
    board.create_via(34.0, 8.0, diameter=0.60, drill_diameter=0.30, net_name="GND")

    # Add a 45-deg rotated pad with a trace connected to it on TopLayer
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="RP1",
            shape=PadShape.RECT,
            pad_type=PadType.SMD,
            layer=PCB_LayerId.TOP_LAYER,
            x=10.0,
            y=22.0,
            width=1.6,
            height=0.8,
            rotation=45.0,
            net_name="SIG2",
        )
    )
    board.create_track((10.0, 22.0), (16.0, 22.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="SIG2")

    out_dir = tmp_path / "split_pour_out"
    rep = PCB_DfmReviewer().review_prototype(board, output_dir=out_dir)
    assert not any(i.code == "DFM107" and i.severity == "ERROR" for i in rep.issues)
    rep_mfg = review_manufacturing_bundle(out_dir)
    assert rep_mfg.passed is True, [i.model_dump() for i in rep_mfg.issues if i.severity == "ERROR"]
    assert not any(i.code == "DFM107" and i.severity == "ERROR" for i in rep_mfg.issues)

    # Remove the rotated pad's G36/G37 mask opening from GTS -> DFM107 ERROR must still fire!
    gts_path = out_dir / "Gerber_TopSolderMaskLayer.GTS"
    gts_lines = gts_path.read_text(encoding="utf-8").splitlines()
    filtered_gts: list[str] = []
    skip_region = False
    for ln in gts_lines:
        if ln.strip() == "G36*":
            skip_region = True
            continue
        if skip_region:
            if ln.strip() == "G37*":
                skip_region = False
            continue
        filtered_gts.append(ln)
    gts_path.write_text("\n".join(filtered_gts) + "\n", encoding="utf-8")

    rep_missing_mask = review_manufacturing_bundle(out_dir)
    d107_errs = [i for i in rep_missing_mask.issues if i.code == "DFM107" and i.severity == "ERROR"]
    assert len(d107_errs) == 1
    assert d107_errs[0].location is not None
    assert d107_errs[0].location.x == pytest.approx(10.0, abs=0.05)
    assert d107_errs[0].location.y == pytest.approx(22.0, abs=0.05)


def test_ipneg_negative_plane_no_false_dfm102_error(tmp_path: Path) -> None:
    """Challenge Bug 2 regression: valid %IPNEG*% negative plane with LPD antipad around NPTH must pass DFM102."""
    board, _ = _build_clean_multilayer_board(copper_layers=4)
    out_dir = tmp_path / "ipneg_plane"
    PCB_ManufactureData().export_all(board, out_dir)

    # Replace InnerLayer1 (.G1) with a valid %IPNEG*% negative plane containing a 3.0 mm LPD antipad around hole (5, 5)
    (out_dir / "Gerber_InnerLayer1.G1").write_text(
        "\n".join(
            [
                "%FSLAX46Y46*%",
                "%MOMM*%",
                "%IPNEG*%",
                "%LPD*%",
                "%ADD10C,3.0000*%",
                "D10*",
                "X5000000Y5000000D03*",
                "M02*",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rep = review_manufacturing_bundle(out_dir)
    assert not any(i.code == "DFM102" and i.file == "Gerber_InnerLayer1.G1" for i in rep.issues)
    assert not any(i.code == "DFM109" and i.layer == "inner_copper" for i in rep.issues)


def test_dfm113_mid_segment_acute_t_junction_vs_90deg_t_junction(tmp_path: Path) -> None:
    """Minor observation regression: mid-segment 30-deg T-junction triggers DFM113 while 90-deg passes."""
    board, _ = _build_clean_multilayer_board(copper_layers=2)
    out_dir = tmp_path / "t_junction"
    PCB_ManufactureData().export_all(board, out_dir)

    gtl_path = out_dir / "Gerber_TopLayer.GTL"
    # Continuous horizontal trace (10, 40) -> (30, 40)
    # 30-deg branch landing mid-segment at (20, 40) from (15.67, 42.5)
    # 90-deg branch landing mid-segment at (25, 40) from (25, 45)
    gtl_path.write_text(
        gtl_path.read_text(encoding="utf-8").replace(
            "M02*",
            "%ADD97C,0.2000*%\nD97*\n"
            "X10000000Y40000000D02*\nX30000000Y40000000D01*\n"
            "X15670000Y42500000D02*\nX20000000Y40000000D01*\n"
            "X25000000Y45000000D02*\nX25000000Y40000000D01*\n"
            "M02*",
        ),
        encoding="utf-8",
    )

    rep = review_manufacturing_bundle(out_dir)
    d113 = [i for i in rep.issues if i.code == "DFM113"]
    assert len(d113) == 1
    assert d113[0].location is not None
    assert d113[0].location.x == pytest.approx(20.0, abs=0.05)
    assert d113[0].location.y == pytest.approx(40.0, abs=0.05)
    assert d113[0].measured_mm is not None and d113[0].measured_mm == pytest.approx(30.0, abs=0.2)


def test_rotated_pad_before_tracks_with_clean_pour_triggers_dfm107(tmp_path: Path) -> None:
    """Challenge Bug 3 regression: rotated SMD pad placed before tracks/vias with a clean pour
    must still trigger DFM107 ERROR when its GTS solder mask opening is missing."""
    board = PCB_Document(name="RotBefore", copper_layers=2)
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="RP1",
            shape=PadShape.RECT,
            pad_type=PadType.SMD,
            layer=PCB_LayerId.TOP_LAYER,
            x=10.0,
            y=22.0,
            width=1.6,
            height=0.8,
            rotation=45.0,
            net_name="SIG2",
        )
    )
    board.create_track((10.0, 22.0), (16.0, 22.0), width=0.25, layer=PCB_LayerId.TOP_LAYER, net_name="SIG2")
    board.create_pour(
        [(2.0, 5.0), (26.0, 5.0), (26.0, 11.0), (2.0, 11.0)],
        net_name="GND",
        layer=PCB_LayerId.TOP_LAYER,
        clearance_mm=0.3,
        thermal_relief=False,
    )
    board.create_via(6.0, 8.0, diameter=0.60, drill_diameter=0.30, net_name="GND")

    out_dir = tmp_path / "rot_before_out"
    PCB_ManufactureData().export_all(board, out_dir)

    # Strip G36*...G37* mask opening from Gerber_TopSolderMaskLayer.GTS
    gts_path = out_dir / "Gerber_TopSolderMaskLayer.GTS"
    gts_lines = gts_path.read_text(encoding="utf-8").splitlines()
    filtered_gts: list[str] = []
    skip_region = False
    for ln in gts_lines:
        if ln.strip() == "G36*":
            skip_region = True
            continue
        if skip_region:
            if ln.strip() == "G37*":
                skip_region = False
            continue
        filtered_gts.append(ln)
    gts_path.write_text("\n".join(filtered_gts) + "\n", encoding="utf-8")

    rep = review_manufacturing_bundle(out_dir)
    d107_errs = [i for i in rep.issues if i.code == "DFM107" and i.severity == "ERROR"]
    assert len(d107_errs) == 1
    assert d107_errs[0].location is not None
    assert d107_errs[0].location.x == pytest.approx(10.0, abs=0.05)
    assert d107_errs[0].location.y == pytest.approx(22.0, abs=0.05)


