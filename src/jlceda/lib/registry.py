"""Component library registry and built-in standard parts catalog."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError as PydanticValidationError

from jlceda.core.errors import ConflictError, NotFoundError, ValidationError
from jlceda.core.geometry import BBox
from jlceda.core.validation import require_non_empty_str, require_uuid
from jlceda.lib.models import (
    LIB_Classification,
    LIB_Device,
    LIB_Footprint,
    LIB_FootprintPad,
    LIB_SimulationModel,
    LIB_Symbol,
    LIB_SymbolPin,
    PadShape,
    PadType,
    PinElectricalType,
)

if TYPE_CHECKING:
    from jlceda.lib.lcsc_online import LcscComponentBundle


class LIB_LibrariesList:
    """In-memory and serializable library registry for symbols, footprints, simulation models, and devices."""

    def __init__(self, include_standard_parts: bool = True) -> None:
        self._symbols: dict[str, LIB_Symbol] = {}
        self._footprints: dict[str, LIB_Footprint] = {}
        self._simulation_models: dict[str, LIB_SimulationModel] = {}
        self._devices: dict[str, LIB_Device] = {}
        if include_standard_parts:
            self._seed_standard_parts()

    def _seed_standard_parts(self) -> None:
        def _two_pin_symbol(slug: str, name: str, prefix: str, pin_names: tuple[str, str]) -> LIB_Symbol:
            return LIB_Symbol(
                uuid=f"std-sym-{slug}",
                name=name,
                designator_prefix=prefix,
                pins=[
                    LIB_SymbolPin(
                        pin_number="1",
                        pin_name=pin_names[0],
                        electrical_type=PinElectricalType.PASSIVE,
                        x=-5.08,
                        y=0.0,
                        rotation=0.0,
                    ),
                    LIB_SymbolPin(
                        pin_number="2",
                        pin_name=pin_names[1],
                        electrical_type=PinElectricalType.PASSIVE,
                        x=5.08,
                        y=0.0,
                        rotation=180.0,
                    ),
                ],
            )

        def _two_pad_smd_footprint(
            slug: str,
            name: str,
            pitch_half: float,
            pad_w: float,
            pad_h: float,
            courtyard: BBox,
        ) -> LIB_Footprint:
            return LIB_Footprint(
                uuid=f"std-fp-{slug}",
                name=name,
                pads=[
                    LIB_FootprintPad(
                        pad_number="1",
                        shape=PadShape.RECT,
                        pad_type=PadType.SMD,
                        x=-pitch_half,
                        y=0.0,
                        width=pad_w,
                        height=pad_h,
                        layer=1,
                    ),
                    LIB_FootprintPad(
                        pad_number="2",
                        shape=PadShape.RECT,
                        pad_type=PadType.SMD,
                        x=pitch_half,
                        y=0.0,
                        width=pad_w,
                        height=pad_h,
                        layer=1,
                    ),
                ],
                courtyard=courtyard,
            )

        fp_0603 = _two_pad_smd_footprint(
            "0603",
            "0603_SMD",
            pitch_half=0.8,
            pad_w=0.8,
            pad_h=0.9,
            courtyard=BBox(min_x=-1.45, min_y=-0.7, max_x=1.45, max_y=0.7),
        )
        fp_sod123 = _two_pad_smd_footprint(
            "sod123",
            "SOD-123",
            pitch_half=1.6,
            pad_w=1.0,
            pad_h=1.2,
            courtyard=BBox(min_x=-2.4, min_y=-1.0, max_x=2.4, max_y=1.0),
        )
        self.register_footprint(fp_0603)
        self.register_footprint(fp_sod123)

        # Built-in SPICE .MODEL definitions for standard diodes/LEDs
        sim_led = LIB_SimulationModel(
            uuid="std-sim-led-green",
            name="LED_GREEN",
            model_type="SPICE_MODEL",
            spice_text=".MODEL LED_GREEN D(IS=1e-18 N=2.2 RS=5.0 BV=5.0)",
            pin_order=["1", "2"],
        )
        sim_schottky = LIB_SimulationModel(
            uuid="std-sim-1n5819w",
            name="D1N5819W",
            model_type="SPICE_MODEL",
            spice_text=".MODEL D1N5819W D(IS=3e-5 N=1.08 RS=0.45 BV=40 IBV=1e-3)",
            pin_order=["1", "2"],
        )
        self.register_simulation_model(sim_led)
        self.register_simulation_model(sim_schottky)

        two_pin_specs = [
            ("r-0603", "R_0603", "R", ("1", "2"), LIB_Classification.RESISTOR, fp_0603, "C25804", "10k", None),
            ("c-0603", "C_0603", "C", ("1", "2"), LIB_Classification.CAPACITOR, fp_0603, "C15849", "100nF", None),
            ("l-0603", "L_0603", "L", ("1", "2"), LIB_Classification.INDUCTOR, fp_0603, "C1042", "10uH", None),
            ("led-0603", "LED_0603", "D", ("A", "K"), LIB_Classification.DIODE, fp_0603, "C2286", "LED_GREEN", sim_led.uuid),
            ("d-sod123", "D_SOD123", "D", ("A", "K"), LIB_Classification.DIODE, fp_sod123, "C81598", "D1N5819W", sim_schottky.uuid),
        ]
        for slug, name, prefix, pnames, cls, fp, lcsc, val, sim_uid in two_pin_specs:
            sym = _two_pin_symbol(slug, f"SYM_{name}", prefix, pnames)
            self.register_symbol(sym)
            self.register_device(
                LIB_Device(
                    uuid=f"std-dev-{slug}",
                    name=name,
                    lcsc_part=lcsc,
                    mpn=name,
                    manufacturer="Generic",
                    classification=cls,
                    symbol_uuid=sym.uuid,
                    footprint_uuid=fp.uuid,
                    pin_map={"1": "1", "2": "2"},
                    simulation_model_uuid=sim_uid,
                    attributes={"value": val},
                )
            )

        # Expanded standard SMD footprints & passive parts (0402, 0805)
        fp_0402 = _two_pad_smd_footprint(
            "0402",
            "0402_SMD",
            pitch_half=0.5,
            pad_w=0.5,
            pad_h=0.55,
            courtyard=BBox(min_x=-0.95, min_y=-0.45, max_x=0.95, max_y=0.45),
        )
        fp_0805 = _two_pad_smd_footprint(
            "0805",
            "0805_SMD",
            pitch_half=1.0,
            pad_w=1.0,
            pad_h=1.3,
            courtyard=BBox(min_x=-1.85, min_y=-0.95, max_x=1.85, max_y=0.95),
        )
        self.register_footprint(fp_0402)
        self.register_footprint(fp_0805)

        extra_passives = [
            ("r-0402", "R_0402", "R", LIB_Classification.RESISTOR, fp_0402, "C11702", "1k"),
            ("c-0402", "C_0402", "C", LIB_Classification.CAPACITOR, fp_0402, "C1525", "100nF"),
            ("r-0805", "R_0805", "R", LIB_Classification.RESISTOR, fp_0805, "C17414", "10k"),
            ("c-0805", "C_0805", "C", LIB_Classification.CAPACITOR, fp_0805, "C49678", "1uF"),
        ]
        for slug, name, prefix, cls, fp, lcsc, val in extra_passives:
            sym = _two_pin_symbol(slug, f"SYM_{name}", prefix, ("1", "2"))
            self.register_symbol(sym)
            self.register_device(
                LIB_Device(
                    uuid=f"std-dev-{slug}",
                    name=name,
                    lcsc_part=lcsc,
                    mpn=name,
                    manufacturer="Generic",
                    classification=cls,
                    symbol_uuid=sym.uuid,
                    footprint_uuid=fp.uuid,
                    pin_map={"1": "1", "2": "2"},
                    attributes={"value": val},
                )
            )

        # SOT-23 transistors (NMOS 2N7002 & NPN S8050)
        fp_sot23 = LIB_Footprint(
            uuid="std-fp-sot23",
            name="SOT-23",
            pads=[
                LIB_FootprintPad(pad_number="1", x=-0.95, y=-1.0, width=0.6, height=0.7, layer=1),
                LIB_FootprintPad(pad_number="2", x=0.95, y=-1.0, width=0.6, height=0.7, layer=1),
                LIB_FootprintPad(pad_number="3", x=0.0, y=1.0, width=0.6, height=0.7, layer=1),
            ],
            courtyard=BBox(min_x=-1.6, min_y=-1.6, max_x=1.6, max_y=1.6),
        )
        self.register_footprint(fp_sot23)

        sim_2n7002 = LIB_SimulationModel(
            uuid="std-sim-2n7002",
            name="M2N7002",
            model_type="SPICE_MODEL",
            spice_text=".MODEL M2N7002 NMOS(VTO=2.1 KP=0.35 RD=1.5 RS=0.5)",
            pin_order=["3", "1", "2"],
        )
        sim_s8050 = LIB_SimulationModel(
            uuid="std-sim-s8050",
            name="QS8050",
            model_type="SPICE_MODEL",
            spice_text=".MODEL QS8050 NPN(IS=1e-14 BF=200 VAF=80 RB=10)",
            pin_order=["3", "1", "2"],
        )
        self.register_simulation_model(sim_2n7002)
        self.register_simulation_model(sim_s8050)

        for slug, name, pnames, lcsc, mpn, sim_model, val in [
            ("nmos-2n7002", "NMOS_2N7002", ("G", "S", "D"), "C8545", "2N7002", sim_2n7002, "M2N7002"),
            ("npn-s8050", "NPN_S8050", ("B", "E", "C"), "C2146", "S8050", sim_s8050, "QS8050"),
        ]:
            sym_q = LIB_Symbol(
                uuid=f"std-sym-{slug}",
                name=f"SYM_{name}",
                designator_prefix="Q",
                pins=[
                    LIB_SymbolPin(pin_number="1", pin_name=pnames[0], electrical_type=PinElectricalType.INPUT, x=-5.08, y=0.0),
                    LIB_SymbolPin(pin_number="2", pin_name=pnames[1], electrical_type=PinElectricalType.PASSIVE, x=0.0, y=-5.08),
                    LIB_SymbolPin(pin_number="3", pin_name=pnames[2], electrical_type=PinElectricalType.PASSIVE, x=0.0, y=5.08),
                ],
            )
            self.register_symbol(sym_q)
            self.register_device(
                LIB_Device(
                    uuid=f"std-dev-{slug}",
                    name=name,
                    lcsc_part=lcsc,
                    mpn=mpn,
                    manufacturer="Generic",
                    classification=LIB_Classification.TRANSISTOR,
                    symbol_uuid=sym_q.uuid,
                    footprint_uuid=fp_sot23.uuid,
                    pin_map={"1": "1", "2": "2", "3": "3"},
                    simulation_model_uuid=sim_model.uuid,
                    attributes={"value": val},
                )
            )

        # SOIC-8 footprint & LM358 dual op-amp (with behavioral SPICE subcircuit)
        fp_soic8 = LIB_Footprint(
            uuid="std-fp-soic8",
            name="SOIC-8",
            pads=[
                LIB_FootprintPad(pad_number=str(i), x=-2.7, y=1.905 - (i - 1) * 1.27, width=1.5, height=0.6, layer=1)
                for i in range(1, 5)
            ]
            + [
                LIB_FootprintPad(pad_number=str(i), x=2.7, y=-1.905 + (i - 5) * 1.27, width=1.5, height=0.6, layer=1)
                for i in range(5, 9)
            ],
            courtyard=BBox(min_x=-3.8, min_y=-2.8, max_x=3.8, max_y=2.8),
        )
        self.register_footprint(fp_soic8)
        sim_lm358 = LIB_SimulationModel(
            uuid="std-sim-lm358",
            name="LM358",
            model_type="SPICE_SUBCKT",
            spice_text=".SUBCKT LM358 1 2 3 4 5 6 7 8\nE1 1 4 3 2 1e5\nE2 7 4 5 6 1e5\n.ENDS LM358",
            pin_order=[str(i) for i in range(1, 9)],
        )
        self.register_simulation_model(sim_lm358)
        sym_lm358 = LIB_Symbol(
            uuid="std-sym-opamp-lm358",
            name="SYM_OPAMP_LM358",
            designator_prefix="U",
            pins=[
                LIB_SymbolPin(pin_number="1", pin_name="OUT1", electrical_type=PinElectricalType.OUTPUT, x=-7.62, y=3.81),
                LIB_SymbolPin(pin_number="2", pin_name="IN1-", electrical_type=PinElectricalType.INPUT, x=-7.62, y=1.27),
                LIB_SymbolPin(pin_number="3", pin_name="IN1+", electrical_type=PinElectricalType.INPUT, x=-7.62, y=-1.27),
                LIB_SymbolPin(pin_number="4", pin_name="GND", electrical_type=PinElectricalType.POWER_IN, x=-7.62, y=-3.81),
                LIB_SymbolPin(pin_number="5", pin_name="IN2+", electrical_type=PinElectricalType.INPUT, x=7.62, y=-3.81),
                LIB_SymbolPin(pin_number="6", pin_name="IN2-", electrical_type=PinElectricalType.INPUT, x=7.62, y=-1.27),
                LIB_SymbolPin(pin_number="7", pin_name="OUT2", electrical_type=PinElectricalType.OUTPUT, x=7.62, y=1.27),
                LIB_SymbolPin(pin_number="8", pin_name="VCC", electrical_type=PinElectricalType.POWER_IN, x=7.62, y=3.81),
            ],
        )
        self.register_symbol(sym_lm358)
        self.register_device(
            LIB_Device(
                uuid="std-dev-opamp-lm358",
                name="OPAMP_LM358",
                lcsc_part="C7950",
                mpn="LM358",
                manufacturer="Texas Instruments",
                classification=LIB_Classification.IC,
                symbol_uuid=sym_lm358.uuid,
                footprint_uuid=fp_soic8.uuid,
                pin_map={str(i): str(i) for i in range(1, 9)},
                simulation_model_uuid=sim_lm358.uuid,
                attributes={"value": "LM358"},
            )
        )

        # Tactile switch & 3225 SMD crystal
        fp_sw = _two_pad_smd_footprint(
            "sw-tact-2p",
            "SW_TACT_2P",
            pitch_half=2.25,
            pad_w=1.2,
            pad_h=1.4,
            courtyard=BBox(min_x=-3.2, min_y=-2.0, max_x=3.2, max_y=2.0),
        )
        sym_sw = _two_pin_symbol("sw-tact-2p", "SYM_SW_TACT_2P", "SW", ("1", "2"))
        self.register_footprint(fp_sw)
        self.register_symbol(sym_sw)
        self.register_device(
            LIB_Device(
                uuid="std-dev-sw-tact-2p",
                name="SW_TACT_2P",
                lcsc_part="C318884",
                mpn="TS-1101",
                manufacturer="Generic",
                classification=LIB_Classification.MECHANICAL,
                symbol_uuid=sym_sw.uuid,
                footprint_uuid=fp_sw.uuid,
                pin_map={"1": "1", "2": "2"},
                attributes={"value": "SW_TACT"},
            )
        )

        fp_xtal = LIB_Footprint(
            uuid="std-fp-xtal-3225",
            name="XTAL_3225_4P",
            pads=[
                LIB_FootprintPad(pad_number="1", x=-1.1, y=-0.8, width=1.4, height=1.2, layer=1),
                LIB_FootprintPad(pad_number="2", x=1.1, y=-0.8, width=1.4, height=1.2, layer=1),
                LIB_FootprintPad(pad_number="3", x=1.1, y=0.8, width=1.4, height=1.2, layer=1),
                LIB_FootprintPad(pad_number="4", x=-1.1, y=0.8, width=1.4, height=1.2, layer=1),
            ],
            courtyard=BBox(min_x=-2.1, min_y=-1.7, max_x=2.1, max_y=1.7),
        )
        sym_xtal = LIB_Symbol(
            uuid="std-sym-xtal-3225",
            name="SYM_XTAL_3225",
            designator_prefix="Y",
            pins=[
                LIB_SymbolPin(pin_number="1", pin_name="X1", electrical_type=PinElectricalType.PASSIVE, x=-5.08, y=2.54),
                LIB_SymbolPin(pin_number="2", pin_name="GND1", electrical_type=PinElectricalType.POWER_IN, x=5.08, y=-2.54),
                LIB_SymbolPin(pin_number="3", pin_name="X2", electrical_type=PinElectricalType.PASSIVE, x=5.08, y=2.54),
                LIB_SymbolPin(pin_number="4", pin_name="GND2", electrical_type=PinElectricalType.POWER_IN, x=-5.08, y=-2.54),
            ],
        )
        self.register_footprint(fp_xtal)
        self.register_symbol(sym_xtal)
        self.register_device(
            LIB_Device(
                uuid="std-dev-xtal-3225",
                name="XTAL_3225",
                lcsc_part="C9002",
                mpn="X322512MSB4SI",
                manufacturer="YXC",
                classification=LIB_Classification.OTHER,
                symbol_uuid=sym_xtal.uuid,
                footprint_uuid=fp_xtal.uuid,
                pin_map={"1": "1", "2": "2", "3": "3", "4": "4"},
                attributes={"value": "12MHz"},
            )
        )

        # AMS1117-3.3 LDO regulator
        sym_ldo = LIB_Symbol(
            uuid="std-sym-ams1117-3v3",
            name="SYM_AMS1117_3V3",
            designator_prefix="U",
            pins=[
                LIB_SymbolPin(
                    pin_number="1",
                    pin_name="GND",
                    electrical_type=PinElectricalType.POWER_IN,
                    x=0.0,
                    y=-5.08,
                ),
                LIB_SymbolPin(
                    pin_number="2",
                    pin_name="VOUT",
                    electrical_type=PinElectricalType.POWER_OUT,
                    x=7.62,
                    y=0.0,
                ),
                LIB_SymbolPin(
                    pin_number="3",
                    pin_name="VIN",
                    electrical_type=PinElectricalType.POWER_IN,
                    x=-7.62,
                    y=0.0,
                ),
            ],
        )
        fp_sot223 = LIB_Footprint(
            uuid="std-fp-sot223",
            name="SOT-223",
            pads=[
                LIB_FootprintPad(pad_number="1", x=-2.3, y=-3.1, width=1.1, height=1.8, layer=1),
                LIB_FootprintPad(pad_number="2", x=0.0, y=3.1, width=3.2, height=1.8, layer=1),
                LIB_FootprintPad(pad_number="3", x=2.3, y=-3.1, width=1.1, height=1.8, layer=1),
            ],
            courtyard=BBox(min_x=-3.8, min_y=-4.5, max_x=3.8, max_y=4.5),
        )
        self.register_symbol(sym_ldo)
        self.register_footprint(fp_sot223)
        self.register_device(
            LIB_Device(
                uuid="std-dev-ams1117-3v3",
                name="AMS1117-3.3",
                lcsc_part="C6186",
                mpn="AMS1117-3.3",
                manufacturer="Advanced Monolithic Systems",
                classification=LIB_Classification.IC,
                symbol_uuid=sym_ldo.uuid,
                footprint_uuid=fp_sot223.uuid,
                pin_map={"1": "1", "2": "2", "3": "3"},
                attributes={"value": "AMS1117-3.3"},
            )
        )

        # HDR_1x4 THT 2.54mm header
        sym_hdr = LIB_Symbol(
            uuid="std-sym-hdr-1x4",
            name="SYM_HDR_1x4",
            designator_prefix="J",
            pins=[
                LIB_SymbolPin(
                    pin_number=str(i),
                    pin_name=f"P{i}",
                    electrical_type=PinElectricalType.PASSIVE,
                    x=0.0,
                    y=(i - 1) * 2.54,
                )
                for i in range(1, 5)
            ],
        )
        fp_hdr = LIB_Footprint(
            uuid="std-fp-hdr-1x4",
            name="HDR_1x4_2.54MM",
            pads=[
                LIB_FootprintPad(
                    pad_number=str(i),
                    shape=PadShape.RECT if i == 1 else PadShape.ROUND,
                    pad_type=PadType.THT,
                    x=(i - 1) * 2.54,
                    y=0.0,
                    width=1.7,
                    height=1.7,
                    drill_diameter=1.0,
                    layer=1,
                )
                for i in range(1, 5)
            ],
            courtyard=BBox(min_x=-1.5, min_y=-1.5, max_x=9.12, max_y=1.5),
        )
        self.register_symbol(sym_hdr)
        self.register_footprint(fp_hdr)
        self.register_device(
            LIB_Device(
                uuid="std-dev-hdr-1x4",
                name="HDR_1x4",
                lcsc_part="C492401",
                mpn="HDR-1x4-2.54",
                manufacturer="Generic",
                classification=LIB_Classification.CONNECTOR,
                symbol_uuid=sym_hdr.uuid,
                footprint_uuid=fp_hdr.uuid,
                pin_map={str(i): str(i) for i in range(1, 5)},
                attributes={"value": "HDR_1x4"},
            )
        )

        # USB_C_16P SMD connector
        sym_usbc = LIB_Symbol(
            uuid="std-sym-usb-c-16p",
            name="SYM_USB_C_16P",
            designator_prefix="J",
            pins=[
                LIB_SymbolPin(
                    pin_number=str(i),
                    pin_name=f"PIN{i}",
                    electrical_type=PinElectricalType.PASSIVE,
                    x=-7.62 if i <= 8 else 7.62,
                    y=((i - 1) % 8) * 2.54,
                )
                for i in range(1, 17)
            ],
        )
        fp_usbc = LIB_Footprint(
            uuid="std-fp-usb-c-16p",
            name="USB_TYPE_C_16P",
            pads=[
                LIB_FootprintPad(
                    pad_number=str(i),
                    shape=PadShape.RECT,
                    pad_type=PadType.SMD,
                    x=-3.75 + (i - 1) * 0.5,
                    y=3.2,
                    width=0.3,
                    height=1.1,
                    layer=1,
                )
                for i in range(1, 17)
            ],
            courtyard=BBox(min_x=-4.8, min_y=-3.5, max_x=4.8, max_y=4.2),
        )
        self.register_symbol(sym_usbc)
        self.register_footprint(fp_usbc)
        self.register_device(
            LIB_Device(
                uuid="std-dev-usb-c-16p",
                name="USB_C_16P",
                lcsc_part="C2765186",
                mpn="TYPE-C-16P",
                manufacturer="Korean Hroparts Elec",
                classification=LIB_Classification.CONNECTOR,
                symbol_uuid=sym_usbc.uuid,
                footprint_uuid=fp_usbc.uuid,
                pin_map={str(i): str(i) for i in range(1, 17)},
                attributes={"value": "USB_C_16P"},
            )
        )

        # Virtual power symbols (exempt from footprint, ERC007, and BOM)
        for slug, net_name in [("vcc-3v3", "VCC_3V3"), ("vcc-5v", "VCC_5V"), ("gnd", "GND")]:
            sym_pwr = LIB_Symbol(
                uuid=f"std-sym-pwr-{slug}",
                name=f"SYM_PWR_{net_name}",
                designator_prefix="PWR",
                pins=[
                    LIB_SymbolPin(
                        pin_number="1",
                        pin_name=net_name,
                        electrical_type=PinElectricalType.PASSIVE,
                        x=0.0,
                        y=0.0,
                        length=0.0,
                        net_override=net_name,
                    )
                ],
            )
            self.register_symbol(sym_pwr)
            self.register_device(
                LIB_Device(
                    uuid=f"std-dev-pwr-{slug}",
                    name=f"PWR_{net_name}",
                    classification=LIB_Classification.POWER,
                    symbol_uuid=sym_pwr.uuid,
                    footprint_uuid=None,
                    is_virtual=True,
                    pin_map={},
                    attributes={"value": net_name},
                )
            )

    def _check_conflict(
        self,
        store: dict[str, Any],
        item_uuid: str,
        item_name: str,
        kind_label: str,
        overwrite: bool,
        *,
        mutate: bool = True,
    ) -> list[str]:
        if item_uuid in store:
            if not overwrite:
                raise ConflictError(
                    f"{kind_label} UUID {item_uuid!r} already registered",
                    details={"uuid": item_uuid, "name": item_name},
                )
        stale_uuids: list[str] = []
        for existing_uuid, existing in list(store.items()):
            if existing.name == item_name and existing_uuid != item_uuid:
                if not overwrite:
                    raise ConflictError(
                        f"{kind_label} name {item_name!r} already registered",
                        details={"uuid": item_uuid, "name": item_name},
                    )
                stale_uuids.append(existing_uuid)
        if mutate:
            for existing_uuid in stale_uuids:
                del store[existing_uuid]
        return stale_uuids

    def register_symbol(self, symbol: LIB_Symbol, overwrite: bool = False) -> LIB_Symbol:
        """Validate and register a schematic symbol."""
        if not isinstance(symbol, LIB_Symbol):
            raise ValidationError("symbol must be a LIB_Symbol instance")
        issues = symbol.validate_symbol()
        if issues:
            raise ValidationError(
                f"Invalid symbol {symbol.name!r}: {'; '.join(issues)}",
                details={"issues": issues},
            )
        stale_uuids = self._check_conflict(
            self._symbols, symbol.uuid, symbol.name, "Symbol", overwrite
        )
        if stale_uuids:
            stale_set = set(stale_uuids)
            for dev_uuid in [
                uid for uid, dev in self._devices.items() if dev.symbol_uuid in stale_set
            ]:
                del self._devices[dev_uuid]
        stored = copy.deepcopy(symbol)
        self._symbols[stored.uuid] = stored
        return stored

    def register_footprint(self, footprint: LIB_Footprint, overwrite: bool = False) -> LIB_Footprint:
        """Validate and register a PCB footprint."""
        if not isinstance(footprint, LIB_Footprint):
            raise ValidationError("footprint must be a LIB_Footprint instance")
        issues = footprint.validate_footprint()
        if issues:
            raise ValidationError(
                f"Invalid footprint {footprint.name!r}: {'; '.join(issues)}",
                details={"issues": issues},
            )
        stale_uuids = self._check_conflict(
            self._footprints, footprint.uuid, footprint.name, "Footprint", overwrite
        )
        if stale_uuids:
            stale_set = set(stale_uuids)
            for dev_uuid in [
                uid for uid, dev in self._devices.items() if dev.footprint_uuid in stale_set
            ]:
                del self._devices[dev_uuid]
        stored = copy.deepcopy(footprint)
        self._footprints[stored.uuid] = stored
        return stored

    def register_simulation_model(
        self,
        model: LIB_SimulationModel,
        overwrite: bool = False,
    ) -> LIB_SimulationModel:
        """Register a SPICE or IBIS simulation model."""
        if not isinstance(model, LIB_SimulationModel):
            raise ValidationError("model must be a LIB_SimulationModel instance")
        stale_uuids = self._check_conflict(
            self._simulation_models,
            model.uuid,
            model.name,
            "SimulationModel",
            overwrite,
        )
        if stale_uuids:
            stale_set = set(stale_uuids)
            for dev in self._devices.values():
                if dev.simulation_model_uuid in stale_set:
                    dev.simulation_model_uuid = None
        stored = copy.deepcopy(model)
        self._simulation_models[stored.uuid] = stored
        return stored

    def _validate_device_against_registry(self, device: LIB_Device) -> list[str]:
        issues: list[str] = []
        symbol = self._symbols.get(device.symbol_uuid)
        if symbol is None:
            issues.append(f"Referenced symbol_uuid {device.symbol_uuid!r} is not registered")
        if device.simulation_model_uuid is not None:
            if device.simulation_model_uuid not in self._simulation_models:
                issues.append(
                    f"Referenced simulation_model_uuid {device.simulation_model_uuid!r} is not registered"
                )
        if not device.is_virtual:
            if not device.footprint_uuid:
                issues.append(f"Non-virtual device {device.name!r} requires footprint_uuid")
                return issues
            footprint = self._footprints.get(device.footprint_uuid)
            if footprint is None:
                issues.append(
                    f"Referenced footprint_uuid {device.footprint_uuid!r} is not registered"
                )
                return issues
            if symbol is not None:
                sym_pin_nums = {pin.pin_number for pin in symbol.pins}
                fp_pad_nums = {pad.pad_number for pad in footprint.pads}
                for pin_num in sorted(sym_pin_nums):
                    if pin_num not in device.pin_map:
                        issues.append(
                            f"pin_map missing mapping for symbol pin {pin_num!r}"
                        )
                for pin_key, pad_val in sorted(device.pin_map.items()):
                    if pin_key not in sym_pin_nums:
                        issues.append(
                            f"pin_map references unknown symbol pin {pin_key!r}"
                        )
                    if pad_val not in fp_pad_nums:
                        issues.append(
                            f"pin_map maps pin {pin_key!r} to unknown footprint pad {pad_val!r}"
                        )
        return issues

    def register_device(self, device: LIB_Device, overwrite: bool = False) -> LIB_Device:
        """Validate symbol/footprint/pin_map bindings and register a device."""
        if not isinstance(device, LIB_Device):
            raise ValidationError("device must be a LIB_Device instance")
        stale_uuids = self._check_conflict(
            self._devices, device.uuid, device.name, "Device", overwrite, mutate=False
        )

        if device.symbol_uuid not in self._symbols:
            raise NotFoundError(
                f"Symbol not registered: {device.symbol_uuid}",
                details={"symbol_uuid": device.symbol_uuid},
            )
        if device.simulation_model_uuid is not None and device.simulation_model_uuid not in self._simulation_models:
            raise NotFoundError(
                f"Simulation model not registered: {device.simulation_model_uuid}",
                details={"simulation_model_uuid": device.simulation_model_uuid},
            )
        if not device.is_virtual:
            if not device.footprint_uuid:
                raise ValidationError(
                    f"Non-virtual device {device.name!r} requires a non-empty footprint_uuid",
                    details={"device": device.name},
                )
            if device.footprint_uuid not in self._footprints:
                raise NotFoundError(
                    f"Footprint not registered: {device.footprint_uuid}",
                    details={"footprint_uuid": device.footprint_uuid},
                )

        issues = self._validate_device_against_registry(device)
        if issues:
            raise ValidationError(
                f"Invalid device mapping for {device.name!r}: {'; '.join(issues)}",
                details={"issues": issues},
            )
        for existing_uuid in stale_uuids:
            del self._devices[existing_uuid]
        stored = copy.deepcopy(device)
        self._devices[stored.uuid] = stored
        return stored

    def _lookup(self, store: dict[str, Any], uuid_or_name: str, label: str) -> Any:
        require_non_empty_str(uuid_or_name, "uuid_or_name")
        if uuid_or_name in store:
            return store[uuid_or_name]
        for item in store.values():
            if item.name == uuid_or_name:
                return item
        raise NotFoundError(
            f"{label} not found: {uuid_or_name}",
            details={"uuid_or_name": uuid_or_name},
        )

    def get_device(self, uuid_or_name: str) -> LIB_Device:
        """Look up a registered device by UUID or name."""
        return self._lookup(self._devices, uuid_or_name, "Device")

    def standard_part_for_value(self, uuid_or_name: str, value: str | None) -> LIB_Device:
        """Resolve a built-in passive value without reusing a mismatched supplier code."""
        device = self.get_device(uuid_or_name)
        if value is None or not device.uuid.startswith("std-dev-") or device.classification not in (
            LIB_Classification.RESISTOR, LIB_Classification.CAPACITOR, LIB_Classification.INDUCTOR,
        ):
            return device

        nominal = require_non_empty_str(value, "value").strip()
        # Preserve SI prefix case (m and M differ), except common resistor notation K.
        if device.classification == LIB_Classification.RESISTOR:
            nominal = nominal.removesuffix("Ω").strip().replace("K", "k")
        if nominal == device.attributes.get("value"):
            return device
        variant_name = f"{device.name} ({nominal})"
        for existing in self._devices.values():
            if existing.name == variant_name:
                return existing

        # Additional package/value combinations in the bundled offline catalog.
        part = {
            ("R_0603", "100"): "C22775",
            ("R_0603", "1k"): "C21190",
            ("R_0603", "4.7k"): "C25900",
            ("C_0805", "10uF"): "C19702",
        }.get((device.name, nominal))
        variant = device.model_copy(deep=True)
        variant.uuid = require_uuid()
        variant.name = variant_name
        variant.attributes["value"] = nominal
        variant.lcsc_part = part
        variant.mpn = None
        return self.register_device(variant)

    def get_symbol(self, uuid_or_name: str) -> LIB_Symbol:
        """Look up a registered symbol by UUID or name."""
        return self._lookup(self._symbols, uuid_or_name, "Symbol")

    def get_footprint(self, uuid_or_name: str) -> LIB_Footprint:
        """Look up a registered footprint by UUID or name."""
        return self._lookup(self._footprints, uuid_or_name, "Footprint")

    def get_simulation_model(self, uuid_or_name: str) -> LIB_SimulationModel:
        """Look up a registered simulation model by UUID or name."""
        return self._lookup(self._simulation_models, uuid_or_name, "SimulationModel")

    def search(
        self,
        query: str = "",
        classification: LIB_Classification | None = None,
        lcsc_part: str | None = None,
        limit: int = 50,
    ) -> list[LIB_Device]:
        """Search registered devices by keyword, classification, and/or LCSC part code."""
        if not isinstance(query, str):
            raise ValidationError("query must be a string")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValidationError(f"limit must be an integer >= 1, got {limit!r}")
        parsed_class: LIB_Classification | None = None
        if classification is not None:
            if isinstance(classification, LIB_Classification):
                parsed_class = classification
            elif isinstance(classification, str):
                try:
                    parsed_class = LIB_Classification(classification.upper())
                except ValueError as exc:
                    raise ValidationError(f"Invalid classification: {classification!r}") from exc
            else:
                raise ValidationError(f"Invalid classification type: {type(classification).__name__}")

        q = query.strip().lower()
        lcsc_q = lcsc_part.strip().lower() if lcsc_part is not None else None
        results: list[LIB_Device] = []
        for dev in self._devices.values():
            if parsed_class is not None and dev.classification != parsed_class:
                continue
            if lcsc_q is not None:
                if not dev.lcsc_part or dev.lcsc_part.lower() != lcsc_q:
                    continue
            if q:
                haystack = " ".join(
                    [
                        dev.name,
                        dev.mpn or "",
                        dev.manufacturer or "",
                        dev.lcsc_part or "",
                        dev.classification.value,
                        " ".join(str(v) for v in dev.attributes.values()),
                    ]
                ).lower()
                if q not in haystack:
                    continue
            results.append(dev)
            if len(results) >= limit:
                break
        return results

    def validate_device_mapping(self, device_uuid: str) -> list[str]:
        """Return validation issues for a registered device's symbol/footprint/pin_map."""
        device = self.get_device(device_uuid)
        return self._validate_device_against_registry(device)

    def remove_device(self, uuid_or_name: str) -> bool:
        """Remove a device by UUID or name; return True if removed or False if absent."""
        require_non_empty_str(uuid_or_name, "uuid_or_name")
        if uuid_or_name in self._devices:
            del self._devices[uuid_or_name]
            return True
        for uid, dev in list(self._devices.items()):
            if dev.name == uuid_or_name:
                del self._devices[uid]
                return True
        return False

    def export_library(self) -> dict[str, Any]:
        """Export all symbols, footprints, simulation models, and devices to a plain dict."""
        return {
            "symbols": [s.model_dump(mode="json") for s in self._symbols.values()],
            "footprints": [f.model_dump(mode="json") for f in self._footprints.values()],
            "simulation_models": [m.model_dump(mode="json") for m in self._simulation_models.values()],
            "devices": [d.model_dump(mode="json") for d in self._devices.values()],
        }

    def import_library(self, data: dict[str, Any], overwrite: bool = False) -> int:
        """Import symbols, footprints, simulation models, and devices from a dictionary."""
        if not isinstance(data, dict):
            raise ValidationError("Library import data must be a dictionary")
        if not data:
            return 0

        imported_count = 0
        try:
            raw_symbols = data.get("symbols", [])
            raw_footprints = data.get("footprints", [])
            raw_models = data.get("simulation_models", [])
            raw_devices = data.get("devices", [])
            if not all(
                isinstance(seq, list)
                for seq in (raw_symbols, raw_footprints, raw_models, raw_devices)
            ):
                raise ValidationError(
                    "Library sections (symbols, footprints, simulation_models, devices) must be lists"
                )

            for item in raw_symbols:
                self.register_symbol(LIB_Symbol.model_validate(item), overwrite=overwrite)
                imported_count += 1
            for item in raw_footprints:
                self.register_footprint(LIB_Footprint.model_validate(item), overwrite=overwrite)
                imported_count += 1
            for item in raw_models:
                self.register_simulation_model(
                    LIB_SimulationModel.model_validate(item),
                    overwrite=overwrite,
                )
                imported_count += 1
            for item in raw_devices:
                self.register_device(LIB_Device.model_validate(item), overwrite=overwrite)
                imported_count += 1
        except PydanticValidationError as exc:
            raise ValidationError(f"Invalid library schema during import: {exc}") from exc

        return imported_count

    def import_lcsc_bundle(
        self,
        bundle: LcscComponentBundle,
        overwrite: bool = False,
    ) -> LIB_Device:
        """Atomically register symbol, optional footprint, and device from an LcscComponentBundle."""
        from jlceda.lib.lcsc_online import LcscComponentBundle

        if not isinstance(bundle, LcscComponentBundle):
            raise ValidationError(
                f"bundle must be an LcscComponentBundle instance, got {type(bundle).__name__}"
            )
        if not isinstance(overwrite, bool):
            raise ValidationError("overwrite must be a boolean")

        prev_symbols = dict(self._symbols)
        prev_footprints = dict(self._footprints)
        prev_devices = dict(self._devices)
        try:
            self.register_symbol(bundle.symbol, overwrite=overwrite)
            if bundle.footprint is not None:
                self.register_footprint(bundle.footprint, overwrite=overwrite)
            return self.register_device(bundle.device, overwrite=overwrite)
        except Exception:
            self._symbols = prev_symbols
            self._footprints = prev_footprints
            self._devices = prev_devices
            raise
