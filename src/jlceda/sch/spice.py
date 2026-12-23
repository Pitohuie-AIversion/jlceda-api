"""Enhanced SPICE netlist export, engineering value normalization, and structural validation."""

from __future__ import annotations

import re
from enum import Enum
from typing import Any

from pydantic import Field, ValidationInfo, field_validator

from jlceda.core.errors import NotFoundError, ValidationError
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import require_non_empty_str, require_positive
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.sch.netlist import NetlistData

_PRIMARY_GROUND_NAMES = frozenset({"GND", "0"})
_BUILTIN_SECONDARY_GROUND_NAMES = frozenset(
    {"AGND", "DGND", "PGND", "GNDA", "GNDD", "VSS", "COM"}
)
_PASSIVE_PREFIXES = frozenset({"R", "C", "L"})
_SEMICONDUCTOR_PREFIXES = frozenset({"D", "Q", "M"})
_ALLOWED_SEVERITIES = frozenset({"ERROR", "WARNING"})

_NUM_TAIL_RE = re.compile(
    r"^(?P<num>(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(?P<tail>.*)$"
)
_INT_ONLY_RE = re.compile(r"^\d+$")
_RKM_TAIL_RE = re.compile(
    r"^(?P<rkm>meg|MEG|Meg|[rRtTgGkKmMuU\u00b5\u03bcnNpPf])"
    r"(?P<frac>\d+)"
    r"(?:\s*(?P<unit>ohms?|OHMS?|Ohms?|[\u03a9\u2126]|[fFhH]))?$"
)
_SI_UNIT_TAIL_RE = re.compile(
    r"^(?P<si>meg|MEG|Meg|[tTgGkKmMuU\u00b5\u03bcnNpPf])"
    r"\s*(?P<unit>ohms?|OHMS?|Ohms?|[\u03a9\u2126]|[fFhHrR])?$"
)
_OHM_UNIT_TOKENS = frozenset({"ohm", "ohms", "\u03a9", "\u2126", "r"})
_CAP_IND_UNIT_TOKENS = frozenset({"f", "h"})
_BARE_UNITS_EXACT = frozenset({"\u03a9", "\u2126", "F", "H", "h", "R", "r"})
_NUMERIC_TOKEN_RE = re.compile(
    r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:(?:[eE][+-]?\d+)|meg|[tgkmunpf])?$",
    re.IGNORECASE,
)
_NON_IDENT_RE = re.compile(r"[^A-Za-z0-9_]")
_MODEL_DECL_RE = re.compile(r"^\s*\.MODEL\s+([^\s(]+)", re.IGNORECASE | re.MULTILINE)


class GroundTieMode(str, Enum):
    """Strategy for mapping schematic ground domains to SPICE reference node 0."""

    STRICT = "strict"
    MERGE_ALL = "merge_all"
    STAR_TIE = "star_tie"


class SpiceExportOptions(JlcBaseModel):
    """Configuration options controlling enhanced SPICE netlist export."""

    ground_mode: GroundTieMode = GroundTieMode.STRICT
    ground_aliases: list[str] = Field(
        default_factory=lambda: ["AGND", "DGND", "PGND", "GNDA", "GNDD", "VSS"]
    )
    star_tie_resistance_ohm: float = 0.001
    normalize_values: bool = True
    emit_default_models: bool = True
    analyses: list[str] = Field(default_factory=list)
    title: str | None = None

    @field_validator("star_tie_resistance_ohm", mode="before")
    @classmethod
    def _validate_star_tie_resistance(cls, value: Any) -> float:
        return require_positive(value, "star_tie_resistance_ohm")

    @field_validator("ground_aliases")
    @classmethod
    def _validate_ground_aliases(cls, value: list[str]) -> list[str]:
        return [require_non_empty_str(item, "ground_aliases").strip() for item in value]

    @field_validator("analyses")
    @classmethod
    def _validate_analyses(cls, value: list[str]) -> list[str]:
        return [require_non_empty_str(item, "analyses").strip() for item in value]

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_non_empty_str(value, "title").strip()


class SpiceValidationIssue(JlcBaseModel):
    """Single structural error or warning detected in a SPICE netlist."""

    code: str
    severity: str
    message: str
    line: int | None = None

    @field_validator("code", "message")
    @classmethod
    def _validate_non_empty(cls, value: str, info: ValidationInfo) -> str:
        return require_non_empty_str(value, info.field_name or "value")

    @field_validator("severity")
    @classmethod
    def _validate_severity(cls, value: str) -> str:
        if not isinstance(value, str) or value not in _ALLOWED_SEVERITIES:
            raise ValidationError(
                f"severity must be one of {sorted(_ALLOWED_SEVERITIES)}, got {value!r}",
                details={"severity": value},
            )
        return value

    @field_validator("line", mode="before")
    @classmethod
    def _validate_line(cls, value: Any) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValidationError(
                f"line must be a positive integer or None, got {value!r}",
                details={"line": value},
            )
        return value


class SpiceValidationReport(JlcBaseModel):
    """Aggregate structural validation summary for a SPICE netlist."""

    valid: bool
    has_ground_node: bool
    component_count: int
    model_names: list[str] = Field(default_factory=list)
    subckt_names: list[str] = Field(default_factory=list)
    issues: list[SpiceValidationIssue] = Field(default_factory=list)

    @field_validator("component_count", mode="before")
    @classmethod
    def _validate_component_count(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValidationError(
                f"component_count must be a non-negative integer, got {value!r}",
                details={"component_count": value},
            )
        return value


def _map_si_suffix(si_token: str, unit_token: str | None, prefix: str) -> str:
    """Convert an SI prefix token into its canonical SPICE scale suffix."""
    lower_si = si_token.lower()
    if lower_si == "meg":
        return "meg"
    if si_token in ("\u00b5", "\u03bc", "u", "U"):
        return "u"
    if si_token == "M":
        unit_lower = unit_token.lower() if unit_token else ""
        if unit_lower in _OHM_UNIT_TOKENS:
            return "meg"
        if unit_lower in _CAP_IND_UNIT_TOKENS:
            return "m"
        if prefix in ("C", "L"):
            return "m"
        return "meg"
    if si_token == "m":
        return "m"
    if lower_si in ("t", "g", "k", "n", "p", "f"):
        return lower_si
    return lower_si


def normalize_spice_value(raw_value: str, designator_prefix: str = "") -> str:
    """Normalize a human schematic value string into a SPICE-legal engineering token.

    Leaves model names, part numbers, and non-passive component strings untouched.
    """
    if not isinstance(raw_value, str):
        raise ValidationError(
            f"raw_value must be a string, got {type(raw_value).__name__}"
        )
    if not isinstance(designator_prefix, str):
        raise ValidationError(
            f"designator_prefix must be a string, got {type(designator_prefix).__name__}"
        )

    stripped = raw_value.strip()
    if not stripped:
        return ""

    prefix = designator_prefix.strip().upper()[:1]
    if prefix and prefix not in _PASSIVE_PREFIXES:
        return stripped

    num_match = _NUM_TAIL_RE.fullmatch(stripped)
    if num_match is None:
        return stripped

    num = num_match.group("num")
    tail = num_match.group("tail").strip()
    if not tail:
        return num

    # Bare unit without SI prefix (e.g., 100Ω, 100 Ohm, 100R, 10F, 1H, 1e-6F)
    if tail in _BARE_UNITS_EXACT or tail.lower() in ("ohm", "ohms"):
        return num

    # RKM notation (e.g., 4R7 -> 4.7, 1k5 -> 1.5k, 4n7 -> 4.7n, 2M2 -> 2.2meg)
    if _INT_ONLY_RE.fullmatch(num):
        rkm_match = _RKM_TAIL_RE.fullmatch(tail)
        if rkm_match is not None:
            rkm = rkm_match.group("rkm")
            frac = rkm_match.group("frac")
            unit = rkm_match.group("unit")
            # Preserve JEDEC part numbers such as 1N4148, 2N7002, 2N2222
            if rkm == "N" and unit is None and len(frac) >= 3 and prefix != "C":
                return stripped
            if rkm in ("r", "R"):
                return f"{num}.{frac}"
            suffix = _map_si_suffix(rkm, unit, prefix)
            return f"{num}.{frac}{suffix}"

    # Scientific notation should not take an additional SI prefix
    if "e" in num.lower():
        return stripped

    # Standard SI prefix + optional unit (e.g., 10kΩ, 4.7M, 100nF, 10µH, 22pF)
    si_match = _SI_UNIT_TAIL_RE.fullmatch(tail)
    if si_match is not None:
        si = si_match.group("si")
        unit = si_match.group("unit")
        suffix = _map_si_suffix(si, unit, prefix)
        return f"{num}{suffix}"

    return stripped


def _format_spice_resistance(ohms: float) -> str:
    """Format a positive resistance in Ohms as a compact SPICE engineering value."""
    if ohms >= 1e6:
        return f"{round(ohms / 1e6, 12):g}meg"
    if ohms >= 1e3:
        return f"{round(ohms / 1e3, 12):g}k"
    if ohms >= 1.0:
        return f"{round(ohms, 12):g}"
    if ohms >= 1e-3:
        return f"{round(ohms * 1e3, 12):g}m"
    if ohms >= 1e-6:
        return f"{round(ohms * 1e6, 12):g}u"
    if ohms >= 1e-9:
        return f"{round(ohms * 1e9, 12):g}n"
    return f"{ohms:g}"


def _sanitize_spice_token(raw: str, fallback: str) -> str:
    """Convert raw text to a whitespace-free SPICE token."""
    cleaned = "_".join(raw.strip().split())
    return cleaned if cleaned else fallback


def _sanitize_designator_suffix(raw: str) -> str:
    """Sanitize a net name for use in a synthetic SPICE component designator."""
    sanitized = _NON_IDENT_RE.sub("_", raw.strip()).strip("_")
    return sanitized if sanitized else "GND_SEC"


def _build_default_model_card(prefix: str, model_name: str, hint_text: str) -> str:
    """Build a generic simulatable SPICE .MODEL card for an unbound D/Q/M part."""
    hint = hint_text.upper()
    if prefix == "D":
        if "LED" in hint:
            return f".MODEL {model_name} D(IS=1e-18 N=2.2 RS=5.0 BV=5.0)"
        if "SCHOTTKY" in hint or "5819" in hint or "BAT" in hint:
            return f".MODEL {model_name} D(IS=3e-5 N=1.08 RS=0.45 BV=40 IBV=1e-3)"
        if "ZENER" in hint or "BZX" in hint:
            return f".MODEL {model_name} D(IS=1e-14 N=1.0 RS=1.0 BV=5.1 IBV=5e-3)"
        return f".MODEL {model_name} D(IS=1e-14 N=1.0 RS=0.5 BV=100)"
    if prefix == "Q":
        if "PMOS" in hint:
            return f".MODEL {model_name} PMOS(VTO=-2.0 KP=0.3 RD=1.0 RS=0.5)"
        if "NMOS" in hint or "MOSFET" in hint or "2N7002" in hint:
            return f".MODEL {model_name} NMOS(VTO=2.0 KP=0.35 RD=1.5 RS=0.5)"
        if "PNP" in hint:
            return f".MODEL {model_name} PNP(IS=1e-14 BF=150 VAF=80 RB=10)"
        return f".MODEL {model_name} NPN(IS=1e-14 BF=200 VAF=80 RB=10)"
    # MOSFET (M*)
    if "PMOS" in hint or "P_CH" in hint or "PCH" in hint:
        return f".MODEL {model_name} PMOS(VTO=-2.0 KP=0.3 RD=1.0 RS=0.5)"
    return f".MODEL {model_name} NMOS(VTO=2.0 KP=0.35 RD=1.5 RS=0.5)"


def export_spice_netlist(
    netlist: NetlistData,
    lib_registry: LIB_LibrariesList | None = None,
    options: SpiceExportOptions | None = None,
) -> str:
    """Export a NetlistData object to a SPICE netlist with configurable ground handling and models."""
    if not isinstance(netlist, NetlistData):
        raise ValidationError("netlist must be a NetlistData instance")
    if options is None:
        opts = SpiceExportOptions()
    elif isinstance(options, SpiceExportOptions):
        opts = options
    else:
        raise ValidationError("options must be a SpiceExportOptions instance or None")

    secondary_grounds = (
        _BUILTIN_SECONDARY_GROUND_NAMES
        | {alias.strip().upper() for alias in opts.ground_aliases}
    ) - _PRIMARY_GROUND_NAMES

    star_tie_nodes: set[str] = set()
    pin_net_map: dict[tuple[str, str], str] = {}

    for net in netlist.nets:
        cleaned = net.net_name.strip()
        upper = cleaned.upper()
        if upper in _PRIMARY_GROUND_NAMES:
            spice_node = "0"
        elif opts.ground_mode == GroundTieMode.MERGE_ALL and upper in secondary_grounds:
            spice_node = "0"
        else:
            spice_node = cleaned.replace(" ", "_")
            if opts.ground_mode == GroundTieMode.STAR_TIE and upper in secondary_grounds:
                star_tie_nodes.add(spice_node)

        for node in net.nodes:
            pin_net_map[(node.component_uuid, node.pin_number)] = spice_node

    if opts.title is not None:
        title_line = opts.title if opts.title.startswith("*") else f"* {opts.title}"
    else:
        title_line = f"* {netlist.schematic_name}"

    model_lines: list[str] = []
    default_model_lines: list[str] = []
    card_lines: list[str] = []
    emitted_model_uuids: set[str] = set()
    emitted_model_names: set[str] = set()
    used_designators: set[str] = set()

    for comp in netlist.components:
        if comp.get("is_virtual", False):
            continue

        designator = str(comp["designator"])
        comp_uuid = str(comp["uuid"])
        pin_numbers = [str(p) for p in comp.get("pins", [])]
        sim_model = None

        if lib_registry is not None:
            try:
                dev = lib_registry.get_device(str(comp["device_uuid"]))
                if dev.simulation_model_uuid:
                    sim_model = lib_registry.get_simulation_model(dev.simulation_model_uuid)
                    if sim_model.uuid not in emitted_model_uuids:
                        emitted_model_uuids.add(sim_model.uuid)
                        if sim_model.model_type == "IBIS":
                            model_lines.append(f"* IBIS model omitted: {sim_model.name}")
                        else:
                            model_text = sim_model.spice_text.strip()
                            model_lines.append(model_text)
                            if sim_model.model_type == "SPICE_MODEL":
                                emitted_model_names.add(sim_model.name.upper())
                                for match in _MODEL_DECL_RE.finditer(model_text):
                                    emitted_model_names.add(match.group(1).upper())
            except NotFoundError:
                sim_model = None

        ordered_pins = (
            list(sim_model.pin_order)
            if sim_model is not None and sim_model.pin_order
            else pin_numbers
        )
        node_tokens = [
            pin_net_map.get((comp_uuid, pnum), f"NC_{designator}_{pnum}")
            for pnum in ordered_pins
        ]
        raw_value = str(comp.get("value") or comp.get("name") or "VAL")
        prefix = designator.strip().upper()[:1]

        if sim_model is not None and sim_model.model_type == "SPICE_SUBCKT":
            ref = designator if prefix == "X" else f"X_{designator}"
            used_designators.add(ref.upper())
            card_lines.append(f"{ref} {' '.join(node_tokens)} {sim_model.name}")
        elif sim_model is not None and sim_model.model_type == "SPICE_MODEL":
            used_designators.add(designator.upper())
            card_lines.append(f"{designator} {' '.join(node_tokens)} {sim_model.name}")
        elif prefix in _PASSIVE_PREFIXES:
            val_token = (
                normalize_spice_value(raw_value, designator_prefix=designator)
                if opts.normalize_values
                else raw_value
            )
            val_token = _sanitize_spice_token(val_token, "VAL")
            used_designators.add(designator.upper())
            card_lines.append(f"{designator} {' '.join(node_tokens)} {val_token}")
        elif prefix in _SEMICONDUCTOR_PREFIXES:
            fallback_name = f"{prefix}_DEFAULT"
            raw_model_source = str(comp.get("value") or comp.get("name") or "")
            model_name = _sanitize_spice_token(raw_model_source, fallback_name)
            used_designators.add(designator.upper())
            card_lines.append(f"{designator} {' '.join(node_tokens)} {model_name}")
            if opts.emit_default_models and model_name.upper() not in emitted_model_names:
                emitted_model_names.add(model_name.upper())
                hint = f"{comp.get('value', '')} {comp.get('name', '')}"
                default_model_lines.append(
                    _build_default_model_card(prefix, model_name, hint)
                )
        else:
            ref = designator if prefix == "X" else f"X_{designator}"
            val_token = _sanitize_spice_token(raw_value, "VAL")
            used_designators.add(ref.upper())
            card_lines.append(f"{ref} {' '.join(node_tokens)} {val_token}")

    tie_lines: list[str] = []
    if opts.ground_mode == GroundTieMode.STAR_TIE and star_tie_nodes:
        tie_val = _format_spice_resistance(opts.star_tie_resistance_ohm)
        for sec_node in sorted(star_tie_nodes):
            base_ref = f"R_TIE_{_sanitize_designator_suffix(sec_node)}"
            ref = base_ref
            suffix_idx = 1
            while ref.upper() in used_designators:
                ref = f"{base_ref}_{suffix_idx}"
                suffix_idx += 1
            used_designators.add(ref.upper())
            tie_lines.append(f"{ref} {sec_node} 0 {tie_val}")

    lines: list[str] = [title_line]
    lines.extend(model_lines)
    lines.extend(default_model_lines)
    lines.extend(card_lines)
    lines.extend(tie_lines)
    lines.extend(opts.analyses)
    lines.append(".END")
    return "\n".join(lines) + "\n"


def _strip_inline_comment(line: str) -> str:
    """Remove trailing inline SPICE comment starting with ';'."""
    idx = line.find(";")
    if idx != -1:
        return line[:idx]
    return line


def _join_logical_lines(raw_lines: list[str]) -> list[tuple[int, str]]:
    """Combine SPICE '+' continuation lines into (start_line_number, text) statements."""
    statements: list[tuple[int, str]] = []
    for line_no, raw in enumerate(raw_lines, start=1):
        if line_no == 1:
            statements.append((1, raw))
            continue
        stripped = raw.strip()
        if not stripped or stripped.startswith("*"):
            continue
        if stripped.startswith("+") and statements and statements[-1][0] > 1:
            prev_line_no, prev_text = statements[-1]
            cont = _strip_inline_comment(stripped[1:]).strip()
            statements[-1] = (prev_line_no, f"{prev_text} {cont}".strip())
        else:
            cleaned = _strip_inline_comment(stripped).strip()
            if cleaned:
                statements.append((line_no, cleaned))
    return statements


def _positional_tokens_before_params(tokens: list[str]) -> list[str]:
    """Return positional SPICE tokens before key=value parameters or PARAMS:/OFF keywords."""
    positional: list[str] = []
    for idx, tok in enumerate(tokens):
        if idx > 0 and ("=" in tok or tok.upper() in ("PARAMS:", "OFF")):
            break
        positional.append(tok)
    return positional


def _looks_numeric(token: str) -> bool:
    """Return True if token parses as a SPICE numeric literal."""
    return bool(_NUMERIC_TOKEN_RE.fullmatch(token))


def _extract_card_nodes_and_refs(
    tokens: list[str],
    defined_models_upper: set[str],
) -> tuple[list[str], str | None, str | None]:
    """Extract (node_list, subckt_ref, model_ref) from a SPICE component card."""
    designator = tokens[0]
    prefix = designator[0].upper()

    if prefix == "X":
        pos = _positional_tokens_before_params(tokens)
        if len(pos) < 3:
            return pos[1:], "", None
        return pos[1:-1], pos[-1], None

    if prefix == "D":
        pos = _positional_tokens_before_params(tokens)
        if len(pos) < 4:
            return pos[1:3], None, ""
        return pos[1:3], None, pos[3]

    if prefix in ("Q", "M"):
        pos = _positional_tokens_before_params(tokens)
        if len(pos) < 5:
            return pos[1:], None, ""
        if len(pos) == 5:
            return pos[1:4], None, pos[4]
        # 6+ tokens: either 3 nodes + model + area/extra, or 4 nodes + model [+ area]
        if pos[4].upper() in defined_models_upper:
            return pos[1:4], None, pos[4]
        if pos[5].upper() in defined_models_upper:
            return pos[1:5], None, pos[5]
        if len(pos) == 6 and _looks_numeric(pos[5]):
            return pos[1:4], None, pos[4]
        if len(pos) >= 7 and _looks_numeric(pos[6]):
            return pos[1:5], None, pos[5]
        return pos[1:5], None, pos[5]

    if prefix in ("R", "C", "L", "V", "I"):
        return tokens[1:3], None, None

    if prefix in ("E", "G", "S"):
        return tokens[1:5], None, None

    if prefix == "J":
        pos = _positional_tokens_before_params(tokens)
        if len(pos) < 5:
            return pos[1:4], None, None
        return pos[1:4], None, None

    return tokens[1:-1] if len(tokens) >= 3 else tokens[1:], None, None


def validate_spice_netlist(spice_text: str) -> SpiceValidationReport:
    """Structurally validate a SPICE netlist deck and report errors/warnings.

    Diagnostic codes:
    - SPICE001 (ERROR): Missing reference ground node '0'.
    - SPICE002 (ERROR): Duplicate component designator within the same scope.
    - SPICE003 (ERROR): Unresolved .SUBCKT reference on an X* instance card.
    - SPICE004 (ERROR): Unresolved .MODEL reference on a D/Q/M component card.
    - SPICE005 (WARNING): Dangling NC_* unconnected pin node.
    - SPICE006 (ERROR): Missing or invalid title line.
    - SPICE007 (ERROR): Missing .END directive.
    - SPICE008 (ERROR): Unbalanced or mismatched .SUBCKT / .ENDS block.
    """
    if not isinstance(spice_text, str):
        raise ValidationError(
            f"spice_text must be a string, got {type(spice_text).__name__}"
        )

    raw_lines = spice_text.splitlines()
    issues: list[SpiceValidationIssue] = []

    if not raw_lines or not raw_lines[0].strip():
        issues.append(
            SpiceValidationIssue(
                code="SPICE006",
                severity="ERROR",
                message="SPICE netlist is missing a non-empty title line on line 1",
                line=1 if raw_lines else None,
            )
        )
    elif raw_lines[0].strip().startswith("."):
        issues.append(
            SpiceValidationIssue(
                code="SPICE006",
                severity="ERROR",
                message=(
                    f"Line 1 must be a title line, not SPICE directive "
                    f"'{raw_lines[0].strip().split()[0]}'"
                ),
                line=1,
            )
        )

    statements = _join_logical_lines(raw_lines)
    body_statements = [(ln, text) for ln, text in statements if ln > 1]

    # Pass 1: track .END, .SUBCKT/.ENDS balance, and collect all .MODEL / .SUBCKT definitions
    has_end = False
    model_names: list[str] = []
    defined_models_upper: set[str] = set()
    subckt_names: list[str] = []
    defined_subckts_upper: set[str] = set()
    subckt_stack: list[tuple[str, int]] = []
    active_statements: list[tuple[int, str, str | None]] = []

    for line_no, stmt in body_statements:
        tokens = stmt.split()
        if not tokens:
            continue
        head = tokens[0].upper()

        if head == ".END":
            has_end = True
            break

        if head == ".SUBCKT":
            if len(tokens) < 2:
                issues.append(
                    SpiceValidationIssue(
                        code="SPICE008",
                        severity="ERROR",
                        message=".SUBCKT directive is missing a subcircuit name",
                        line=line_no,
                    )
                )
                subckt_stack.append(("", line_no))
            else:
                sname = tokens[1]
                if sname.upper() not in defined_subckts_upper:
                    defined_subckts_upper.add(sname.upper())
                    subckt_names.append(sname)
                subckt_stack.append((sname, line_no))
            continue

        if head == ".ENDS":
            if not subckt_stack:
                issues.append(
                    SpiceValidationIssue(
                        code="SPICE008",
                        severity="ERROR",
                        message="Unexpected '.ENDS' without matching '.SUBCKT'",
                        line=line_no,
                    )
                )
            else:
                open_name, _ = subckt_stack.pop()
                if len(tokens) >= 2 and open_name and tokens[1].upper() != open_name.upper():
                    issues.append(
                        SpiceValidationIssue(
                            code="SPICE008",
                            severity="ERROR",
                            message=(
                                f"Mismatched '.ENDS {tokens[1]}' for open "
                                f"'.SUBCKT {open_name}'"
                            ),
                            line=line_no,
                        )
                    )
            continue

        if head == ".MODEL":
            if len(tokens) >= 2:
                mname = tokens[1].split("(")[0]
                if mname and mname.upper() not in defined_models_upper:
                    defined_models_upper.add(mname.upper())
                    model_names.append(mname)
            continue

        if head.startswith("."):
            continue

        scope_id = f"subckt:{subckt_stack[-1][0].upper()}:{subckt_stack[-1][1]}" if subckt_stack else None
        active_statements.append((line_no, stmt, scope_id))

    for open_name, open_line in reversed(subckt_stack):
        label = open_name if open_name else "<unnamed>"
        issues.append(
            SpiceValidationIssue(
                code="SPICE008",
                severity="ERROR",
                message=f"Unclosed '.SUBCKT {label}' missing matching '.ENDS'",
                line=open_line,
            )
        )

    if not has_end:
        issues.append(
            SpiceValidationIssue(
                code="SPICE007",
                severity="ERROR",
                message="SPICE netlist is missing terminating '.END' directive",
                line=len(raw_lines) if raw_lines else None,
            )
        )

    # Pass 2: validate component cards, scopes, references, ground node 0, and NC_* pins
    component_count = 0
    top_level_nodes: set[str] = set()
    seen_designators_by_scope: dict[str | None, dict[str, int]] = {}

    for line_no, stmt, scope_id in active_statements:
        tokens = stmt.split()
        if not tokens:
            continue
        designator = tokens[0]
        is_top_level = scope_id is None
        if is_top_level:
            component_count += 1

        scope_seen = seen_designators_by_scope.setdefault(scope_id, {})
        des_key = designator.upper()
        if des_key in scope_seen:
            issues.append(
                SpiceValidationIssue(
                    code="SPICE002",
                    severity="ERROR",
                    message=(
                        f"Duplicate component designator '{designator}' "
                        f"(first defined at line {scope_seen[des_key]})"
                    ),
                    line=line_no,
                )
            )
        else:
            scope_seen[des_key] = line_no

        nodes, subckt_ref, model_ref = _extract_card_nodes_and_refs(
            tokens, defined_models_upper
        )

        if is_top_level:
            for node in nodes:
                top_level_nodes.add(node)
                if node.upper().startswith("NC_"):
                    issues.append(
                        SpiceValidationIssue(
                            code="SPICE005",
                            severity="WARNING",
                            message=(
                                f"Dangling unconnected pin node '{node}' on "
                                f"component '{designator}'"
                            ),
                            line=line_no,
                        )
                    )

        if subckt_ref is not None:
            if not subckt_ref or subckt_ref.upper() not in defined_subckts_upper:
                issues.append(
                    SpiceValidationIssue(
                        code="SPICE003",
                        severity="ERROR",
                        message=(
                            f"Unresolved .SUBCKT reference '{subckt_ref}' on "
                            f"instance '{designator}'"
                        ),
                        line=line_no,
                    )
                )

        if model_ref is not None:
            if not model_ref or model_ref.upper() not in defined_models_upper:
                issues.append(
                    SpiceValidationIssue(
                        code="SPICE004",
                        severity="ERROR",
                        message=(
                            f"Unresolved .MODEL reference '{model_ref}' on "
                            f"component '{designator}'"
                        ),
                        line=line_no,
                    )
                )

    has_ground_node = "0" in top_level_nodes
    if not has_ground_node:
        issues.append(
            SpiceValidationIssue(
                code="SPICE001",
                severity="ERROR",
                message="SPICE netlist is missing reference ground node '0'",
                line=None,
            )
        )

    valid = not any(issue.severity == "ERROR" for issue in issues)
    return SpiceValidationReport(
        valid=valid,
        has_ground_node=has_ground_node,
        component_count=component_count,
        model_names=model_names,
        subckt_names=subckt_names,
        issues=issues,
    )
