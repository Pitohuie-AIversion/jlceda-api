"""Deterministic offline tests for online LCSC pricing, catalog search, and component/footprint fetching."""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from jlceda import EdaAPI
from jlceda.core.errors import ConflictError, NotFoundError, OnlineFetchError, ValidationError
from jlceda.lib import (
    LIB_Classification,
    LIB_Footprint,
    LIB_LibrariesList,
    LcscComponentBundle,
    LcscOnlineClient,
    LcscPartQuote,
    LcscPriceTier,
    LcscPricingClient,
    LcscSearchHit,
    PadShape,
    PadType,
    PinElectricalType,
    normalize_lcsc_part,
)
from jlceda.lib.lcsc_online import (
    _MAX_HTTP_BYTES,
    HttpResponse,
    parse_easyeda_footprint,
    parse_easyeda_symbol,
)


# ---------------------------------------------------------------------------
# Captured Realistic API Fixture Builders (wmsc.lcsc.com, easyeda.com, pro.lceda.cn)
# ---------------------------------------------------------------------------


def _json_response(payload: dict[str, Any], status: int = 200, headers: dict[str, str] | None = None) -> HttpResponse:
    return HttpResponse(
        status=status,
        headers={"content-type": "application/json", **(headers or {})},
        body=json.dumps(payload).encode("utf-8"),
    )


def _wmsc_fixture(
    code: str,
    *,
    mpn: str = "0603WAF1002T5E",
    brand: str = "UNI-ROYAL",
    desc: str = "10k Ohm ±1% 1/10W 0603 Chip Resistor",
    package: str = "0603",
    stock: int = 4_276_200,
    moq: int = 100,
    split: int = 100,
    reel_qty: int | None = 5000,
    tiers: list[dict[str, Any]] | None = None,
    pdf_url: str = "https://datasheet.lcsc.com/lcsc/example.pdf",
) -> dict[str, Any]:
    if tiers is None:
        tiers = [
            {"ladder": 100, "usdPrice": 0.0021, "currencySymbol": "$"},
            {"ladder": 1000, "usdPrice": 0.0011, "currencySymbol": "$"},
            {"ladder": 5000, "usdPrice": 0.0007, "currencySymbol": "$"},
            {"ladder": 10000, "usdPrice": 0.0006, "currencySymbol": "$"},
        ]
    return {
        "code": 200,
        "msg": None,
        "result": {
            "productCode": code,
            "productModel": mpn,
            "brandNameEn": brand,
            "productNameEn": desc,
            "productIntroEn": desc,
            "encapStandard": package,
            "stockNumber": stock,
            "minBuyNumber": moq,
            "split": split,
            "minPacketNumber": reel_qty,
            "minPacketUnit": "Reel" if reel_qty else None,
            "productPriceList": tiers,
            "pdfUrl": pdf_url,
            "lcscGoodsUrl": f"https://www.lcsc.com/product-detail/{code}.html",
            "parentCatalogName": "Resistors",
            "catalogName": "Chip Resistor - Surface Mount",
            "partClass": "Basic Part",
        },
    }


def _easyeda_0603_fixture(code: str = "C25804", *, include_lcsc_price: float | None = 0.0025) -> dict[str, Any]:
    lcsc_dict: dict[str, Any] = {
        "id": 25804,
        "number": code,
        "step": 100,
        "min": 100,
        "stock": 4276200,
        "url": f"https://www.lcsc.com/product-detail/{code}.html",
    }
    if include_lcsc_price is not None:
        lcsc_dict["price"] = include_lcsc_price

    return {
        "success": True,
        "code": 0,
        "result": {
            "uuid": "sym-uuid-c25804",
            "title": "0603WAF1002T5E",
            "description": "10k Ohm 0603 Resistor",
            "tags": ["Resistor", "0603"],
            "lcsc": lcsc_dict,
            "dataStr": {
                "head": {
                    "docType": "2",
                    "x": 400,
                    "y": 300,
                    "uuid": "sym-uuid-c25804",
                    "c_para": {
                        "pre": "R?",
                        "name": "0603WAF1002T5E",
                        "package": "R0603",
                        "Manufacturer": "UNI-ROYAL",
                        "Manufacturer Part": "0603WAF1002T5E",
                        "Supplier Part": code,
                        "Value": "10k",
                        "JLCPCB Part Class": "Basic Part",
                    },
                },
                "shape": [
                    "P~show~0~1~380~300~0~gge1^^0~0^^M 380 300 h 10^^1~1~0~0~1~0^^1~1~0~0~1~0",
                    "P~show~0~2~420~300~180~gge2^^0~0^^M 420 300 h -10^^1~1~0~0~2~0^^1~1~0~0~2~0",
                    "R~390~295~0~0~20~10~#880000~1~0~none~gge3",
                ],
            },
            "packageDetail": {
                "uuid": "fp-uuid-r0603",
                "title": "R0603",
                "dataStr": {
                    "head": {
                        "docType": "4",
                        "x": 4000,
                        "y": 3000,
                        "uuid": "fp-uuid-r0603",
                        "uuid_3d": "3d-r0603-model",
                        "c_para": {"package": "R0603", "3DModel": "R0603_3D"},
                    },
                    "shape": [
                        # 3.15 * 0.254 = 0.8001mm pad width, 3.54 * 0.254 = 0.8992mm height, +/-3.15*0.254 = +/-0.8001mm
                        "PAD~RECT~3996.85~3000~3.15~3.54~1~~1~0~~0~gge10~~~Y",
                        "PAD~RECT~4003.15~3000~3.15~3.54~1~~2~0~~0~gge11~~~Y",
                        "TRACK~0.6~3~~3994 2996 4006 2996~gge12~0",
                    ],
                },
            },
        },
    }


def _easyeda_soic8_fixture(code: str = "C7950") -> dict[str, Any]:
    pins = []
    pads = []
    for idx in range(1, 5):
        y_sym = 285 + (idx - 1) * 10
        y_pad = 2992.5 + (idx - 1) * 5.0  # 5 * 0.254 = 1.27mm pitch
        elec = "2" if idx == 1 else ("4" if idx == 4 else "1")
        pname = "OUT1" if idx == 1 else ("GND" if idx == 4 else f"IN{idx}")
        pins.append(
            f"P~show~{elec}~{idx}~370~{y_sym}~0~gge{idx}^^0~0^^M 370 {y_sym} h 10^^1~1~0~0~{pname}~0^^1~1~0~0~{idx}~0"
        )
        pads.append(f"PAD~OVAL~3989.37~{y_pad}~5.9~2.36~1~~{idx}~0~~0~gge1{idx}~~~Y")

    for idx in range(5, 9):
        y_sym = 315 - (idx - 5) * 10
        y_pad = 3007.5 - (idx - 5) * 5.0
        elec = "3" if idx in (5, 6) else ("2" if idx == 7 else "4")
        pname = "VCC" if idx == 8 else f"P{idx}"
        pins.append(
            f"P~show~{elec}~{idx}~430~{y_sym}~180~gge{idx}^^0~0^^M 430 {y_sym} h -10^^1~1~0~0~{pname}~0^^1~1~0~0~{idx}~0"
        )
        pads.append(f"PAD~OVAL~4010.63~{y_pad}~5.9~2.36~1~~{idx}~0~~0~gge1{idx}~~~Y")

    return {
        "success": True,
        "code": 0,
        "result": {
            "uuid": "sym-uuid-c7950",
            "title": "LM358DR",
            "description": "Dual Operational Amplifier SOIC-8",
            "tags": ["Operational Amplifier"],
            "lcsc": {"number": code, "price": 0.145, "stock": 245000, "min": 5, "step": 5},
            "dataStr": {
                "head": {
                    "docType": "2",
                    "x": 400,
                    "y": 300,
                    "c_para": {
                        "pre": "U?",
                        "name": "LM358DR",
                        "package": "SOIC-8",
                        "Manufacturer": "Texas Instruments",
                        "Manufacturer Part": "LM358DR",
                        "Value": "LM358DR",
                    },
                },
                "shape": [
                    *pins,
                    "PG~380 280 420 280 420 320 380 320~#880000~1",
                    "E~386~286~1~1~#880000~1",
                    "A~M 395 280 A 5 5 0 0 1 405 280~#880000~1",
                    "T~N~400~275~0~#0000FF~Arial~9pt~~~~0~LM358",
                ],
            },
            "packageDetail": {
                "uuid": "fp-uuid-soic8",
                "title": "SOIC-8",
                "dataStr": {
                    "head": {
                        "docType": "4",
                        "x": 4000,
                        "y": 3000,
                        "uuid_3d": "3d-soic8-uid",
                        "c_para": {"package": "SOIC-8"},
                    },
                    "shape": [
                        *pads,
                        "RECT~3992~2988~16~24~0.6~gge30~3~0",
                        "CIRCLE~3994~2991~1~0.6~3~gge31~0",
                        "ARC~0.6~4~~M 3998 2988 A 2 2 0 0 1 4002 2988~gge32",
                        "TEXT~P~4000~2984~0.6~0~0~3~~4~U1~gge33",
                        "TRACK~0.6~10~~3990 2985 4010 2985~gge34~0",
                    ],
                },
            },
        },
    }


def _easyeda_tht_npth_fixture(code: str = "C2765186") -> dict[str, Any]:
    return {
        "success": True,
        "code": 0,
        "result": {
            "uuid": "sym-uuid-tht",
            "title": "TYPE-C-16P",
            "description": "USB Type-C Connector with THT shield and NPTH alignment holes",
            "tags": ["USB Connector"],
            "dataStr": {
                "head": {
                    "docType": "2",
                    "x": 0,
                    "y": 0,
                    "c_para": {"pre": "J?", "name": "TYPE-C-16P", "package": "USB-C-16P"},
                },
                "shape": [
                    "P~show~0~1~-20~0~0~gge1^^0~0^^M -20 0 h 10^^1~1~0~0~VBUS~0^^1~1~0~0~1~0",
                    "P~show~0~2~-20~10~0~gge2^^0~0^^M -20 10 h 10^^1~1~0~0~GND~0^^1~1~0~0~2~0",
                    "P~show~0~3~-20~20~0~gge3^^0~0^^M -20 20 h 10^^1~1~0~0~SHIELD~0^^1~1~0~0~S1~0",
                ],
            },
            "packageDetail": {
                "uuid": "fp-uuid-tht",
                "title": "USB-C-16P",
                "dataStr": {
                    "head": {"docType": "4", "x": 0, "y": 0, "c_para": {"package": "USB-C-16P"}},
                    "shape": [
                        "PAD~RECT~-5~0~2~4~1~~1~0~~0~gge10~~~Y",
                        "PAD~RECT~5~0~2~4~2~~2~0~~0~gge11~~~Y",
                        # THT plated pad on layer 11 -> 12, holeR = 2.0 => drill = 2 * 2.0 * 0.254 = 1.016mm
                        "PAD~OVAL~15~0~8~10~11~~S1~2.0~~0~gge12~~~Y",
                        # THT plated pad with oversized holeR (5.0 -> 2.54mm >= min(4*0.254=1.016)) -> clamped + warning
                        "PAD~ROUND~25~0~4~4~11~~S2~5.0~~0~gge13~~~Y",
                        # Unplated PAD -> PadType.NPTH
                        "PAD~ELLIPSE~-15~0~4~4~11~~NP1~1.5~~0~gge14~~~N",
                        # Valid HOLE~ -> MH1 NPTH
                        "HOLE~-10~5~1.5~gge15~0",
                        # Zero/negative/invalid HOLE~ -> skipped with warning
                        "HOLE~0~0~0~gge16~0",
                        "HOLE~0~0~-1.2~gge17~0",
                    ],
                },
            },
        },
    }


def _easyeda_duplicate_thermal_fixture(code: str = "C2040") -> dict[str, Any]:
    return {
        "success": True,
        "code": 0,
        "result": {
            "uuid": "sym-uuid-c2040",
            "title": "RP2040",
            "description": "Dual ARM Cortex-M0+ MCU QFN-56",
            "tags": ["MCU", "IC"],
            "dataStr": {
                "head": {
                    "docType": "2",
                    "x": 0,
                    "y": 0,
                    "c_para": {"pre": "U?", "name": "RP2040", "package": "QFN-56"},
                },
                "shape": [
                    "P~show~1~1~-30~0~0~gge1^^0~0^^M -30 0 h 10^^1~1~0~0~IOVDD~0^^1~1~0~0~1~0",
                    "P~show~4~2~-30~10~0~gge2^^0~0^^M -30 10 h 10^^1~1~0~0~GND~0^^1~1~0~0~57~0",
                    "P~show~4~3~-30~20~0~gge3^^0~0^^M -30 20 h 10^^1~1~0~0~GND~0^^1~1~0~0~57~0",
                ],
            },
            "packageDetail": {
                "uuid": "fp-uuid-qfn56",
                "title": "QFN-56_EP",
                "dataStr": {
                    "head": {"docType": "4", "x": 0, "y": 0, "c_para": {"package": "QFN-56_EP"}},
                    "shape": [
                        "PAD~RECT~-10~0~3~1.5~1~~1~0~~0~gge10~~~Y",
                        "PAD~RECT~0~0~5~5~1~~57~0~~0~gge11~~~Y",
                        "PAD~RECT~6~0~5~5~1~~57~0~~0~gge12~~~Y",
                        "PAD~RECT~0~6~5~5~1~~57~0~~0~gge13~~~Y",
                        "PAD~RECT~12~0~2~2~1~~~~0~gge14~~~Y",
                    ],
                },
            },
        },
    }


def _pro_search_fixture() -> dict[str, Any]:
    return {
        "code": 200,
        "msg": None,
        "result": {
            "total": 2,
            "productList": [
                {
                    "code": "C25804",
                    "model": "0603WAF1002T5E",
                    "brandName": "UNI-ROYAL",
                    "name": "10kΩ ±1% 100mW 0603",
                    "standard": "0603",
                    "catalogName": "贴片电阻",
                    "stockNumber": 42762,
                    "splitRatio": 100,
                    "priceList": [{"ladder": 1, "price": "0.015"}],
                    "JLCPCB Part Class": "Basic Part",
                    "pdfFileUrl": "https://atta.szlcsc.com/example.pdf",
                    "hasDevice": True,
                },
                {
                    "code": "BAD_CODE",
                    "model": "IGNORED",
                },
                {
                    "code": "C6186",
                    "model": "AMS1117-3.3",
                    "brandName": "AMS",
                    "name": "3.3V 1A LDO",
                    "standard": "SOT-223",
                    "catalogName": "线性稳压器(LDO)",
                    "stockNumber": 1200,
                    "splitRatio": 5,
                    "priceList": [{"ladder": 1, "price": 0.45}],
                    "JLCPCB Part Class": "Extended Part",
                    "hasDevice": False,
                },
            ],
        },
    }


# ---------------------------------------------------------------------------
# R1 Tests: LcscPricingClient Online Integration, Precedence & Fallbacks
# ---------------------------------------------------------------------------


def test_pricing_zero_arg_offline_determinism() -> None:
    client = LcscPricingClient()
    q = client.lookup_part("C25804")
    assert q is not None
    assert q.source == "offline_catalog"
    assert q.currency == "USD"
    assert q.price_tiers

    rep = client.quote_bom(
        [{"designator": "R1", "quantity": 2, "lcsc_part": "C25804"}],
        boards_qty=5,
    )
    assert rep.online_enabled is False
    assert rep.fallback_used is False
    assert rep.warnings == []
    assert rep.priced_lines == 1


def test_pricing_precedence_custom_fetcher_online_offline() -> None:
    calls: list[str] = []

    def _transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        calls.append(url)
        if "wmsc.lcsc.com" in url:
            return _json_response(_wmsc_fixture("C25804"))
        return _json_response(_easyeda_0603_fixture("C25804"))

    online_client = LcscOnlineClient(transport=_transport, sleep_fn=lambda _: None)

    # 1. custom_quotes > fetcher > online_client > offline_catalog
    c_custom = LcscPricingClient(
        custom_quotes={
            "C25804": {
                "lcsc_part": "C25804",
                "mpn": "CUSTOM-R",
                "stock": 999,
                "price_tiers": [{"min_qty": 1, "unit_price_usd": 0.50}],
            }
        },
        fetcher=lambda code: {
            "lcsc_part": code,
            "mpn": "FETCHER-R",
            "stock": 500,
            "price_tiers": [{"min_qty": 1, "unit_price_usd": 0.25}],
        },
        online=True,
        online_client=online_client,
    )
    q1 = c_custom.lookup_part("C25804")
    assert q1 is not None and q1.source == "custom_catalog" and q1.mpn == "CUSTOM-R"
    assert calls == []

    # 2. fetcher > online_client
    c_fetcher = LcscPricingClient(
        fetcher=lambda code: {
            "lcsc_part": code,
            "mpn": "FETCHER-R",
            "stock": 500,
            "price_tiers": [{"min_qty": 1, "unit_price_usd": 0.25}],
        },
        online=True,
        online_client=online_client,
    )
    q2 = c_fetcher.lookup_part("C25804")
    assert q2 is not None and q2.source == "live_fetcher" and q2.mpn == "FETCHER-R"
    assert calls == []

    # 3. online_client > offline_catalog
    c_online = LcscPricingClient(online=True, online_client=online_client)
    q3 = c_online.lookup_part("C25804")
    assert q3 is not None and q3.source == "lcsc_online"
    assert len(calls) == 1


def test_pricing_wmsc_multi_tier_metadata_and_small_qty_selection() -> None:
    def _transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        payload = _wmsc_fixture(
            "C25804",
            tiers=[
                {"ladder": 0, "usdPrice": 0.99},  # invalid ladder < 1 skipped
                {"ladder": 50, "usdPrice": None, "productPrice": 0.05},  # CNY without '$' skipped
                {"ladder": 100, "usdPrice": 0.0021},
                {"ladder": 500, "usdPrice": None, "productPrice": 0.0015, "currencySymbol": "$"},
                {"ladder": 1000, "usdPrice": 0.0011},
                {"ladder": 2000, "usdPrice": 0.0},  # non-positive skipped
            ],
        )
        return _json_response(payload)

    online_client = LcscOnlineClient(transport=_transport, sleep_fn=lambda _: None)
    client = LcscPricingClient(online=True, online_client=online_client)

    quote = client.lookup_part("C25804")
    assert quote is not None
    assert quote.source == "lcsc_online"
    assert quote.mpn == "0603WAF1002T5E"
    assert quote.manufacturer == "UNI-ROYAL"
    assert quote.package == "0603"
    assert quote.stock == 4_276_200
    assert quote.moq == 100
    assert quote.order_step == 100
    assert quote.reel_qty == 5000
    assert quote.category == "Resistors / Chip Resistor - Surface Mount"
    assert quote.jlcpcb_part_class == "Basic Part"
    assert quote.datasheet_url == "https://datasheet.lcsc.com/lcsc/example.pdf"
    assert [(t.min_qty, t.unit_price_usd) for t in quote.price_tiers] == [
        (100, 0.0021),
        (500, 0.0015),
        (1000, 0.0011),
    ]
    # Order qty < lowest tier (100) still selects lowest tier without crashing
    assert client.unit_price_for_qty(quote, 10) == pytest.approx(0.0021)
    assert client.unit_price_for_qty(quote, 500) == pytest.approx(0.0015)


def test_pricing_easyeda_usd_fallback_when_wmsc_fails_or_null() -> None:
    def _transport_wmsc_null(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        if "wmsc.lcsc.com" in url:
            return _json_response({"code": 200, "msg": None, "result": None})
        return _json_response(_easyeda_0603_fixture("C25804", include_lcsc_price=0.0029))

    client = LcscPricingClient(
        online=True,
        online_client=LcscOnlineClient(transport=_transport_wmsc_null, sleep_fn=lambda _: None),
    )
    q = client.lookup_part("C25804")
    assert q is not None
    assert q.source == "easyeda_online"
    assert q.price_tiers[0].unit_price_usd == pytest.approx(0.0029)

    def _transport_wmsc_500(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        if "wmsc.lcsc.com" in url:
            return HttpResponse(status=500, headers={}, body=b"server error")
        return _json_response(_easyeda_0603_fixture("C25804", include_lcsc_price=0.0033))

    client2 = LcscPricingClient(
        online=True,
        online_client=LcscOnlineClient(
            transport=_transport_wmsc_500,
            max_retries=1,
            sleep_fn=lambda _: None,
        ),
    )
    q2 = client2.lookup_part("C25804")
    assert q2 is not None
    assert q2.source == "easyeda_online"
    assert q2.price_tiers[0].unit_price_usd == pytest.approx(0.0033)


def test_pricing_empty_tiers_fallback_and_strict_online() -> None:
    def _transport_no_tiers(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        if "wmsc.lcsc.com" in url:
            return _json_response(_wmsc_fixture("C25804", mpn="WMSC-NO-TIERS", stock=777, tiers=[]))
        return _json_response(_easyeda_0603_fixture("C25804", include_lcsc_price=0.0))

    # fallback_to_offline=True -> falls back to offline catalog with warning
    client_fb = LcscPricingClient(
        online=True,
        fallback_to_offline=True,
        online_client=LcscOnlineClient(transport=_transport_no_tiers, sleep_fn=lambda _: None),
    )
    rep_fb = client_fb.quote_bom([{"designator": "R1", "quantity": 1, "lcsc_part": "C25804"}], boards_qty=10)
    assert rep_fb.online_enabled is True
    assert rep_fb.fallback_used is True
    assert rep_fb.priced_lines == 1
    assert rep_fb.lines[0].source == "offline_catalog"
    assert any("no price tiers" in w for w in rep_fb.warnings)

    # fallback_to_offline=False -> keeps empty tiers so line is UNPRICED with online metadata
    client_strict = LcscPricingClient(
        online=True,
        fallback_to_offline=False,
        online_client=LcscOnlineClient(transport=_transport_no_tiers, sleep_fn=lambda _: None),
    )
    rep_strict = client_strict.quote_bom(
        [{"designator": "R1", "quantity": 1, "lcsc_part": "C25804"}],
        boards_qty=10,
    )
    assert rep_strict.fallback_used is False
    assert rep_strict.priced_lines == 0
    assert rep_strict.unpriced_lines == 1
    assert rep_strict.lines[0].status == "UNPRICED"
    assert rep_strict.lines[0].mpn == "WMSC-NO-TIERS"
    assert rep_strict.lines[0].stock == 777


def test_pricing_non_caching_of_transient_errors_and_warning_isolation() -> None:
    attempt = 0

    def _flaky_transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        nonlocal attempt
        attempt += 1
        if attempt <= 2:
            raise OnlineFetchError("Temporary DNS failure", code="NETWORK_ERROR")
        if "wmsc.lcsc.com" in url:
            return _json_response(_wmsc_fixture("C25804"))
        return _json_response(_easyeda_0603_fixture("C25804"))

    online = LcscOnlineClient(
        transport=_flaky_transport,
        max_retries=0,
        cache_ttl_seconds=0.0,
        sleep_fn=lambda _: None,
    )
    client = LcscPricingClient(online=True, fallback_to_offline=True, online_client=online)

    # Standalone lookup_part failure MUST NOT leak warnings into subsequent quote_bom
    # attempt 1 (wmsc) + attempt 2 (easyeda) fail -> falls back to offline
    q_standalone = client.lookup_part("C25804")
    assert q_standalone is not None and q_standalone.source == "offline_catalog"

    # Next call succeeds online -> zero warnings leaked from standalone lookup_part!
    rep_clean = client.quote_bom([{"designator": "R1", "quantity": 1, "lcsc_part": "C25804"}], boards_qty=10)
    assert rep_clean.fallback_used is False
    assert rep_clean.warnings == []
    assert rep_clean.lines[0].source == "lcsc_online"

    # Now verify transient OnlineFetchError is NOT cached across quote_bom runs,
    # while duplicate rows in the same quote_bom run produce a single deduplicated warning.
    phase = {"fail": True}

    def _recoverable_transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        if phase["fail"]:
            return HttpResponse(status=503, headers={}, body=b"unavailable")
        if "wmsc.lcsc.com" in url:
            return _json_response(_wmsc_fixture("C25804"))
        return _json_response(_easyeda_0603_fixture("C25804"))

    client2 = LcscPricingClient(
        online=True,
        fallback_to_offline=True,
        online_client=LcscOnlineClient(
            transport=_recoverable_transport,
            max_retries=0,
            cache_ttl_seconds=0.0,
            sleep_fn=lambda _: None,
        ),
    )
    rows_dup = [
        {"designator": "R1", "quantity": 1, "lcsc_part": "C25804"},
        {"designator": "R2", "quantity": 1, "lcsc_part": "C25804"},
    ]
    rep_fail = client2.quote_bom(rows_dup, boards_qty=10)
    assert rep_fail.fallback_used is True
    assert len(rep_fail.warnings) == 1
    assert all(line.source == "offline_catalog" for line in rep_fail.lines)

    phase["fail"] = False
    rep_recovered = client2.quote_bom(rows_dup, boards_qty=10)
    assert rep_recovered.fallback_used is False
    assert rep_recovered.warnings == []
    assert all(line.source == "lcsc_online" for line in rep_recovered.lines)


def test_pricing_strict_online_raises_on_network_error() -> None:
    def _fail_transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        raise OnlineFetchError("Timed out", code="NETWORK_TIMEOUT")

    client = LcscPricingClient(
        online=True,
        fallback_to_offline=False,
        online_client=LcscOnlineClient(transport=_fail_transport, max_retries=0, sleep_fn=lambda _: None),
    )
    with pytest.raises(OnlineFetchError) as exc_info:
        client.quote_bom([{"designator": "R1", "quantity": 1, "lcsc_part": "C25804"}], boards_qty=10)
    assert exc_info.value.code == "NETWORK_TIMEOUT"


# ---------------------------------------------------------------------------
# R2 Core Tests: Validation, HTTP Retries/Errors, Parsing, Namespacing & Import
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("C25804", "C25804"),
        ("c25804", "C25804"),
        ("  c6186 \t", "C6186"),
        ("C1", "C1"),
        ("C123456789012", "C123456789012"),
    ],
)
def test_normalize_lcsc_part_valid(raw: str, expected: str) -> None:
    assert normalize_lcsc_part(raw) == expected


@pytest.mark.parametrize(
    "bad_input",
    ["", "   ", "12345", "C", "C12ABC", "../C25804", "C1234567890123", "C-25804", 12345, None],
)
def test_normalize_lcsc_part_invalid(bad_input: Any) -> None:
    with pytest.raises(ValidationError) as exc_info:
        normalize_lcsc_part(bad_input)
    assert exc_info.value.code == "INVALID_LCSC_PART"


def test_search_argument_validation_and_response_parsing() -> None:
    captured_bodies: list[dict[str, list[str]]] = []

    def _transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        assert method == "POST"
        assert "pro.lceda.cn" in url
        parsed = urllib.parse.parse_qs((body or b"").decode("utf-8"))
        captured_bodies.append(parsed)
        return _json_response(_pro_search_fixture())

    client = LcscOnlineClient(transport=_transport, sleep_fn=lambda _: None)

    for bad_kw in ("", "   "):
        with pytest.raises(ValidationError):
            client.search(bad_kw)
    for bad_page in (0, -1, True, "1"):
        with pytest.raises(ValidationError):
            client.search("10k", page=bad_page)  # type: ignore[arg-type]
    for bad_limit in (0, -5, 101, True, "20"):
        with pytest.raises(ValidationError):
            client.search("10k", limit=bad_limit)  # type: ignore[arg-type]

    hits = client.search("10k 0603", page=2, limit=15)
    assert len(hits) == 2
    assert all(isinstance(h, LcscSearchHit) for h in hits)
    assert hits[0].lcsc_part == "C25804"
    assert hits[0].stock == 42762 * 100
    assert hits[0].price_cny == pytest.approx(0.015)
    assert hits[0].has_device is True
    assert hits[1].lcsc_part == "C6186"
    assert hits[1].stock == 1200 * 5
    assert captured_bodies[0] == {"keyword": ["10k 0603"], "currPage": ["2"], "pageSize": ["15"]}


def test_http_429_retry_after_numeric_and_http_date_fallback() -> None:
    sleeps: list[float] = []
    calls = 0

    def _transport_numeric(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            return HttpResponse(status=429, headers={"Retry-After": "1.5"}, body=b"rate limited")
        return _json_response(_wmsc_fixture("C25804"))

    client = LcscOnlineClient(
        transport=_transport_numeric,
        max_retries=2,
        backoff_base_s=0.3,
        max_retry_delay_s=5.0,
        sleep_fn=sleeps.append,
    )
    q = client.fetch_quote("C25804")
    assert q.lcsc_part == "C25804"
    assert sleeps == [1.5]

    # HTTP-date Retry-After falls back cleanly to exponential backoff and raises RATE_LIMITED when exhausted
    sleeps_date: list[float] = []

    def _transport_http_date(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        return HttpResponse(
            status=429,
            headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"},
            body=b"too many requests",
        )

    client_exhaust = LcscOnlineClient(
        transport=_transport_http_date,
        max_retries=2,
        backoff_base_s=0.25,
        max_retry_delay_s=5.0,
        sleep_fn=sleeps_date.append,
    )
    with pytest.raises(OnlineFetchError) as exc_info:
        client_exhaust.fetch_component("C25804")
    assert exc_info.value.code == "RATE_LIMITED"
    assert exc_info.value.details["status"] == 429
    assert sleeps_date == [0.25, 0.5]

    # fetch_quote tries wmsc.lcsc.com first then falls back to easyeda.com (SPEC §5.4),
    # so exhausting 429 on both endpoints runs [0.25, 0.5] per host -> [0.25, 0.5, 0.25, 0.5]
    sleeps_quote: list[float] = []
    client_quote_exhaust = LcscOnlineClient(
        transport=_transport_http_date,
        max_retries=2,
        backoff_base_s=0.25,
        max_retry_delay_s=5.0,
        sleep_fn=sleeps_quote.append,
    )
    with pytest.raises(OnlineFetchError) as exc_quote:
        client_quote_exhaust.fetch_quote("C25804")
    assert exc_quote.value.code == "RATE_LIMITED"
    assert sleeps_quote == [0.25, 0.5, 0.25, 0.5]


def test_http_5xx_retries_404_not_found_timeout_and_malformed() -> None:
    # 1. HTTP 5xx retries -> HTTP_ERROR
    sleeps_5xx: list[float] = []
    client_502 = LcscOnlineClient(
        transport=lambda *_: HttpResponse(status=502, headers={}, body=b"bad gateway"),
        max_retries=2,
        backoff_base_s=0.1,
        sleep_fn=sleeps_5xx.append,
    )
    with pytest.raises(OnlineFetchError) as err_502:
        client_502.fetch_component("C25804")
    assert err_502.value.code == "HTTP_ERROR"
    assert err_502.value.details["status"] == 502
    assert len(sleeps_5xx) == 2

    # 2. HTTP 404 -> NotFoundError without retrying
    call_count_404 = 0

    def _t_404(*_: Any) -> HttpResponse:
        nonlocal call_count_404
        call_count_404 += 1
        return HttpResponse(status=404, headers={}, body=b"not found")

    client_404 = LcscOnlineClient(transport=_t_404, max_retries=2, sleep_fn=lambda _: None)
    with pytest.raises(NotFoundError) as err_404:
        client_404.fetch_component("C999999")
    assert err_404.value.code == "NOT_FOUND"
    assert call_count_404 == 1

    # 3. Missing packageDetail -> FOOTPRINT_NOT_FOUND
    no_pkg_payload = _easyeda_0603_fixture("C25804")
    no_pkg_payload["result"]["packageDetail"] = None
    client_no_fp = LcscOnlineClient(
        transport=lambda *_: _json_response(no_pkg_payload),
        sleep_fn=lambda _: None,
    )
    with pytest.raises(NotFoundError) as err_fp:
        client_no_fp.fetch_footprint("C25804")
    assert err_fp.value.code == "FOOTPRINT_NOT_FOUND"

    # 4. Timeout -> retries then NETWORK_TIMEOUT
    timeout_calls = 0

    def _t_timeout(*_: Any) -> HttpResponse:
        nonlocal timeout_calls
        timeout_calls += 1
        raise OnlineFetchError("Timed out", code="NETWORK_TIMEOUT")

    client_to = LcscOnlineClient(transport=_t_timeout, max_retries=1, sleep_fn=lambda _: None)
    with pytest.raises(OnlineFetchError) as err_to:
        client_to.fetch_component("C25804")
    assert err_to.value.code == "NETWORK_TIMEOUT"
    assert timeout_calls == 2

    # 5. Malformed JSON -> MALFORMED_PAYLOAD
    client_bad_json = LcscOnlineClient(
        transport=lambda *_: HttpResponse(status=200, headers={}, body=b"{not-json"),
        sleep_fn=lambda _: None,
    )
    with pytest.raises(OnlineFetchError) as err_json:
        client_bad_json.fetch_component("C25804")
    assert err_json.value.code == "MALFORMED_PAYLOAD"

    # 6. Oversized (>16 MiB) stream check via _read_bounded_stream
    from jlceda.lib.lcsc_online import _read_bounded_stream

    class _HugeStream:
        def read(self, n: int = -1) -> bytes:
            return b"x" * (_MAX_HTTP_BYTES + 1)

    with pytest.raises(OnlineFetchError) as err_big:
        _read_bounded_stream(_HugeStream(), "https://easyeda.com/big")
    assert err_big.value.code == "MALFORMED_PAYLOAD"


def test_geometry_parsing_smd_soic8_tht_npth_and_thermal_pad_arrays() -> None:
    # 1. SMD 2-pin 0603 coordinate & unit conversion
    f_0603 = _easyeda_0603_fixture("C25804")["result"]
    sym_0603 = parse_easyeda_symbol(f_0603["dataStr"], lcsc_part="C25804", title="0603WAF1002T5E")
    fp_0603 = parse_easyeda_footprint(f_0603["packageDetail"]["dataStr"], lcsc_part="C25804", title="R0603")
    assert sym_0603.designator_prefix == "R"
    assert len(sym_0603.pins) == 2
    assert sym_0603.pins[0].x == pytest.approx(-5.08)  # (380 - 400) * 0.254
    assert sym_0603.pins[0].electrical_type == PinElectricalType.PASSIVE
    assert len(fp_0603.pads) == 2
    assert fp_0603.pads[0].pad_type == PadType.SMD
    assert fp_0603.pads[0].x == pytest.approx(-0.8001, abs=1e-3)
    assert fp_0603.pads[0].width == pytest.approx(0.8001, abs=1e-3)
    assert fp_0603.step_model == "3d-r0603-model"

    # 2. SOIC-8 multi-pin IC + silkscreen + courtyard
    f_soic = _easyeda_soic8_fixture("C7950")["result"]
    sym_soic = parse_easyeda_symbol(f_soic["dataStr"], lcsc_part="C7950", title="LM358DR")
    fp_soic = parse_easyeda_footprint(f_soic["packageDetail"]["dataStr"], lcsc_part="C7950", title="SOIC-8")
    assert len(sym_soic.pins) == 8
    assert sym_soic.pins[0].electrical_type == PinElectricalType.OUTPUT
    assert sym_soic.pins[3].electrical_type == PinElectricalType.POWER_IN
    assert len(fp_soic.pads) == 8
    assert all(p.shape == PadShape.OVAL and p.pad_type == PadType.SMD for p in fp_soic.pads)
    assert len(fp_soic.silkscreen) == 4  # RECT, CIRCLE, ARC, TEXT (layer 10 TRACK ignored)
    assert fp_soic.courtyard is not None
    assert fp_soic.step_model == "3d-soic8-uid"

    # 3. THT + NPTH + HOLE radius<=0 skip+warning + drill clamp warning
    tht_warnings: list[str] = []
    f_tht = _easyeda_tht_npth_fixture("C2765186")["result"]
    fp_tht = parse_easyeda_footprint(
        f_tht["packageDetail"]["dataStr"],
        lcsc_part="C2765186",
        title="USB-C-16P",
        warnings=tht_warnings,
    )
    by_pad = {p.pad_number: p for p in fp_tht.pads}
    assert by_pad["1"].layer == 1
    assert by_pad["2"].layer == 2
    assert by_pad["S1"].pad_type == PadType.THT
    assert by_pad["S1"].layer == 12
    assert by_pad["S1"].drill_diameter == pytest.approx(1.016, abs=1e-3)
    assert by_pad["S2"].pad_type == PadType.THT
    assert by_pad["S2"].drill_diameter < min(by_pad["S2"].width, by_pad["S2"].height)
    assert by_pad["NP1"].pad_type == PadType.NPTH
    assert by_pad["MH1"].pad_type == PadType.NPTH
    assert "MH2" not in by_pad  # zero and negative radius HOLE~ skipped
    assert any("Skipped HOLE" in w for w in tht_warnings)
    assert any("clamped" in w for w in tht_warnings)
    assert fp_tht.validate_footprint() == []

    # 4. Duplicate thermal pad array & duplicate symbol pins disambiguation
    dup_warnings: list[str] = []
    f_dup = _easyeda_duplicate_thermal_fixture("C2040")["result"]
    sym_dup = parse_easyeda_symbol(
        f_dup["dataStr"], lcsc_part="C2040", title="RP2040", warnings=dup_warnings
    )
    fp_dup = parse_easyeda_footprint(
        f_dup["packageDetail"]["dataStr"], lcsc_part="C2040", title="QFN-56_EP", warnings=dup_warnings
    )
    assert [p.pin_number for p in sym_dup.pins] == ["1", "57", "57__2"]
    assert [p.pad_number for p in fp_dup.pads] == ["1", "57", "57__2", "57__3", "M1"]
    assert sym_dup.validate_symbol() == []
    assert fp_dup.validate_footprint() == []
    assert any("Duplicate symbol pin number" in w for w in dup_warnings)
    assert any("Duplicate footprint pad number" in w for w in dup_warnings)


def test_is_virtual_strict_gating_and_pin_map_resolution() -> None:
    # 1. Physical 2-pin diode with A/K pins & footprint -> is_virtual=False, pin_map={"A":"1","K":"2"}
    diode_payload = _easyeda_0603_fixture("C81598")
    diode_payload["result"]["title"] = "1N5819WS"
    diode_payload["result"]["dataStr"]["head"]["c_para"]["pre"] = "D?"
    diode_payload["result"]["dataStr"]["shape"] = [
        "P~show~0~1~380~300~0~gge1^^0~0^^M 380 300 h 10^^1~1~0~0~A~0^^1~1~0~0~A~0",
        "P~show~0~2~420~300~180~gge2^^0~0^^M 420 300 h -10^^1~1~0~0~K~0^^1~1~0~0~K~0",
    ]
    # Add an extra mechanical pad on footprint to verify extra-pad physical parts stay is_virtual=False
    diode_payload["result"]["packageDetail"]["dataStr"]["shape"].append(
        "PAD~RECT~4000~3010~2~2~1~~~~0~gge12~~~Y"
    )

    # 2. Genuinely virtual part (Convert to PCB = no) -> is_virtual=True
    virtual_payload = _easyeda_0603_fixture("C999001")
    virtual_payload["result"]["dataStr"]["head"]["c_para"]["Convert to PCB"] = "no"

    def _transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        if "C81598" in url:
            return _json_response(diode_payload)
        return _json_response(virtual_payload)

    client = LcscOnlineClient(transport=_transport, sleep_fn=lambda _: None)
    b_diode = client.fetch_component("C81598", include_pricing=False)
    assert b_diode.device.is_virtual is False
    assert b_diode.device.pin_map == {"A": "1", "K": "2"}
    assert b_diode.footprint is not None

    b_virt = client.fetch_component("C999001", include_pricing=False)
    assert b_virt.device.is_virtual is True
    assert b_virt.device.footprint_uuid is None
    assert b_virt.device.pin_map == {}


def test_collision_safe_namespacing_and_atomic_import_rollback() -> None:
    def _build_bundle_for(code: str, title: str, fp_title: str, pins_count: int = 3) -> dict[str, Any]:
        base = _easyeda_soic8_fixture(code)
        base["result"]["title"] = title
        base["result"]["dataStr"]["head"]["c_para"]["name"] = title
        base["result"]["dataStr"]["head"]["c_para"]["Manufacturer Part"] = title
        base["result"]["packageDetail"]["title"] = fp_title
        base["result"]["packageDetail"]["dataStr"]["head"]["c_para"]["package"] = fp_title
        if pins_count == 3:
            base["result"]["dataStr"]["shape"] = [
                "P~show~4~1~370~300~0~g1^^0~0^^M 370 300 h 10^^1~1~0~0~GND~0^^1~1~0~0~1~0",
                "P~show~2~2~430~300~180~g2^^0~0^^M 430 300 h -10^^1~1~0~0~VOUT~0^^1~1~0~0~2~0",
                "P~show~4~3~370~310~0~g3^^0~0^^M 370 310 h 10^^1~1~0~0~VIN~0^^1~1~0~0~3~0",
            ]
            base["result"]["packageDetail"]["dataStr"]["shape"] = [
                "PAD~RECT~3990~3000~4~4~1~~1~0~~0~p1~~~Y",
                "PAD~RECT~4000~3000~4~4~1~~2~0~~0~p2~~~Y",
                "PAD~RECT~4010~3000~4~4~1~~3~0~~0~p3~~~Y",
            ]
        return base

    fixtures = {
        "C6186": _build_bundle_for("C6186", "AMS1117-3.3", "SOT-23", pins_count=3),
        "C7950": _build_bundle_for("C7950", "LM358", "SOIC-8", pins_count=8),
    }

    def _transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        for code, payload in fixtures.items():
            if code in url:
                return _json_response(payload)
        return HttpResponse(status=404, headers={}, body=b"{}")

    client = LcscOnlineClient(transport=_transport, sleep_fn=lambda _: None)
    reg = LIB_LibrariesList(include_standard_parts=True)

    # Built-in assets exist before online import
    builtin_ldo = reg.get_device("AMS1117-3.3")
    builtin_soic8 = reg.get_footprint("SOIC-8")
    builtin_sot23 = reg.get_footprint("SOT-23")

    bundle_ldo = client.fetch_component("C6186", include_pricing=False)
    bundle_opamp = client.fetch_component("C7950", include_pricing=False)
    assert bundle_ldo.device.name == "AMS1117-3.3_C6186"
    assert bundle_ldo.footprint is not None and bundle_ldo.footprint.name == "SOT-23_C6186"
    assert bundle_opamp.footprint is not None and bundle_opamp.footprint.name == "SOIC-8_C7950"

    # Importing with overwrite=True must NOT collide with or erase built-ins
    dev_ldo = reg.import_lcsc_bundle(bundle_ldo, overwrite=True)
    dev_opamp = reg.import_lcsc_bundle(bundle_opamp, overwrite=True)
    assert reg.get_device("AMS1117-3.3").uuid == builtin_ldo.uuid
    assert reg.get_footprint("SOIC-8").uuid == builtin_soic8.uuid
    assert reg.get_footprint("SOT-23").uuid == builtin_sot23.uuid
    assert reg.get_device(dev_ldo.name).uuid == dev_ldo.uuid
    assert reg.get_device(dev_opamp.name).uuid == dev_opamp.uuid

    # Duplicate import without overwrite raises ConflictError
    with pytest.raises(ConflictError):
        reg.import_lcsc_bundle(bundle_ldo, overwrite=False)

    # Atomic rollback: if device registration fails after symbol/footprint registration,
    # registry must remain completely unchanged.
    bundle_bad = bundle_ldo.model_copy(deep=True)
    bundle_bad.symbol.uuid = "rollback-sym-uid"
    bundle_bad.symbol.name = "SYM_ROLLBACK_TEST"
    assert bundle_bad.footprint is not None
    bundle_bad.footprint.uuid = "rollback-fp-uid"
    bundle_bad.footprint.name = "FP_ROLLBACK_TEST"
    bundle_bad.device.uuid = "rollback-dev-uid"
    bundle_bad.device.name = "DEV_ROLLBACK_TEST"
    bundle_bad.device.pin_map = {"1": "NONEXISTENT_PAD"}

    before_export = reg.export_library()
    with pytest.raises(ValidationError):
        reg.import_lcsc_bundle(bundle_bad, overwrite=False)
    after_export = reg.export_library()
    assert after_export == before_export


def test_online_client_ttl_cache() -> None:
    calls = 0

    def _transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        nonlocal calls
        calls += 1
        return _json_response(_wmsc_fixture("C25804"))

    cached_client = LcscOnlineClient(transport=_transport, cache_ttl_seconds=60.0, sleep_fn=lambda _: None)
    q1 = cached_client.fetch_quote("C25804")
    q2 = cached_client.fetch_quote("c25804")
    assert q1 == q2
    assert calls == 1

    uncached_client = LcscOnlineClient(transport=_transport, cache_ttl_seconds=0.0, sleep_fn=lambda _: None)
    uncached_client.fetch_quote("C25804")
    uncached_client.fetch_quote("C25804")
    assert calls == 3


# ---------------------------------------------------------------------------
# Phase B (Milestone 2): EdaAPI, CLI & MCP End-to-End Tests
# ---------------------------------------------------------------------------


def _build_multi_part_transport(
    *,
    fail_wmsc: bool = False,
) -> tuple[Callable[[str, str, Mapping[str, str], bytes | None, float], HttpResponse], list[str]]:
    seen_urls: list[str] = []

    diode_payload = _easyeda_0603_fixture("C81598", include_lcsc_price=0.025)
    diode_payload["result"]["title"] = "1N5819WS"
    diode_payload["result"]["tags"] = ["Schottky Diode"]
    diode_payload["result"]["dataStr"]["head"]["c_para"].update(
        {
            "pre": "D?",
            "name": "1N5819WS",
            "Manufacturer Part": "1N5819WS",
            "Value": "1N5819WS",
            "package": "SOD-123",
        }
    )
    diode_payload["result"]["dataStr"]["shape"] = [
        "P~show~0~1~380~300~0~gge1^^0~0^^M 380 300 h 10^^1~1~0~0~A~0^^1~1~0~0~A~0",
        "P~show~0~2~420~300~180~gge2^^0~0^^M 420 300 h -10^^1~1~0~0~K~0^^1~1~0~0~K~0",
    ]
    diode_payload["result"]["packageDetail"]["title"] = "SOD-123"
    diode_payload["result"]["packageDetail"]["dataStr"]["shape"].append(
        "PAD~RECT~4000~3010~2~2~1~~~~0~gge12~~~Y"
    )

    ldo_payload = _easyeda_soic8_fixture("C6186")
    ldo_payload["result"]["title"] = "AMS1117-3.3"
    ldo_payload["result"]["tags"] = ["Voltage Regulator", "LDO"]
    ldo_payload["result"]["lcsc"] = {
        "number": "C6186",
        "price": 0.088,
        "stock": 320000,
        "min": 5,
        "step": 5,
    }
    ldo_payload["result"]["dataStr"]["head"]["c_para"].update(
        {
            "pre": "U?",
            "name": "AMS1117-3.3",
            "Manufacturer Part": "AMS1117-3.3",
            "Value": "AMS1117-3.3",
            "package": "SOT-223",
        }
    )
    ldo_payload["result"]["dataStr"]["shape"] = [
        "P~show~4~1~380~310~0~g1^^0~0^^M 380 310 h 10^^1~1~0~0~GND~0^^1~1~0~0~1~0",
        "P~show~2~2~420~300~180~g2^^0~0^^M 420 300 h -10^^1~1~0~0~VOUT~0^^1~1~0~0~2~0",
        "P~show~4~3~380~290~0~g3^^0~0^^M 380 290 h 10^^1~1~0~0~VIN~0^^1~1~0~0~3~0",
    ]
    ldo_payload["result"]["packageDetail"]["title"] = "SOT-223"
    ldo_payload["result"]["packageDetail"]["dataStr"]["shape"] = [
        "PAD~RECT~3990~3000~4~4~1~~1~0~~0~p1~~~Y",
        "PAD~RECT~4000~3000~4~4~1~~2~0~~0~p2~~~Y",
        "PAD~RECT~4010~3000~4~4~1~~3~0~~0~p3~~~Y",
    ]

    ee_map = {
        "C25804": _easyeda_0603_fixture("C25804", include_lcsc_price=0.0025),
        "C7950": _easyeda_soic8_fixture("C7950"),
        "C81598": diode_payload,
        "C6186": ldo_payload,
    }
    wmsc_map = {
        "C25804": _wmsc_fixture(
            "C25804",
            tiers=[{"ladder": 1, "usdPrice": 0.0031}, {"ladder": 100, "usdPrice": 0.0019}],
        ),
        "C15849": _wmsc_fixture(
            "C15849",
            mpn="CL10B104KB8NNNC",
            brand="Samsung Electro-Mechanics",
            package="0603",
            stock=2400000,
            moq=10,
            tiers=[{"ladder": 10, "usdPrice": 0.0041}, {"ladder": 100, "usdPrice": 0.0027}],
        ),
        "C6186": _wmsc_fixture(
            "C6186",
            mpn="AMS1117-3.3",
            brand="AMS",
            package="SOT-223",
            stock=320000,
            moq=5,
            tiers=[{"ladder": 5, "usdPrice": 0.082}],
        ),
        "C81598": _wmsc_fixture(
            "C81598",
            mpn="1N5819WS",
            brand="CJ",
            package="SOD-123",
            stock=410000,
            moq=10,
            tiers=[{"ladder": 10, "usdPrice": 0.022}],
        ),
        "C7950": _wmsc_fixture(
            "C7950",
            mpn="LM358DR",
            brand="TI",
            package="SOIC-8",
            stock=245000,
            moq=5,
            tiers=[{"ladder": 5, "usdPrice": 0.14}],
        ),
    }

    def _transport(
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> HttpResponse:
        seen_urls.append(url)
        if "pro.lceda.cn" in url:
            return _json_response(_pro_search_fixture())
        if "wmsc.lcsc.com" in url:
            if fail_wmsc:
                return HttpResponse(status=503, headers={}, body=b"unavailable")
            for code, payload in wmsc_map.items():
                if f"productCode={code}" in url:
                    return _json_response(payload)
            return _json_response({"code": 200, "msg": None, "result": None})
        if "easyeda.com" in url:
            for code, payload in ee_map.items():
                if f"/products/{code}/" in url:
                    return _json_response(payload)
            return HttpResponse(status=404, headers={}, body=b"{}")
        return HttpResponse(status=404, headers={}, body=b"{}")

    return _transport, seen_urls


def test_eda_api_lcsc_online_import_sync_erc_drc_and_bom(tmp_path: Path) -> None:
    from jlceda._project_io import extract_project_bom_rows
    from jlceda.pcb.autoroute import auto_place_components, auto_route_board
    from jlceda.pcb.drc import PCB_DRC
    from jlceda.sch.erc import SCH_DRC
    from jlceda.sch.manufacture import SCH_ManufactureData

    transport, seen_urls = _build_multi_part_transport()
    online_client = LcscOnlineClient(transport=transport, sleep_fn=lambda _: None)
    api = EdaAPI(workspace_root=tmp_path)

    imported_events: list[dict[str, Any]] = []
    api.sys_MessageBus.subscribe("lib.lcsc.imported", lambda msg: imported_events.append(msg.payload))

    hits = api.search_lcsc_online("10k", page=1, limit=5, online_client=online_client)
    assert len(hits) == 2

    part_soic = api.fetch_lcsc_part("C7950", include_pricing=True, online_client=online_client)
    assert part_soic.device.name == "LM358DR_C7950"

    fp_soic = api.fetch_lcsc_footprint("C7950", online_client=online_client)
    assert fp_soic.name == "SOIC-8_C7950"

    bundle_r = api.import_lcsc_part("C25804", online_client=online_client)
    bundle_d = api.import_lcsc_part("C81598", online_client=online_client)
    bundle_u = api.import_lcsc_part("C6186", online_client=online_client)

    assert len(imported_events) == 3
    assert imported_events[1]["lcsc_part"] == "C81598"
    assert imported_events[1]["device_name"] == bundle_d.device.name

    # Physical A/K + extra-pad diode must remain non-virtual
    assert bundle_d.device.is_virtual is False
    assert bundle_d.device.pin_map == {"A": "1", "K": "2"}

    api.dmt_Project.create_project("OnlineImportedBoard")
    sch = api.dmt_Project.create_schematic("Main")
    brd = api.dmt_Project.create_board("MainPCB", schematic_uuid=sch.uuid)
    sch_doc = api.bind_schematic(sch.pages[0].uuid)
    pcb_doc = api.bind_board(brd.uuid)
    pcb_doc.set_board_outline([(0.0, 0.0), (50.0, 0.0), (50.0, 40.0), (0.0, 40.0)], auto_close=True)

    u1 = sch_doc.place_device(bundle_u.device, bundle_u.symbol, "U1", x=20.32, y=20.32)
    d1 = sch_doc.place_device(bundle_d.device, bundle_d.symbol, "D1", x=60.96, y=20.32)
    r1 = sch_doc.place_device(bundle_r.device, bundle_r.symbol, "R1", x=101.6, y=20.32)

    for comp, pin_num, net in [
        (u1, "3", "VIN"),
        (u1, "2", "VOUT"),
        (u1, "1", "GND"),
        (d1, "A", "VIN"),
        (d1, "K", "VOUT"),
        (r1, "1", "VOUT"),
        (r1, "2", "GND"),
    ]:
        p = comp.world_pin_position(pin_num)
        end = (round(p.x - 5.08, 4), p.y)
        sch_doc.create_wire([p, end], net_name=net)
        sch_doc.create_net_flag(net, end[0], end[1], flag_type="GND" if net == "GND" else "POWER")

    eco = api.sync_schematic_to_pcb(auto_place_missing=True)
    assert set(eco["added"]) == {"U1", "D1", "R1"}
    pcb_comps = {c.designator: c for c in pcb_doc.list_primitives("component")}
    assert set(pcb_comps) == {"U1", "D1", "R1"}

    erc_rep = SCH_DRC().check(sch_doc, lib_registry=api.lib_LibrariesList)
    assert erc_rep.passed is True, erc_rep.violations
    auto_place_components(pcb_doc)
    route_rep = auto_route_board(pcb_doc)
    assert route_rep.remaining_airwires == 0
    drc_rep = PCB_DRC().check(pcb_doc)
    assert drc_rep.passed is True, drc_rep.violations

    sch_bom = SCH_ManufactureData().extract_bom(sch_doc, lib_registry=api.lib_LibrariesList)
    assert any(row["designator"] == "D1" and row["lcsc_part"] == "C81598" for row in sch_bom)
    proj_bom = extract_project_bom_rows([sch_doc], [pcb_doc], api.lib_LibrariesList)
    assert {r["lcsc_part"] for r in proj_bom} == {"C6186", "C81598", "C25804"}
    assert len(seen_urls) > 0


def test_cli_lcsc_online_commands_and_quote_bom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    import jlceda.lib.lcsc_online as lcsc_online_mod
    from jlceda.cli import app
    from jlceda.dmt.native import ArchiveFormat, convert_project, detect_archive_format
    from tests.test_pcb_panel_step_bom import _create_project_archive

    runner = CliRunner()
    transport, seen_urls = _build_multi_part_transport()
    monkeypatch.setattr(lcsc_online_mod, "default_http_request", transport)

    sdk_epro = _create_project_archive(tmp_path, "cli_sdk.epro")
    native_v2_epro = tmp_path / "cli_v2.epro"
    convert_project(sdk_epro, native_v2_epro, target_format="epro")
    assert detect_archive_format(native_v2_epro) == ArchiveFormat.NATIVE_EPRO_V2

    readonly_eprj2 = tmp_path / "readonly.eprj2"
    readonly_eprj2.write_bytes(native_v2_epro.read_bytes())

    # 1. quote-bom --online (default) vs --offline
    online_csv = tmp_path / "online_quote.csv"
    res_q_on = runner.invoke(
        app,
        ["quote-bom", str(sdk_epro), "--qty", "20", "--out", str(online_csv), "--json"],
    )
    assert res_q_on.exit_code == 0, res_q_on.output
    q_on_data = json.loads(res_q_on.stdout)
    assert q_on_data["online_enabled"] is True
    assert q_on_data["fallback_used"] is False
    assert any(ln["source"] == "lcsc_online" for ln in q_on_data["lines"])
    assert online_csv.is_file()

    calls_before_offline = len(seen_urls)
    res_q_off = runner.invoke(
        app,
        ["quote-bom", str(sdk_epro), "--offline", "--json"],
    )
    assert res_q_off.exit_code == 0, res_q_off.output
    q_off_data = json.loads(res_q_off.stdout)
    assert q_off_data["online_enabled"] is False
    assert all(ln["source"] == "offline_catalog" for ln in q_off_data["lines"])
    assert len(seen_urls) == calls_before_offline

    # 2. quote-bom --strict-online fails when online pricing errors
    def _down_transport(*_: Any) -> HttpResponse:
        raise OnlineFetchError("Down", code="NETWORK_ERROR")

    monkeypatch.setattr(lcsc_online_mod, "default_http_request", _down_transport)
    res_q_strict = runner.invoke(
        app,
        ["quote-bom", str(sdk_epro), "--strict-online", "--json"],
    )
    assert res_q_strict.exit_code == 1

    # Restore working transport for R2 CLI commands
    monkeypatch.setattr(lcsc_online_mod, "default_http_request", transport)

    # 3. search-lcsc
    res_search = runner.invoke(app, ["search-lcsc", "10k", "--page", "1", "--limit", "10", "--json"])
    assert res_search.exit_code == 0, res_search.output
    s_data = json.loads(res_search.stdout)
    assert s_data["count"] == 2
    assert s_data["results"][0]["lcsc_part"] == "C25804"

    # 4. fetch-part (--out, conflict without --overwrite, --overwrite, --no-pricing)
    part_out = tmp_path / "c7950.json"
    res_fp_part = runner.invoke(
        app,
        ["fetch-part", "C7950", "--no-pricing", "--out", str(part_out), "--json"],
    )
    assert res_fp_part.exit_code == 0, res_fp_part.output
    fp_part_data = json.loads(res_fp_part.stdout)
    assert fp_part_data["device_name"] == "LM358DR_C7950"
    assert fp_part_data["quote"] is None
    assert part_out.is_file()

    assert runner.invoke(app, ["fetch-part", "C7950", "--out", str(part_out), "--json"]).exit_code == 1
    assert (
        runner.invoke(
            app, ["fetch-part", "C7950", "--out", str(part_out), "--overwrite", "--json"]
        ).exit_code
        == 0
    )

    # 5. fetch-footprint
    fp_out = tmp_path / "c7950_fp.json"
    res_ffp = runner.invoke(app, ["fetch-footprint", "C7950", "--out", str(fp_out), "--json"])
    assert res_ffp.exit_code == 0, res_ffp.output
    assert json.loads(res_ffp.stdout)["name"] == "SOIC-8_C7950"
    assert fp_out.is_file()
    assert runner.invoke(app, ["fetch-footprint", "C7950", "--out", str(fp_out)]).exit_code == 1

    # 6. import-part: conflict, read-only .eprj2, and native V2 .epro preservation
    assert runner.invoke(app, ["import-part", "C7950", str(native_v2_epro), "--json"]).exit_code == 1
    assert runner.invoke(app, ["import-part", "C7950", str(readonly_eprj2), "--overwrite"]).exit_code == 1

    v2_out = tmp_path / "imported_v2.epro"
    res_imp_v2 = runner.invoke(
        app,
        ["import-part", "C7950", str(native_v2_epro), "--out", str(v2_out), "--json"],
    )
    assert res_imp_v2.exit_code == 0, res_imp_v2.output
    imp_data = json.loads(res_imp_v2.stdout)
    assert imp_data["format"] == "native_epro_v2"
    assert imp_data["device_name"] == "LM358DR_C7950"
    assert detect_archive_format(v2_out) == ArchiveFormat.NATIVE_EPRO_V2

    epro2_from_eprj2 = tmp_path / "from_eprj2.epro2"
    res_imp_eprj2 = runner.invoke(
        app,
        ["import-part", "C7950", str(readonly_eprj2), "--out", str(epro2_from_eprj2), "--json"],
    )
    assert res_imp_eprj2.exit_code == 0, res_imp_eprj2.output
    assert json.loads(res_imp_eprj2.stdout)["format"] == "native_epro2"


def test_mcp_online_tools_injection_custom_library_and_conflicts(tmp_path: Path) -> None:
    from jlceda.dmt.native import ArchiveFormat, convert_project, detect_archive_format
    from jlceda.mcp_server import JlcEdaMcpServer
    from tests.test_pcb_panel_step_bom import _create_project_archive

    def _parse(res: dict[str, Any]) -> dict[str, Any]:
        return json.loads(res["content"][0]["text"])

    transport, seen_urls = _build_multi_part_transport()
    injected_client = LcscOnlineClient(transport=transport, sleep_fn=lambda _: None)
    custom_parts_json = tmp_path / "mcp_custom_parts.json"
    server = JlcEdaMcpServer(custom_parts_path=custom_parts_json, online_client=injected_client)

    # Verify openWorldHint=True on online-capable tools
    defs = {t["name"]: t for t in server.list_tools()}
    for tool_name in (
        "jlceda_search_parts",
        "jlceda_fetch_lcsc_part",
        "jlceda_fetch_lcsc_footprint",
        "jlceda_quote_bom",
    ):
        assert defs[tool_name]["annotations"]["openWorldHint"] is True

    # 1. jlceda_search_parts(include_online=True) preserves local parts + appends online_parts
    s_res = server.call_tool(
        "jlceda_search_parts",
        {"query": "R_0603", "include_online": True, "online_limit": 5},
    )
    assert s_res["isError"] is False, s_res
    s_data = _parse(s_res)
    assert any(p["name"] == "R_0603" for p in s_data["parts"])
    assert s_data["online_count"] == 2
    assert s_data["online_parts"][0]["lcsc_part"] == "C25804"

    # 2. jlceda_fetch_lcsc_part(import_to_custom_library=True) -> usable in jlceda_create_project
    f_part = server.call_tool(
        "jlceda_fetch_lcsc_part",
        {"lcsc_part": "C6186", "import_to_custom_library": True},
    )
    assert f_part["isError"] is False, f_part
    f_data = _parse(f_part)
    assert f_data["device_name"] == "AMS1117-3.3_C6186"
    assert f_data["symbol_name"] == "SYM_C6186_AMS1117-3.3"
    assert f_data["footprint_name"] == "SOT-223_C6186"
    assert f_data["imported_to_custom_library"] is True
    assert custom_parts_json.is_file()

    epro2_proj = tmp_path / "LCEDA-Pro" / "projects" / "online_part_board.epro2"
    epro2_proj.parent.mkdir(parents=True)
    created = server.call_tool(
        "jlceda_create_project",
        {
            "output_path": str(epro2_proj),
            "name": "McpOnlineBoard",
            "components": [
                {"designator": "U1", "part": f_data["device_name"]},
                {"designator": "R1", "part": "R_0603", "value": "10k"},
            ],
            "connections": [
                {"net": "VIN", "pins": [["U1", "3"]]},
                {"net": "VCC_3V3", "pins": [["U1", "2"], ["R1", "1"]]},
                {"net": "GND", "pins": [["U1", "1"], ["R1", "2"]]},
            ],
            "auto_place": True,
            "auto_route": True,
        },
    )
    assert created["isError"] is False, created
    c_data = _parse(created)
    assert c_data["erc_errors"] == 0
    assert c_data["drc_errors"] == 0
    assert c_data["remaining_airwires"] == 0

    # 3. jlceda_quote_bom (online=True, online=False, strict_online=True error)
    q_on = _parse(server.call_tool("jlceda_quote_bom", {"project_path": str(epro2_proj), "online": True}))
    assert q_on["quote"]["online_enabled"] is True
    assert any(ln["source"] == "lcsc_online" for ln in q_on["quote"]["lines"])

    calls_before_off = len(seen_urls)
    q_off = _parse(server.call_tool("jlceda_quote_bom", {"project_path": str(epro2_proj), "online": False}))
    assert q_off["quote"]["online_enabled"] is False
    assert all(ln["source"] == "offline_catalog" for ln in q_off["quote"]["lines"])
    assert len(seen_urls) == calls_before_off

    down_client = LcscOnlineClient(
        transport=lambda *_: HttpResponse(status=503, headers={}, body=b"down"),
        max_retries=0,
        sleep_fn=lambda _: None,
    )
    down_server = JlcEdaMcpServer(online_client=down_client)
    q_fb = _parse(down_server.call_tool("jlceda_quote_bom", {"project_path": str(epro2_proj), "online": True}))
    assert q_fb["quote"]["fallback_used"] is True
    assert len(q_fb["quote"]["warnings"]) >= 1

    q_strict = down_server.call_tool(
        "jlceda_quote_bom",
        {"project_path": str(epro2_proj), "online": True, "strict_online": True},
    )
    assert q_strict["isError"] is True
    assert _parse(q_strict)["code"] == "HTTP_ERROR"

    # 4. jlceda_fetch_lcsc_footprint + project_path/output_path/overwrite/format checks
    sdk_epro = _create_project_archive(tmp_path, "mcp_sdk.epro")
    native_v2 = tmp_path / "mcp_v2.epro"
    convert_project(sdk_epro, native_v2, target_format="epro")
    readonly_eprj2 = tmp_path / "mcp_ro.eprj2"
    readonly_eprj2.write_bytes(native_v2.read_bytes())

    # Inspect footprint only
    fp_only = server.call_tool("jlceda_fetch_lcsc_footprint", {"lcsc_part": "C7950"})
    assert fp_only["isError"] is False, fp_only
    fp_data = _parse(fp_only)
    assert fp_data["name"] == "SOIC-8_C7950"
    assert fp_data["pad_count"] == 8
    assert fp_data["step_model"] == "3d-soic8-uid"

    # Validation & conflict checks on both fetch_lcsc_part and fetch_lcsc_footprint
    for tool_name in ("jlceda_fetch_lcsc_part", "jlceda_fetch_lcsc_footprint"):
        no_proj = server.call_tool(tool_name, {"lcsc_part": "C7950", "output_path": str(tmp_path / "x.epro")})
        assert no_proj["isError"] is True and _parse(no_proj)["code"] == "VALIDATION_ERROR"

        bad_ext = server.call_tool(
            tool_name,
            {"lcsc_part": "C7950", "project_path": str(native_v2), "output_path": str(tmp_path / "x.zip")},
        )
        assert bad_ext["isError"] is True and _parse(bad_ext)["code"] == "VALIDATION_ERROR"

        no_ov = server.call_tool(tool_name, {"lcsc_part": "C7950", "project_path": str(native_v2)})
        assert no_ov["isError"] is True and _parse(no_ov)["code"] == "CONFLICT"

        ro_err = server.call_tool(
            tool_name,
            {"lcsc_part": "C7950", "project_path": str(readonly_eprj2), "overwrite": True},
        )
        assert ro_err["isError"] is True and _parse(ro_err)["code"] == "VALIDATION_ERROR"

    # Preserve native V2 .epro format when saving via jlceda_fetch_lcsc_footprint
    v2_fp_out = tmp_path / "mcp_v2_fp_out.epro"
    res_v2_fp = server.call_tool(
        "jlceda_fetch_lcsc_footprint",
        {"lcsc_part": "C7950", "project_path": str(native_v2), "output_path": str(v2_fp_out)},
    )
    assert res_v2_fp["isError"] is False, res_v2_fp
    v2_fp_data = _parse(res_v2_fp)
    assert v2_fp_data["format"] == "native_epro_v2"
    assert detect_archive_format(v2_fp_out) == ArchiveFormat.NATIVE_EPRO_V2

    # Ensure online_client injection bypassed default_http_request even with custom timeout
    assert len(seen_urls) > calls_before_off
