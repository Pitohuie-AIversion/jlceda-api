"""Deterministic tests for R2 high-precision 3D STEP component outlines and B-Rep geometry."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from jlceda.core.geometry import Point2D
from jlceda.lib import LIB_Footprint, LIB_FootprintPad, LIB_LibrariesList, PadShape, PadType
from jlceda.lib.templates import build_footprint_from_template
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.primitives import PCB_PrimitivePad
from jlceda.pcb.step_export import (
    StepExportOptions,
    export_board_step,
    inspect_step_summary,
    validate_step_text,
)
from jlceda.pcb.step_profiles import resolve_component_3d_model


def _assert_watertight_manifold_edges(step_text: str) -> None:
    """Verify every MANIFOLD_SOLID_BREP uses each EDGE_CURVE once .T. and once .F."""
    entities: dict[int, str] = {}
    for line in step_text.splitlines():
        m = re.match(r"^#(\d+)=(.+);$", line.strip())
        if m:
            entities[int(m.group(1))] = m.group(2)

    solids = [
        (eid, body)
        for eid, body in entities.items()
        if body.startswith("MANIFOLD_SOLID_BREP(")
    ]
    assert solids, "Expected at least one MANIFOLD_SOLID_BREP"

    for solid_id, solid_body in solids:
        shell_ref = int(re.findall(r"#(\d+)", solid_body)[0])
        shell_body = entities[shell_ref]
        assert shell_body.startswith("CLOSED_SHELL(")
        face_ids = [int(x) for x in re.findall(r"#(\d+)", shell_body)]
        edge_senses: dict[int, list[str]] = {}

        for fid in face_ids:
            face_body = entities[fid]
            assert face_body.startswith("ADVANCED_FACE(")
            bound_ids = [int(x) for x in re.findall(r"#(\d+)", face_body)[:-1]]
            for bid in bound_ids:
                bound_body = entities[bid]
                loop_id = int(re.findall(r"#(\d+)", bound_body)[0])
                loop_body = entities[loop_id]
                oe_ids = [int(x) for x in re.findall(r"#(\d+)", loop_body)]
                for oe_id in oe_ids:
                    oe_body = entities[oe_id]
                    m_oe = re.match(r"^ORIENTED_EDGE\('',\*,\*,#(\d+),(\.[TF]\.)\)$", oe_body)
                    assert m_oe is not None, f"Unexpected ORIENTED_EDGE: {oe_body}"
                    ec_id = int(m_oe.group(1))
                    sense = m_oe.group(2)
                    edge_senses.setdefault(ec_id, []).append(sense)

        assert edge_senses, f"Solid #{solid_id} has no edges"
        for ec_id, senses in edge_senses.items():
            assert sorted(senses) == [".F.", ".T."], (
                f"Solid #{solid_id} edge #{ec_id} is not 2-manifold: senses={senses}"
            )


def _extract_solid_z_range(step_text: str, solid_name_prefix: str) -> tuple[float, float]:
    """Extract world min/max Z of all CARTESIAN_POINT vertices belonging to matching solid(s)."""
    entities: dict[int, str] = {}
    for line in step_text.splitlines():
        m = re.match(r"^#(\d+)=(.+);$", line.strip())
        if m:
            entities[int(m.group(1))] = m.group(2)

    zs: list[float] = []
    for body in entities.values():
        if not body.startswith(f"MANIFOLD_SOLID_BREP('{solid_name_prefix}"):
            continue
        shell_id = int(re.findall(r"#(\d+)", body)[0])
        for fid in (int(x) for x in re.findall(r"#(\d+)", entities[shell_id])):
            face_body = entities[fid]
            for bid in (int(x) for x in re.findall(r"#(\d+)", face_body)[:-1]):
                loop_id = int(re.findall(r"#(\d+)", entities[bid])[0])
                for oe_id in (int(x) for x in re.findall(r"#(\d+)", entities[loop_id])):
                    ec_id = int(re.findall(r"#(\d+)", entities[oe_id])[0])
                    ec_body = entities[ec_id]
                    v_ids = [int(x) for x in re.findall(r"#(\d+)", ec_body)[:2]]
                    for vid in v_ids:
                        pt_id = int(re.findall(r"#(\d+)", entities[vid])[0])
                        pt_body = entities[pt_id]
                        m_pt = re.match(
                            r"^CARTESIAN_POINT\([^,]*,\(([^,]+),([^,]+),([^)]+)\)\)$",
                            pt_body,
                        )
                        assert m_pt is not None
                        zs.append(float(m_pt.group(3)))
    assert zs, f"No vertices found for solid prefix {solid_name_prefix!r}"
    return min(zs), max(zs)


def test_detailed_step_all_package_families_and_2manifold(tmp_path: Path) -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    board = PCB_Document(name="AllPackages4L", copper_layers=4)
    board.set_board_outline([(0, 0), (140, 0), (140, 100), (0, 100)], auto_close=True)

    # 13+ package families covering registry.py + templates.py + radial/cylinder + fallback
    board.place_component("R1", build_footprint_from_template("0402_SMD"), x=10, y=12, value="1k")
    board.place_component("C1", build_footprint_from_template("0603_SMD"), x=18, y=12, value="100nF")
    board.place_component("C2", build_footprint_from_template("0805_SMD"), x=28, y=12, value="1uF")
    board.place_component("R2", build_footprint_from_template("1206_SMD"), x=40, y=12, value="10R")
    board.place_component("D1", reg.get_footprint("SOD-123"), x=54, y=12, value="1N5819W")
    board.place_component("LED1", reg.get_footprint("0603_SMD"), x=68, y=12, value="LED_GREEN")
    board.place_component("Q1", build_footprint_from_template("SOT-23"), x=12, y=28, value="2N7002")
    board.place_component("U1", build_footprint_from_template("SOT-23-5"), x=24, y=28, value="LDO")
    board.place_component("U2", reg.get_footprint("SOT-223"), x=40, y=28, value="AMS1117")
    board.place_component("U3", build_footprint_from_template("SOT-223"), x=56, y=28, value="NCP1117")
    board.place_component("U4", build_footprint_from_template("SOIC-8"), x=75, y=28, value="LM358")
    board.place_component("U5", build_footprint_from_template("TSSOP-16"), x=95, y=28, value="74HC595")
    board.place_component("U6", build_footprint_from_template("QFN-24", exposed_pad=True), x=115, y=28, value="MCU")
    board.place_component("U7", build_footprint_from_template("LQFP-48"), x=20, y=55, rotation=90, value="STM32")
    board.place_component("U8", build_footprint_from_template("DIP-8"), x=48, y=55, value="NE555")
    board.place_component("J1", reg.get_footprint("HDR_1x4_2.54MM"), x=70, y=55, value="HDR_1x4")
    board.place_component("J2", build_footprint_from_template("HDR-2x5"), x=95, y=55, value="SWD")
    board.place_component("J3", reg.get_footprint("USB_TYPE_C_16P"), x=120, y=55, value="USB_C")
    board.place_component("Y1", reg.get_footprint("XTAL_3225_4P"), x=20, y=82, value="12MHz")
    board.place_component("SW1", reg.get_footprint("SW_TACT_2P"), x=40, y=82, value="SW_TACT")

    fp_radial = LIB_Footprint(
        uuid="fp-cap-radial",
        name="CAP_RADIAL_6X7",
        pads=[
            LIB_FootprintPad(
                pad_number="1", shape=PadShape.RECT, pad_type=PadType.THT,
                x=-1.25, y=0.0, width=1.6, height=1.6, drill_diameter=0.8, layer=12,
            ),
            LIB_FootprintPad(
                pad_number="2", shape=PadShape.ROUND, pad_type=PadType.THT,
                x=1.25, y=0.0, width=1.6, height=1.6, drill_diameter=0.8, layer=12,
            ),
        ],
    )
    board.place_component("C3", fp_radial, x=65, y=82, value="100uF", attributes={"height_mm": 6.5})

    fp_unknown = LIB_Footprint(
        uuid="fp-custom-lcsc",
        name="CUSTOM_8P_MODULE",
        pads=[
            LIB_FootprintPad(pad_number="1", x=-2.0, y=1.5, width=1.0, height=0.6, layer=1),
            LIB_FootprintPad(pad_number="2", x=-2.0, y=0.5, width=1.0, height=0.6, layer=1),
            LIB_FootprintPad(pad_number="3", x=-2.0, y=-0.5, width=1.0, height=0.6, layer=1),
            LIB_FootprintPad(pad_number="4", x=-2.0, y=-1.5, width=1.0, height=0.6, layer=1),
            LIB_FootprintPad(pad_number="5", x=2.0, y=-1.5, width=1.0, height=0.6, layer=1),
            LIB_FootprintPad(pad_number="6", x=2.0, y=-0.5, width=1.0, height=0.6, layer=1),
            LIB_FootprintPad(pad_number="7", x=2.0, y=0.5, width=1.0, height=0.6, layer=1),
            LIB_FootprintPad(pad_number="8", x=2.0, y=1.5, width=1.0, height=0.6, layer=1),
        ],
    )
    board.place_component("U9", fp_unknown, x=90, y=82, value="SENSOR")

    # Add cutout & mounting hole
    board.create_region([(105, 76), (115, 76), (115, 86), (105, 86)], region_type="CUTOUT", layer=int(PCB_LayerId.BOARD_OUTLINE))
    board.create_hole(x=130, y=82, diameter=3.2, plated=False)

    out_path = tmp_path / "all_packages_detailed.step"
    step_text, report = export_board_step(
        board,
        StepExportOptions(
            board_thickness_mm=1.6,
            detail_level="detailed",
            include_holes=True,
            include_colors=True,
            output_path=out_path,
        ),
    )

    assert report.detail_level == "detailed"
    assert report.component_count == 22
    assert report.component_solids > 180
    assert report.solid_count == 1 + report.component_solids
    assert report.cutout_count == 1
    assert report.hole_count >= 21  # 8 DIP + 4 HDR1x4 + 10 HDR2x5 + 2 Radial + 1 mounting hole = 25
    assert report.styled_solids == report.solid_count
    assert out_path.is_file()

    val = validate_step_text(step_text)
    assert val.valid is True, f"STEP validation failed: {val.errors}"
    assert val.solid_count == report.solid_count

    summary = inspect_step_summary(step_text)
    assert summary["manifold_solid_brep_count"] == report.solid_count
    assert summary["face_bound_count"] >= 2 * (report.cutout_count + report.hole_count)
    assert summary["cylindrical_surface_count"] >= report.hole_count + 20
    assert summary["styled_item_count"] == report.solid_count
    assert summary["colour_rgb_count"] >= 5
    # Top THT pins protrude below z=0 (-2.5), Top HDR pins reach +10.1
    assert summary["z_min"] == pytest.approx(-2.5)
    assert summary["z_max"] == pytest.approx(10.1)

    # Every single solid in the detailed assembly must be a mathematically watertight 2-manifold
    _assert_watertight_manifold_edges(step_text)


def test_top_vs_bottom_z_bounds_tht_protrusion_and_standoff() -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)
    board = PCB_Document(name="TopBottom6L", copper_layers=6)
    board.set_board_outline([(0, 0), (60, 0), (60, 40), (0, 40)], auto_close=True)

    # Top SMD with inherent standoff (SOIC-8: z0=0.10, body_top=1.75) -> [1.70, 3.35], leads down to 1.60
    board.place_component("U1", build_footprint_from_template("SOIC-8"), x=15, y=20, layer=1)
    # Bottom SMD (SOIC-8) -> body [-1.75, -0.10], leads up to 0.0
    board.place_component("U2", build_footprint_from_template("SOIC-8"), x=30, y=20, layer=2)
    # Top THT header -> pins [-2.5, 1.6 + 8.5] = [-2.5, 10.1]
    board.place_component("J1", reg.get_footprint("HDR_1x4_2.54MM"), x=15, y=32, layer=1)
    # Bottom THT header -> pins [-8.5, 1.6 + 2.5] = [-8.5, 4.1]
    board.place_component("J2", reg.get_footprint("HDR_1x4_2.54MM"), x=42, y=32, layer=2)

    step_text, _ = export_board_step(
        board,
        StepExportOptions(board_thickness_mm=1.6, detail_level="detailed"),
    )
    assert validate_step_text(step_text).valid is True
    _assert_watertight_manifold_edges(step_text)

    u1_body_z = _extract_solid_z_range(step_text, "U1_SOIC-8_body")
    assert u1_body_z == pytest.approx((1.70, 3.35))
    u1_lead_z = _extract_solid_z_range(step_text, "U1_SOIC-8_lead_1")
    assert u1_lead_z[0] == pytest.approx(1.60)
    assert u1_lead_z[1] > 1.70

    u2_body_z = _extract_solid_z_range(step_text, "U2_SOIC-8_body")
    assert u2_body_z == pytest.approx((-1.75, -0.10))
    u2_lead_z = _extract_solid_z_range(step_text, "U2_SOIC-8_lead_1")
    assert u2_lead_z[1] == pytest.approx(0.0)
    assert u2_lead_z[0] < -0.10

    j1_pin_z = _extract_solid_z_range(step_text, "J1_HDR_1x4_2.54MM_pin_1")
    assert j1_pin_z == pytest.approx((-2.5, 10.1))

    j2_pin_z = _extract_solid_z_range(step_text, "J2_HDR_1x4_2.54MM_pin_1")
    assert j2_pin_z == pytest.approx((-8.5, 4.1))


def test_dynamic_anchoring_hdr_usbc_and_sot223_pad2_vs_pad4() -> None:
    reg = LIB_LibrariesList(include_standard_parts=True)

    # 1. Non-centered HDR_1x4_2.54MM (pads at x=0..7.62)
    hdr_fp = reg.get_footprint("HDR_1x4_2.54MM")
    board = PCB_Document(name="AnchorCheck")
    board.set_board_outline([(-10, -10), (30, -10), (30, 20), (-10, 20)], auto_close=True)
    j1 = board.place_component("J1", hdr_fp, x=0.0, y=0.0)
    m_hdr = resolve_component_3d_model(j1)
    insulator = next(p for p in m_hdr.parts if p.part_role == "insulator")
    xs = [pt.x for pt in insulator.polygon_2d]
    # Insulator must center on 3.81 (midpoint of 0..7.62), enclosing all 4 pins symmetrically
    assert (min(xs) + max(xs)) * 0.5 == pytest.approx(3.81)
    assert min(xs) < 0.0 and max(xs) > 7.62

    # 2. Asymmetric USB_TYPE_C_16P (pads at y=+3.2, shell extends toward -y)
    usbc_fp = reg.get_footprint("USB_TYPE_C_16P")
    j2 = board.place_component("J2", usbc_fp, x=15.0, y=10.0)
    m_usbc = resolve_component_3d_model(j2)
    shell = next(p for p in m_usbc.parts if p.part_role == "shell")
    shell_ys = [pt.y for pt in shell.polygon_2d]
    assert max(shell_ys) >= 3.2
    assert min(shell_ys) < 0.0

    # 3. SOT-223: registry.py uses pad "2" as thermal tab; templates.py uses pad "4"
    u_reg = board.place_component("U1", reg.get_footprint("SOT-223"), x=5.0, y=5.0)
    u_tpl = board.place_component("U2", build_footprint_from_template("SOT-223"), x=15.0, y=5.0)
    m_reg = resolve_component_3d_model(u_reg)
    m_tpl = resolve_component_3d_model(u_tpl)

    reg_tab = next(p for p in m_reg.parts if p.part_role == "thermal_tab")
    tpl_tab = next(p for p in m_tpl.parts if p.part_role == "thermal_tab")
    assert min(pt.y for pt in reg_tab.polygon_2d) > 1.5
    assert min(pt.y for pt in tpl_tab.polygon_2d) > 1.5
    assert len([p for p in m_reg.parts if p.part_role.startswith("lead_")]) == 2
    assert len([p for p in m_tpl.parts if p.part_role.startswith("lead_")]) == 3


def test_cutout_and_hole_filtering_cylinder_sense_and_colors() -> None:
    board = PCB_Document(name="HoleFilterBoard")
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)

    # Valid interior cutout
    board.create_region([(5, 5), (12, 5), (12, 12), (5, 12)], region_type="CUTOUT", layer=int(PCB_LayerId.BOARD_OUTLINE))
    # Overlapping cutout (must be skipped)
    board.create_region([(10, 10), (16, 10), (16, 16), (10, 16)], region_type="CUTOUT", layer=int(PCB_LayerId.BOARD_OUTLINE))
    # Out-of-bounds cutout crossing board edge (must be skipped)
    board.create_region([(35, 5), (45, 5), (45, 12), (35, 12)], region_type="CUTOUT", layer=int(PCB_LayerId.BOARD_OUTLINE))

    # Valid hole
    board.create_hole(x=25.0, y=15.0, diameter=3.0, plated=False)
    # Concentric smaller duplicate hole (must be skipped; larger 3.0mm wins)
    board.create_hole(x=25.0, y=15.0, diameter=1.5, plated=False)
    # Hole inside valid cutout (must be skipped)
    board.create_hole(x=8.5, y=8.5, diameter=2.0, plated=False)
    # Hole crossing board edge (must be skipped)
    board.create_hole(x=39.5, y=25.0, diameter=2.0, plated=False)
    # Standalone NPTH pad (valid, separate location)
    board.create_pad(
        PCB_PrimitivePad(
            pad_number="MH1",
            shape=PadShape.ROUND,
            pad_type=PadType.NPTH,
            layer=int(PCB_LayerId.MULTI_LAYER),
            x=32.0,
            y=22.0,
            width=2.0,
            height=2.0,
            drill_diameter=2.0,
        )
    )

    # Also add a cylinder component to check .T. outward sense vs .F. inward hole sense
    fp_cyl = LIB_Footprint(
        uuid="fp-cyl-test",
        name="IND_CYL",
        pads=[LIB_FootprintPad(pad_number="1", x=-1.0, y=0.0, width=0.8, height=1.0, layer=1),
              LIB_FootprintPad(pad_number="2", x=1.0, y=0.0, width=0.8, height=1.0, layer=1)],
    )
    board.place_component("L1", fp_cyl, x=20.0, y=6.0, attributes={"step_profile": "cylinder", "body_width_mm": 3.0, "height_mm": 2.5})

    step_text, report = export_board_step(
        board,
        StepExportOptions(detail_level="detailed", include_holes=True, include_colors=True),
    )
    assert report.cutout_count == 1
    assert report.hole_count == 2
    assert report.styled_solids == report.solid_count
    assert validate_step_text(step_text).valid is True
    _assert_watertight_manifold_edges(step_text)

    # Verify .F. sense on hole CYLINDRICAL_SURFACE faces and .T. sense on solid cylinder faces
    assert re.search(r"ADVANCED_FACE\('',\(#\d+\),#\d+,\.F\.\);", step_text) is not None
    assert "MECHANICAL_DESIGN_GEOMETRIC_PRESENTATION_REPRESENTATION" in step_text

    # Without holes & colors
    no_hc_text, no_hc_rep = export_board_step(
        board,
        StepExportOptions(detail_level="detailed", include_holes=False, include_colors=False),
    )
    assert no_hc_rep.cutout_count == 0
    assert no_hc_rep.hole_count == 0
    assert no_hc_rep.styled_solids == 0
    assert "COLOUR_RGB" not in no_hc_text
    assert "STYLED_ITEM" not in no_hc_text
    assert inspect_step_summary(no_hc_text)["face_bound_count"] == 0
    assert validate_step_text(no_hc_text).valid is True


def test_standard_mode_refinements_chamfer_and_cylinder() -> None:
    board = PCB_Document(name="StandardRefinements")
    board.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)

    board.place_component("U1", build_footprint_from_template("QFN-24", exposed_pad=True), x=10, y=15)
    fp_cyl = LIB_Footprint(
        uuid="fp-std-cyl",
        name="RADIAL_CYL",
        pads=[LIB_FootprintPad(pad_number="1", x=-1.0, y=0.0, width=0.8, height=1.0, layer=1),
              LIB_FootprintPad(pad_number="2", x=1.0, y=0.0, width=0.8, height=1.0, layer=1)],
    )
    board.place_component("C1", fp_cyl, x=28, y=15, attributes={"step_profile": "cylinder", "body_width_mm": 4.0, "height_mm": 5.0})

    step_text, report = export_board_step(board, StepExportOptions(detail_level="standard"))
    assert report.detail_level == "standard"
    assert report.component_count == 2
    assert report.component_solids == 2
    assert report.solid_count == 3
    assert validate_step_text(step_text).valid is True
    _assert_watertight_manifold_edges(step_text)

    summary = inspect_step_summary(step_text)
    assert summary["cylindrical_surface_count"] >= 1
    assert summary["styled_item_count"] == 0
    # QFN-24 standard solid has Pin-1 chamfer (5-sided prism -> 7 ADVANCED_FACEs)
    m_qfn = re.search(r"MANIFOLD_SOLID_BREP\('U1_[^']*',#(\d+)\);", step_text)
    assert m_qfn is not None
    shell_id = m_qfn.group(1)
    m_shell = re.search(rf"#{shell_id}=CLOSED_SHELL\('',\(([^)]+)\)\);", step_text)
    assert m_shell is not None
    assert len(m_shell.group(1).split(",")) == 7


def test_validate_step_text_detects_corrupt_brep_and_style_hierarchy() -> None:
    corrupt_brep = """ISO-10303-21;
HEADER;
FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));
ENDSEC;
DATA;
#1=CARTESIAN_POINT('',(0.,0.,0.));
#2=CLOSED_SHELL('',(#1));
#3=MANIFOLD_SOLID_BREP('Bad',#1);
#4=STYLED_ITEM('c',(#1),#3);
ENDSEC;
END-ISO-10303-21;
"""
    val = validate_step_text(corrupt_brep)
    assert val.valid is False
    joined = " | ".join(val.errors)
    assert "MANIFOLD_SOLID_BREP #3" in joined
    assert "CLOSED_SHELL #2" in joined
