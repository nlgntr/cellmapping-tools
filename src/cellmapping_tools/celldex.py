"""Formatting and structural validation helpers for CellDex (`.cdx`) files.

This is an independent Python implementation targeting the CellDex text format
(`celldex 1`) and standard 3GPP cell-identifier ranges.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

NCI_BITS = 36
COORDINATE_DECIMALS = 7

# Standard 3GPP identifier and RF channel bounds.
_GNB_MIN_BITS = 22
_GNB_MAX_BITS = 32
_MAX_LAT = 90.0
_MAX_LON = 180.0
_MAX_U16 = 65_535
_MAX_BAND = 1024
_MAX_AZIMUTH = 359

_GSM_BANDS_MHZ = frozenset({450, 480, 750, 850, 900, 1800, 1900})
_CHANNEL_LIMITS: dict[str, int] = {
    "gsm": 1023,
    "umts": 16_383,
    "lte": 262_143,
    "nr": 3_279_165,
}
_NR_MAX_NCI = (1 << NCI_BITS) - 1
_NR_MAX_TAC = (1 << 24) - 1
_NR_MAX_PCI = 1007
_LTE_MAX_ENB = (1 << 20) - 1
_LTE_MAX_CID = (1 << 8) - 1
_LTE_MAX_PCI = 503
_UMTS_MAX_RNC = (1 << 12) - 1
_UMTS_MAX_PSC = 511
_GSM_MAX_BSIC = 63

_PLMN_RE = re.compile(r"^\d{5,6}$")
_UINT_RE = re.compile(r"^\d{1,18}$")
_COORD_RE = re.compile(r"^-?(?:\d+(?:\.\d*)?|\.\d+)$")
_ESCAPE_MAP = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t"}


@dataclass(frozen=True)
class ValidationStats:
    """Summary counts returned by `validate_celldex`."""

    net_count: int
    site_count: int
    cell_count: int
    nr_count: int
    lte_count: int
    other_rat_count: int
    az_count: int
    skipped_lines: int
    cells_by_plmn: dict[str, int]
    sites_by_plmn: dict[str, int]


def format_coordinate(value: float) -> str:
    """Format a decimal coordinate to at most 7 fractional digits without trailing zeros."""
    text = f"{value:.{COORDINATE_DECIMALS}f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def quote_celldex_string(text: str) -> str:
    """Return `text` wrapped in double quotes with CellDex backslash escapes."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    escaped = "".join(_ESCAPE_MAP.get(ch, ch) for ch in normalized)
    return f'"{escaped}"'


def _split_line(line: str) -> list[str] | None:
    """Tokenize a single CellDex line using stdlib `shlex`, ignoring `#` comments."""
    lexer = shlex.shlex(line, posix=True)
    lexer.quotes = '"'
    lexer.commenters = "#"
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return None


def _split_kv(tokens: list[str]) -> tuple[list[str], dict[str, str]]:
    """Separate positional tokens from lowercase-keyed `key=value` options."""
    positional: list[str] = []
    options: dict[str, str] = {}
    for tok in tokens:
        if "=" in tok:
            key, val = tok.split("=", 1)
            if key:
                options[key.lower()] = val
                continue
        positional.append(tok)
    return positional, options


def _parse_uint(value: str, upper: int) -> int:
    """Parse a non-negative integer and ensure it does not exceed `upper`."""
    if not _UINT_RE.match(value):
        raise ValueError(f"Expected non-negative integer, got {value!r}")
    num = int(value)
    if num > upper:
        raise ValueError(f"Value {num} exceeds maximum {upper}")
    return num


def _parse_opt_uint(value: str | None, upper: int) -> int | None:
    """Parse an optional non-negative integer, treating blank or `-` as missing."""
    if value is None or value == "" or value == "-":
        return None
    return _parse_uint(value, upper)


def _parse_pair(text: str, max_left: int, max_right: int) -> tuple[int, int]:
    """Parse a `node/cell` identifier pair and validate both bounds."""
    if "/" not in text:
        raise ValueError(f"Expected node/cell pair, got {text!r}")
    left, right = text.split("/", 1)
    return _parse_uint(left, max_left), _parse_uint(right, max_right)


def _validate_coord(text: str, limit: float) -> None:
    """Ensure a coordinate token is a valid decimal number within `[-limit, limit]`."""
    if not _COORD_RE.match(text) or abs(float(text)) > limit:
        raise ValueError(f"Invalid coordinate: {text!r}")


def _validate_gnb_bits(value: str | None) -> int | None:
    """Validate an optional NR gNB ID bit length (`22..32`)."""
    bits = _parse_opt_uint(value, _GNB_MAX_BITS)
    if bits is not None and bits < _GNB_MIN_BITS:
        raise ValueError(f"gNB bit length {bits} is below {_GNB_MIN_BITS}")
    return bits


def _validate_bands(rat: str, raw_band: str) -> None:
    """Validate comma-separated band entries for the given RAT."""
    for part in raw_band.split(","):
        token = part.strip()
        if rat == "gsm":
            if not _UINT_RE.match(token) or int(token) not in _GSM_BANDS_MHZ:
                raise ValueError(f"Invalid GSM band: {token!r}")
        else:
            band_num = _parse_uint(token, _MAX_BAND)
            if band_num < 1:
                raise ValueError(f"Band must be >= 1, got {band_num}")


def _validate_extra_plmns(raw_plmns: str) -> None:
    """Validate comma-separated secondary PLMN codes."""
    for part in raw_plmns.split(","):
        if not _PLMN_RE.match(part.strip()):
            raise ValueError(f"Invalid PLMN: {part!r}")


def _validate_cell(
    rat: str,
    args: list[str],
    options: dict[str, str],
    site_plmn: str,
    gnb_bits_by_plmn: dict[str, int],
) -> tuple[bool, bool]:
    """Validate one cell record and return `(counted, has_azimuth)`."""
    flags = {tok.lower() for tok in args[2:]}
    if "deleted" in flags:
        return False, False

    if len(args) >= 2:
        identity = args[1]
    elif rat == "nr" and "nci" in options:
        identity = "-"
    else:
        raise ValueError("Missing cell identifier")

    raw_band = options.get("band")
    if raw_band and raw_band != "-":
        _validate_bands(rat, raw_band)

    raw_plmns = options.get("plmns")
    if raw_plmns and raw_plmns != "-":
        _validate_extra_plmns(raw_plmns)

    has_az = False
    raw_az = options.get("az")
    if raw_az and raw_az != "-":
        if raw_az.lower() != "omni":
            _parse_uint(raw_az, _MAX_AZIMUTH)
        has_az = True

    channel = _parse_opt_uint(options.get("ch"), _CHANNEL_LIMITS[rat])

    if rat == "gsm":
        _parse_opt_uint(options.get("bsic"), _GSM_MAX_BSIC)
        if identity == "-":
            return False, has_az
        _parse_pair(identity, _MAX_U16, _MAX_U16)
        return True, has_az

    if rat == "umts":
        _parse_opt_uint(options.get("psc"), _UMTS_MAX_PSC)
        _parse_opt_uint(options.get("lac"), _MAX_U16)
        if identity == "-":
            return False, has_az
        _parse_pair(identity, _UMTS_MAX_RNC, _MAX_U16)
        return True, has_az

    if rat == "lte":
        _parse_opt_uint(options.get("tac"), _MAX_U16)
        _parse_opt_uint(options.get("pci"), _LTE_MAX_PCI)
        if identity == "-":
            return False, has_az
        _parse_pair(identity, _LTE_MAX_ENB, _LTE_MAX_CID)
        return True, has_az

    # NR record
    _parse_opt_uint(options.get("tac"), _NR_MAX_TAC)
    pci = _parse_opt_uint(options.get("pci"), _NR_MAX_PCI)
    nci = _parse_opt_uint(options.get("nci"), _NR_MAX_NCI)
    gnb_bits = _validate_gnb_bits(options.get("gnb")) or gnb_bits_by_plmn.get(site_plmn)

    if identity != "-":
        if gnb_bits is None:
            raise ValueError(f"Missing gNB bit length for NR cell under PLMN {site_plmn}")
        cell_bits = NCI_BITS - gnb_bits
        gnb_id, cell_id = _parse_pair(identity, (1 << gnb_bits) - 1, (1 << cell_bits) - 1)
        computed_nci = (gnb_id << cell_bits) | cell_id
        if nci is not None and nci != computed_nci:
            raise ValueError(f"NR NCI {nci} does not match {identity}")
        nci = computed_nci

    if nci is None and not ("nsa" in flags and pci is not None and channel is not None):
        return False, has_az
    return True, has_az


def validate_celldex(text: str) -> ValidationStats:
    """Validate a CellDex (`celldex 1`) document and return summary statistics.

    Raises:
        ValueError: If the document is empty or lacks a valid `celldex 1` header line.
    """
    lines = text.splitlines()
    header_idx: int | None = None

    for idx, line in enumerate(lines):
        tokens = _split_line(line)
        if tokens is not None and not tokens:
            continue
        if tokens is not None and len(tokens) >= 2 and tokens[0] == "celldex" and tokens[1] == "1":
            header_idx = idx
            break
        raise ValueError(f"Missing or invalid celldex 1 header on line {idx + 1}: {line!r}")

    if header_idx is None:
        raise ValueError("Empty celldex input; missing 'celldex 1' header")

    parsed_body = [(line, _split_line(line)) for line in lines[header_idx + 1 :]]

    # First pass: gather per-PLMN NR gNB bit lengths from `net` declarations.
    gnb_bits_by_plmn: dict[str, int] = {}
    net_count = 0
    skipped = 0

    for _, tokens in parsed_body:
        if not tokens or tokens[0].lower() != "net":
            continue
        try:
            args, options = _split_kv(tokens)
            if len(args) < 2 or not _PLMN_RE.match(args[1]):
                raise ValueError("Invalid net PLMN")
            plmn = args[1]
            gnb_bits = _validate_gnb_bits(options.get("gnb"))
            if gnb_bits is not None:
                existing = gnb_bits_by_plmn.get(plmn)
                if existing is not None and existing != gnb_bits:
                    raise ValueError(f"Conflicting gNB bit length for PLMN {plmn}")
                gnb_bits_by_plmn[plmn] = gnb_bits
            net_count += 1
        except ValueError:
            skipped += 1

    # Second pass: validate `site` blocks and their nested cell records.
    site_count = 0
    cell_count = 0
    nr_count = 0
    lte_count = 0
    other_rat_count = 0
    az_count = 0
    cells_by_plmn: dict[str, int] = {}
    sites_by_plmn: dict[str, int] = {}

    current_plmn: str | None = None
    in_invalid_site = False
    site_recorded = False

    for raw_line, tokens in parsed_body:
        if tokens is not None and not tokens:
            continue

        if tokens is None:
            stripped = raw_line.lstrip()
            first = stripped.split(None, 1)[0].lower() if stripped else ""
            if first == "site":
                current_plmn = None
                in_invalid_site = True
                site_recorded = False
            skipped += 1
            continue

        keyword = tokens[0].lower()
        if keyword == "site":
            try:
                args, _ = _split_kv(tokens)
                if len(args) < 4:
                    raise ValueError("Site line requires PLMN, latitude, and longitude")
                plmn_raw, lat_raw, lon_raw = args[1], args[2], args[3]
                plmn = None if plmn_raw == "-" else plmn_raw
                if plmn is not None and not _PLMN_RE.match(plmn):
                    raise ValueError(f"Invalid site PLMN: {plmn!r}")
                if lat_raw != "-" or lon_raw != "-":
                    _validate_coord(lat_raw, _MAX_LAT)
                    _validate_coord(lon_raw, _MAX_LON)
                current_plmn = plmn
                in_invalid_site = False
                site_recorded = False
                site_count += 1
            except ValueError:
                current_plmn = None
                in_invalid_site = True
                site_recorded = False
                skipped += 1
            continue

        if keyword not in _CHANNEL_LIMITS:
            continue

        if current_plmn is None:
            if in_invalid_site:
                skipped += 1
            continue

        try:
            args, options = _split_kv(tokens)
            counted, has_az = _validate_cell(
                keyword, args, options, current_plmn, gnb_bits_by_plmn
            )
            if not counted:
                continue
            cell_count += 1
            if has_az:
                az_count += 1
            if keyword == "nr":
                nr_count += 1
            elif keyword == "lte":
                lte_count += 1
            else:
                other_rat_count += 1
            cells_by_plmn[current_plmn] = cells_by_plmn.get(current_plmn, 0) + 1
            if not site_recorded:
                sites_by_plmn[current_plmn] = sites_by_plmn.get(current_plmn, 0) + 1
                site_recorded = True
        except ValueError:
            skipped += 1

    return ValidationStats(
        net_count=net_count,
        site_count=site_count,
        cell_count=cell_count,
        nr_count=nr_count,
        lte_count=lte_count,
        other_rat_count=other_rat_count,
        az_count=az_count,
        skipped_lines=skipped,
        cells_by_plmn=cells_by_plmn,
        sites_by_plmn=sites_by_plmn,
    )
