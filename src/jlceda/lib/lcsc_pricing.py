"""Offline-first LCSC/JLCPCB BOM pricing and stock quoting engine with pluggable live fetcher."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.errors import ExportError, NotFoundError, OnlineFetchError, ValidationError
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import (
    require_non_empty_str,
    require_non_negative,
    require_positive,
)

if TYPE_CHECKING:
    from jlceda.lib.lcsc_online import LcscOnlineClient

_LCSC_CODE_RE = re.compile(r"^C[0-9]{1,12}$")


def _require_strict_int(value: Any, name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"{name} must be an integer, got {type(value).__name__}",
            details={"field": name},
        )
    if value < minimum:
        raise ValidationError(
            f"{name} must be >= {minimum}, got {value}",
            details={"field": name, "value": value, "minimum": minimum},
        )
    return int(value)


class LcscPriceTier(JlcBaseModel):
    """Single quantity-break unit price tier."""

    min_qty: int
    unit_price_usd: float

    @field_validator("min_qty", mode="before")
    @classmethod
    def _validate_min_qty(cls, value: Any) -> int:
        return _require_strict_int(value, "min_qty", 1)

    @field_validator("unit_price_usd", mode="before")
    @classmethod
    def _validate_unit_price(cls, value: Any) -> float:
        return require_non_negative(value, "unit_price_usd")


class LcscPartQuote(JlcBaseModel):
    """LCSC part pricing, stock, and metadata snapshot."""

    lcsc_part: str
    mpn: str = ""
    manufacturer: str = ""
    description: str = ""
    stock: int = 0
    moq: int = 1
    currency: str = "USD"
    price_tiers: list[LcscPriceTier] = Field(default_factory=list)
    source: str = "offline_catalog"
    package: str = ""
    order_step: int = 1
    reel_qty: int | None = None
    category: str = ""
    jlcpcb_part_class: str = ""
    datasheet_url: str = ""
    product_url: str = ""

    @field_validator("lcsc_part")
    @classmethod
    def _validate_lcsc_part(cls, value: str) -> str:
        return require_non_empty_str(value, "lcsc_part").strip().upper()

    @field_validator("stock", mode="before")
    @classmethod
    def _validate_stock(cls, value: Any) -> int:
        return _require_strict_int(value, "stock", 0)

    @field_validator("moq", mode="before")
    @classmethod
    def _validate_moq(cls, value: Any) -> int:
        return _require_strict_int(value, "moq", 1)

    @field_validator("order_step", mode="before")
    @classmethod
    def _validate_order_step(cls, value: Any) -> int:
        return _require_strict_int(value, "order_step", 1)

    @field_validator("reel_qty", mode="before")
    @classmethod
    def _validate_reel_qty(cls, value: Any) -> int | None:
        if value is None:
            return None
        return _require_strict_int(value, "reel_qty", 1)

    @field_validator("currency", "source")
    @classmethod
    def _validate_non_empty_strings(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value").strip()


class BomQuoteLine(JlcBaseModel):
    """Priced or unpriced line item for a grouped BOM row."""

    designators: str
    lcsc_part: str | None
    mpn: str
    qty_per_board: int
    total_qty: int
    unit_price_usd: float | None
    line_total_usd: float | None
    stock: int | None
    status: Literal["OK", "LOW_STOCK", "OUT_OF_STOCK", "UNPRICED"]
    source: str
    manufacturer: str = ""
    description: str = ""
    package: str = ""
    moq: int | None = None


class BomQuoteReport(JlcBaseModel):
    """Aggregated BOM cost and stock availability report."""

    boards_qty: int
    currency: str = "USD"
    total_cost_usd: float
    unit_board_cost_usd: float
    priced_lines: int
    unpriced_lines: int
    stock_warnings: list[str] = Field(default_factory=list)
    lines: list[BomQuoteLine] = Field(default_factory=list)
    online_enabled: bool = False
    fallback_used: bool = False
    warnings: list[str] = Field(default_factory=list)


def _tiers(*pairs: tuple[int, float]) -> list[LcscPriceTier]:
    return [LcscPriceTier(min_qty=q, unit_price_usd=p) for q, p in pairs]


def _build_default_offline_catalog() -> dict[str, LcscPartQuote]:
    entries = [
        LcscPartQuote(
            lcsc_part="C25804",
            mpn="0603WAF1002T5E",
            manufacturer="UNI-ROYAL",
            description="10k Ohm ±1% 1/10W 0603 Chip Resistor",
            package="0603",
            stock=1_250_000,
            moq=10,
            price_tiers=_tiers((1, 0.0040), (10, 0.0022), (100, 0.0014), (1000, 0.0008)),
        ),
        LcscPartQuote(
            lcsc_part="C15849",
            mpn="CL10B104KB8NNNC",
            manufacturer="Samsung Electro-Mechanics",
            description="100nF 50V X7R ±10% 0603 MLCC",
            package="0603",
            stock=2_400_000,
            moq=10,
            price_tiers=_tiers((1, 0.0065), (10, 0.0042), (100, 0.0028), (1000, 0.0018)),
        ),
        LcscPartQuote(
            lcsc_part="C1042",
            mpn="MLZ1608M100WT000",
            manufacturer="TDK",
            description="10uH ±20% 0603 Multilayer Chip Inductor",
            package="0603",
            stock=84_000,
            moq=5,
            price_tiers=_tiers((1, 0.0420), (10, 0.0310), (100, 0.0220), (1000, 0.0155)),
        ),
        LcscPartQuote(
            lcsc_part="C2286",
            mpn="KT-0603G",
            manufacturer="KENTO",
            description="Green 0603 SMD LED",
            package="0603",
            stock=680_000,
            moq=10,
            price_tiers=_tiers((1, 0.0140), (10, 0.0095), (100, 0.0062), (1000, 0.0039)),
        ),
        LcscPartQuote(
            lcsc_part="C81598",
            mpn="1N5819WS",
            manufacturer="Changjiang Electronics Tech",
            description="40V 1A Schottky Barrier Diode SOD-123",
            package="SOD-123",
            stock=410_000,
            moq=10,
            price_tiers=_tiers((1, 0.0250), (10, 0.0180), (100, 0.0125), (1000, 0.0085)),
        ),
        LcscPartQuote(
            lcsc_part="C6186",
            mpn="AMS1117-3.3",
            manufacturer="Advanced Monolithic Systems",
            description="3.3V 1A LDO Voltage Regulator SOT-223",
            package="SOT-223",
            stock=320_000,
            moq=5,
            price_tiers=_tiers((1, 0.0850), (10, 0.0640), (100, 0.0460), (1000, 0.0340)),
        ),
        LcscPartQuote(
            lcsc_part="C492401",
            mpn="HDR-1x4-2.54",
            manufacturer="BOOMELE",
            description="2.54mm Pitch 1x4P Straight Male Pin Header",
            package="HDR-1x4",
            stock=195_000,
            moq=5,
            price_tiers=_tiers((1, 0.0480), (10, 0.0360), (100, 0.0250), (1000, 0.0180)),
        ),
        LcscPartQuote(
            lcsc_part="C2765186",
            mpn="TYPE-C-16P",
            manufacturer="Korean Hroparts Elec",
            description="USB Type-C 16-Pin SMD Receptacle",
            package="TYPE-C-16P",
            stock=142_000,
            moq=5,
            price_tiers=_tiers((1, 0.2400), (10, 0.1950), (100, 0.1480), (1000, 0.1120)),
        ),
        LcscPartQuote(
            lcsc_part="C11702",
            mpn="0402WGF1001TCE",
            manufacturer="UNI-ROYAL",
            description="1k Ohm ±1% 1/16W 0402 Chip Resistor",
            package="0402",
            stock=1_800_000,
            moq=20,
            price_tiers=_tiers((1, 0.0032), (10, 0.0018), (100, 0.0011), (1000, 0.0006)),
        ),
        LcscPartQuote(
            lcsc_part="C1525",
            mpn="CL05B104KO5NNNC",
            manufacturer="Samsung Electro-Mechanics",
            description="100nF 16V X7R ±10% 0402 MLCC",
            package="0402",
            stock=3_100_000,
            moq=20,
            price_tiers=_tiers((1, 0.0052), (10, 0.0034), (100, 0.0021), (1000, 0.0013)),
        ),
        LcscPartQuote(
            lcsc_part="C17414",
            mpn="0805W8F1002T5E",
            manufacturer="UNI-ROYAL",
            description="10k Ohm ±1% 1/8W 0805 Chip Resistor",
            package="0805",
            stock=960_000,
            moq=10,
            price_tiers=_tiers((1, 0.0055), (10, 0.0034), (100, 0.0022), (1000, 0.0014)),
        ),
        LcscPartQuote(
            lcsc_part="C49678",
            mpn="CL21B105KBFNNNE",
            manufacturer="Samsung Electro-Mechanics",
            description="1uF 50V X7R ±10% 0805 MLCC",
            package="0805",
            stock=720_000,
            moq=10,
            price_tiers=_tiers((1, 0.0150), (10, 0.0110), (100, 0.0078), (1000, 0.0052)),
        ),
        LcscPartQuote(
            lcsc_part="C8545",
            mpn="2N7002",
            manufacturer="Changjiang Electronics Tech",
            description="60V 300mA N-Channel MOSFET SOT-23",
            package="SOT-23",
            stock=890_000,
            moq=10,
            price_tiers=_tiers((1, 0.0240), (10, 0.0165), (100, 0.0112), (1000, 0.0076)),
        ),
        LcscPartQuote(
            lcsc_part="C2146",
            mpn="S8050",
            manufacturer="Changjiang Electronics Tech",
            description="25V 500mA NPN BJT SOT-23",
            package="SOT-23",
            stock=1_150_000,
            moq=10,
            price_tiers=_tiers((1, 0.0180), (10, 0.0120), (100, 0.0085), (1000, 0.0058)),
        ),
        LcscPartQuote(
            lcsc_part="C7950",
            mpn="LM358DR",
            manufacturer="Texas Instruments",
            description="Dual Operational Amplifier SOIC-8",
            package="SOIC-8",
            stock=245_000,
            moq=5,
            price_tiers=_tiers((1, 0.1650), (10, 0.1320), (100, 0.0980), (1000, 0.0740)),
        ),
        LcscPartQuote(
            lcsc_part="C318884",
            mpn="TS-1101",
            manufacturer="XKB Connectivity",
            description="2-Pin SMD Tactile Push Button Switch",
            package="SMD-2P",
            stock=310_000,
            moq=10,
            price_tiers=_tiers((1, 0.0450), (10, 0.0320), (100, 0.0210), (1000, 0.0145)),
        ),
        LcscPartQuote(
            lcsc_part="C9002",
            mpn="X322512MSB4SI",
            manufacturer="YXC",
            description="12MHz ±10ppm 20pF SMD-3225 4-Pin Crystal",
            package="SMD-3225",
            stock=530_000,
            moq=5,
            price_tiers=_tiers((1, 0.0920), (10, 0.0740), (100, 0.0560), (1000, 0.0410)),
        ),
        LcscPartQuote(
            lcsc_part="C14663",
            mpn="CL10B104KB8NNNC",
            manufacturer="Samsung Electro-Mechanics",
            description="100nF 50V X7R 0603 Basic MLCC",
            package="0603",
            stock=4_500_000,
            moq=10,
            price_tiers=_tiers((1, 0.0060), (10, 0.0038), (100, 0.0025), (1000, 0.0016)),
        ),
        LcscPartQuote(
            lcsc_part="C21190",
            mpn="0603WAF1001T5E",
            manufacturer="UNI-ROYAL",
            description="1k Ohm ±1% 1/10W 0603 Chip Resistor",
            package="0603",
            stock=2_100_000,
            moq=10,
            price_tiers=_tiers((1, 0.0038), (10, 0.0021), (100, 0.0013), (1000, 0.0008)),
        ),
        LcscPartQuote(
            lcsc_part="C22775",
            mpn="0603WAF1000T5E",
            manufacturer="UNI-ROYAL",
            description="100 Ohm ±1% 1/10W 0603 Chip Resistor",
            package="0603",
            stock=1_600_000,
            moq=10,
            price_tiers=_tiers((1, 0.0038), (10, 0.0021), (100, 0.0013), (1000, 0.0008)),
        ),
        LcscPartQuote(
            lcsc_part="C19702",
            mpn="CL21A106KAYNNNE",
            manufacturer="Samsung Electro-Mechanics",
            description="10uF 25V X5R ±10% 0805 MLCC",
            package="0805",
            stock=980_000,
            moq=10,
            price_tiers=_tiers((1, 0.0220), (10, 0.0160), (100, 0.0115), (1000, 0.0082)),
        ),
        LcscPartQuote(
            lcsc_part="C25900",
            mpn="0603WAF4701T5E",
            manufacturer="UNI-ROYAL",
            description="4.7k Ohm ±1% 1/10W 0603 Chip Resistor",
            package="0603",
            stock=1_900_000,
            moq=10,
            price_tiers=_tiers((1, 0.0038), (10, 0.0021), (100, 0.0013), (1000, 0.0008)),
        ),
    ]
    return {item.lcsc_part: item for item in entries}


def _coerce_quote(
    raw: LcscPartQuote | dict[str, Any],
    fallback_code: str,
    default_source: str,
) -> LcscPartQuote:
    if isinstance(raw, LcscPartQuote):
        return raw
    if not isinstance(raw, dict):
        raise ValidationError(
            f"Quote payload for {fallback_code!r} must be LcscPartQuote or dict, got {type(raw).__name__}"
        )
    payload = dict(raw)
    payload.setdefault("lcsc_part", fallback_code)
    payload.setdefault("source", default_source)
    return LcscPartQuote.model_validate(payload)


def _extract_row_field(row: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return None


class LcscPricingClient:
    """Offline-first LCSC BOM pricing client with custom overrides, live online LCSC API, and pluggable fetcher."""

    def __init__(
        self,
        *,
        custom_quotes: Mapping[str, LcscPartQuote | dict[str, Any]] | None = None,
        fetcher: Callable[[str], dict[str, Any] | LcscPartQuote | None] | None = None,
        online: bool = False,
        fallback_to_offline: bool = True,
        online_client: LcscOnlineClient | None = None,
        timeout: float = 10.0,
    ) -> None:
        if not isinstance(online, bool):
            raise ValidationError("online must be a boolean")
        if not isinstance(fallback_to_offline, bool):
            raise ValidationError("fallback_to_offline must be a boolean")
        validated_timeout = require_positive(timeout, "timeout")
        if online_client is not None and not (
            hasattr(online_client, "fetch_quote") and callable(online_client.fetch_quote)
        ):
            raise ValidationError(
                "online_client must be an LcscOnlineClient instance or provide fetch_quote(code)"
            )

        self._offline_catalog: dict[str, LcscPartQuote] = _build_default_offline_catalog()
        self._custom_quotes: dict[str, LcscPartQuote] = {}
        self._fetcher = fetcher
        self._fetcher_cache: dict[str, LcscPartQuote | None] = {}
        self._online = online
        self._fallback_to_offline = fallback_to_offline
        self._online_client: LcscOnlineClient | None = online_client
        self._timeout = validated_timeout
        self._online_cache: dict[str, LcscPartQuote | None] = {}

        if custom_quotes is not None:
            for raw_code, quote_val in custom_quotes.items():
                code = require_non_empty_str(str(raw_code), "lcsc_part").strip().upper()
                self._custom_quotes[code] = _coerce_quote(
                    quote_val, code, default_source="custom_catalog"
                )

    def _get_online_client(self) -> LcscOnlineClient:
        if self._online_client is None:
            from jlceda.lib.lcsc_online import LcscOnlineClient

            self._online_client = LcscOnlineClient(timeout=self._timeout)
        return self._online_client

    def _lookup_internal(
        self,
        lcsc_part: str,
        *,
        run_warnings: list[str] | None,
        run_error_cache: dict[str, LcscPartQuote | None] | None,
        run_warned_codes: set[str] | None,
    ) -> tuple[LcscPartQuote | None, bool]:
        if not isinstance(lcsc_part, str):
            raise ValidationError("lcsc_part must be a string")
        code = lcsc_part.strip().upper()
        if not code:
            return None, False

        if code in self._custom_quotes:
            return self._custom_quotes[code], False

        if self._fetcher is not None:
            if code not in self._fetcher_cache:
                fetched = self._fetcher(code)
                if fetched is None:
                    self._fetcher_cache[code] = None
                else:
                    self._fetcher_cache[code] = _coerce_quote(
                        fetched, code, default_source="live_fetcher"
                    )
            cached = self._fetcher_cache[code]
            if cached is not None:
                return cached, False

        if self._online and _LCSC_CODE_RE.fullmatch(code):
            if code in self._online_cache:
                online_quote = self._online_cache[code]
            elif run_error_cache is not None and code in run_error_cache:
                offline_hit = (
                    self._offline_catalog.get(code) if self._fallback_to_offline else None
                )
                return offline_hit, offline_hit is not None
            else:
                try:
                    online_quote = self._get_online_client().fetch_quote(code)
                except NotFoundError:
                    self._online_cache[code] = None
                    online_quote = None
                except OnlineFetchError as exc:
                    if not self._fallback_to_offline:
                        raise
                    offline_hit = self._offline_catalog.get(code)
                    if run_error_cache is not None:
                        run_error_cache[code] = offline_hit
                    if run_warnings is not None and (
                        run_warned_codes is None or code not in run_warned_codes
                    ):
                        run_warnings.append(
                            f"Online pricing unavailable for {code}: {exc.message}; fell back to offline catalog"
                        )
                        if run_warned_codes is not None:
                            run_warned_codes.add(code)
                    return offline_hit, True
                else:
                    self._online_cache[code] = online_quote

            if online_quote is not None:
                if online_quote.price_tiers:
                    return online_quote, False
                if self._fallback_to_offline and code in self._offline_catalog:
                    if run_warnings is not None and (
                        run_warned_codes is None or code not in run_warned_codes
                    ):
                        run_warnings.append(
                            f"Online quote for {code} has no price tiers; fell back to offline catalog"
                        )
                        if run_warned_codes is not None:
                            run_warned_codes.add(code)
                    return self._offline_catalog[code], True
                return online_quote, False

            if self._fallback_to_offline:
                offline_hit = self._offline_catalog.get(code)
                return offline_hit, offline_hit is not None
            return None, False

        return self._offline_catalog.get(code), False

    def lookup_part(self, lcsc_part: str) -> LcscPartQuote | None:
        """Resolve an LCSC part code via custom catalog, live fetcher, online LCSC, or offline catalog."""
        quote, _ = self._lookup_internal(
            lcsc_part,
            run_warnings=None,
            run_error_cache=None,
            run_warned_codes=None,
        )
        return quote

    def unit_price_for_qty(self, quote: LcscPartQuote, qty: int) -> float:
        """Select the applicable volume-discounted unit price for `qty` pieces."""
        if not isinstance(quote, LcscPartQuote):
            raise ValidationError("quote must be an LcscPartQuote instance")
        order_qty = _require_strict_int(qty, "qty", 1)
        if not quote.price_tiers:
            raise ValidationError(
                f"Part {quote.lcsc_part!r} has no price tiers defined",
                details={"lcsc_part": quote.lcsc_part},
            )
        ordered = sorted(quote.price_tiers, key=lambda t: t.min_qty)
        selected = ordered[0].unit_price_usd
        for tier in ordered:
            if tier.min_qty <= order_qty:
                selected = tier.unit_price_usd
            else:
                break
        return selected

    def quote_bom(
        self,
        bom_rows: Sequence[dict[str, Any]],
        *,
        boards_qty: int = 10,
    ) -> BomQuoteReport:
        """Price a grouped schematic or PCB BOM for `boards_qty` assembled boards."""
        qty_boards = _require_strict_int(boards_qty, "boards_qty", 1)
        lines: list[BomQuoteLine] = []
        stock_warnings: list[str] = []
        run_warnings: list[str] = []
        run_error_cache: dict[str, LcscPartQuote | None] = {}
        run_warned_codes: set[str] = set()
        fallback_used = False
        total_cost = 0.0
        priced_lines = 0
        unpriced_lines = 0

        for idx, row in enumerate(bom_rows):
            if not isinstance(row, Mapping):
                raise ValidationError(
                    f"BOM row at index {idx} must be a mapping, got {type(row).__name__}"
                )

            raw_des = _extract_row_field(row, "designator", "Designator", "designators", "Designators")
            if isinstance(raw_des, (list, tuple)):
                designators = ", ".join(str(item).strip() for item in raw_des if str(item).strip())
            else:
                designators = str(raw_des or "").strip()

            raw_qty = _extract_row_field(row, "quantity", "Quantity", "qty_per_board", "qty")
            if raw_qty is None:
                if isinstance(raw_des, (list, tuple)) and raw_des:
                    qty_per_board = len(raw_des)
                elif designators:
                    qty_per_board = len([d for d in designators.split(",") if d.strip()])
                else:
                    raise ValidationError(f"BOM row {idx} is missing quantity")
            elif isinstance(raw_qty, bool):
                raise ValidationError(
                    f"BOM row {idx} has invalid boolean quantity {raw_qty!r}",
                    details={"row_index": idx, "field": "quantity"},
                )
            elif isinstance(raw_qty, int):
                qty_per_board = _require_strict_int(raw_qty, "quantity", 1)
            elif isinstance(raw_qty, str):
                stripped_qty = raw_qty.strip()
                try:
                    parsed_qty = int(stripped_qty)
                except ValueError as exc:
                    raise ValidationError(
                        f"BOM row {idx} has invalid quantity {raw_qty!r}",
                        details={"row_index": idx, "field": "quantity"},
                    ) from exc
                qty_per_board = _require_strict_int(parsed_qty, "quantity", 1)
            else:
                raise ValidationError(
                    f"BOM row {idx} quantity must be an integer or integer string, got {type(raw_qty).__name__}",
                    details={"row_index": idx, "field": "quantity", "value": repr(raw_qty)},
                )

            raw_lcsc = _extract_row_field(row, "lcsc_part", "LCSC Part", "lcsc", "LCSC")
            lcsc_code = str(raw_lcsc).strip().upper() if raw_lcsc is not None and str(raw_lcsc).strip() else None

            raw_mpn = _extract_row_field(row, "mpn", "MPN", "value", "Value", "name", "Name")
            mpn = str(raw_mpn or "").strip()

            total_qty = qty_per_board * qty_boards
            if lcsc_code:
                quote, line_fallback = self._lookup_internal(
                    lcsc_code,
                    run_warnings=run_warnings,
                    run_error_cache=run_error_cache,
                    run_warned_codes=run_warned_codes,
                )
                if line_fallback:
                    fallback_used = True
            else:
                quote = None

            if quote is None or not quote.price_tiers:
                unpriced_lines += 1
                lines.append(
                    BomQuoteLine(
                        designators=designators,
                        lcsc_part=lcsc_code,
                        mpn=mpn or (quote.mpn if quote is not None else ""),
                        qty_per_board=qty_per_board,
                        total_qty=total_qty,
                        unit_price_usd=None,
                        line_total_usd=None,
                        stock=quote.stock if quote is not None else None,
                        status="UNPRICED",
                        source=quote.source if quote is not None else "none",
                        manufacturer=quote.manufacturer if quote is not None else "",
                        description=quote.description if quote is not None else "",
                        package=quote.package if quote is not None else "",
                        moq=quote.moq if quote is not None else None,
                    )
                )
                continue

            unit_price = self.unit_price_for_qty(quote, total_qty)
            line_total = round(unit_price * total_qty, 6)
            total_cost += line_total
            priced_lines += 1

            status: Literal["OK", "LOW_STOCK", "OUT_OF_STOCK", "UNPRICED"]
            if quote.stock <= 0:
                status = "OUT_OF_STOCK"
                stock_warnings.append(
                    f"{quote.lcsc_part} ({designators}): OUT_OF_STOCK (needed {total_qty}, stock 0)"
                )
            elif quote.stock < total_qty:
                status = "LOW_STOCK"
                stock_warnings.append(
                    f"{quote.lcsc_part} ({designators}): LOW_STOCK (needed {total_qty}, stock {quote.stock})"
                )
            else:
                status = "OK"

            lines.append(
                BomQuoteLine(
                    designators=designators,
                    lcsc_part=quote.lcsc_part,
                    mpn=mpn or quote.mpn,
                    qty_per_board=qty_per_board,
                    total_qty=total_qty,
                    unit_price_usd=unit_price,
                    line_total_usd=line_total,
                    stock=quote.stock,
                    status=status,
                    source=quote.source,
                    manufacturer=quote.manufacturer,
                    description=quote.description,
                    package=quote.package,
                    moq=quote.moq,
                )
            )

        total_cost_rounded = round(total_cost, 6)
        unit_board_cost = round(total_cost_rounded / qty_boards, 6)
        return BomQuoteReport(
            boards_qty=qty_boards,
            currency="USD",
            total_cost_usd=total_cost_rounded,
            unit_board_cost_usd=unit_board_cost,
            priced_lines=priced_lines,
            unpriced_lines=unpriced_lines,
            stock_warnings=stock_warnings,
            lines=lines,
            online_enabled=self._online,
            fallback_used=fallback_used,
            warnings=run_warnings,
        )

    def export_quote_csv(
        self,
        report: BomQuoteReport,
        output_path: str | Path | None = None,
    ) -> str:
        """Render a BomQuoteReport as UTF-8 CSV (and optionally write to disk)."""
        if not isinstance(report, BomQuoteReport):
            raise ValidationError("report must be a BomQuoteReport instance")

        buf = io.StringIO()
        fieldnames = [
            "Designators",
            "LCSC Part",
            "MPN",
            "Qty/Board",
            "Total Qty",
            "Unit Price (USD)",
            "Line Total (USD)",
            "Stock",
            "Status",
            "Source",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for line in report.lines:
            writer.writerow(
                {
                    "Designators": line.designators,
                    "LCSC Part": line.lcsc_part or "",
                    "MPN": line.mpn,
                    "Qty/Board": line.qty_per_board,
                    "Total Qty": line.total_qty,
                    "Unit Price (USD)": (
                        f"{line.unit_price_usd:.6f}"
                        if line.unit_price_usd is not None
                        else ""
                    ),
                    "Line Total (USD)": (
                        f"{line.line_total_usd:.6f}"
                        if line.line_total_usd is not None
                        else ""
                    ),
                    "Stock": line.stock if line.stock is not None else "",
                    "Status": line.status,
                    "Source": line.source,
                }
            )
        csv_text = buf.getvalue()

        if output_path is not None:
            target = Path(output_path)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(csv_text, encoding="utf-8")
            except OSError as exc:
                raise ExportError(
                    f"Failed to write BOM quote CSV to {output_path}: {exc}"
                ) from exc

        return csv_text
