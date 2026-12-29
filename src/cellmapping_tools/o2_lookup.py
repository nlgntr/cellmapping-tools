"""CLI helper to convert O₂ UK cell IDs to hex and look up exact GPS coordinates.

Queries O₂ UK's public SpatialBuzz coverage checker geocode endpoint using
`cell:<HEX>` (uppercase hex without leading zeros for full 28-bit LTE ECI or
36-bit NR NCI) or bare 6-digit zero-padded O₂/TEF CSR IDs (`csr:<id>` -> `004870`),
and returns exact WGS84 coordinates, the O₂/CTIL CSR site ID, and an optional
OpenStreetMap Nominatim label when `--reverse-geocode` is set.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from cellmapping_tools import __version__
from cellmapping_tools.celldex import (
    NCI_BITS,
    format_coordinate,
    quote_celldex_string,
    validate_celldex,
)
from cellmapping_tools.nominatim import NominatimReverseGeocoder

O2_API_BASE = "https://o2-uk.spatialbuzz.net/api"
O2_API_DATE = "2010-11-22"
O2_CUSTOMER = "68AA7B45"
O2_SUB_CUSTOMER = "9A7459E6"
O2_CUSTOMER_ENC = "e1kGKHRsWmAyeyR6VXJQBhgxEy57I3gjcyo"
GEOCODE_TOKEN_INDEX = 11
DEFAULT_GNB_BITS = 22
USER_AGENT = "Mozilla/5.0"

_SITE_HEADER_RE = re.compile(r"^site\s+(\S+)(?:\s+(\S+)\s+(\S+)(?:\s+(.*))?)?$")


@dataclass(frozen=True)
class ParsedCell:
    """Normalized O₂ UK cell or CSR identifier ready for coverage-checker lookup."""

    spec: str
    rat: str  # "LTE", "NR", "CSR", or "RAW"
    full_id: int
    hex_query: str  # e.g. "cell:845B36E" or "004870"


@dataclass(frozen=True)
class LookupResult:
    """Result returned by O₂ coverage checker for a single cell."""

    spec: str
    rat: str
    full_id: int
    hex_query: str
    found: bool
    lat: float | None = None
    lon: float | None = None
    csr_id: str | None = None
    label: str | None = None


@dataclass(frozen=True)
class MovedSiteInfo:
    """Details for an existing O₂ site whose SpatialBuzz pin shifted >100 m."""

    line_no: int
    cell_spec: str
    old_lat: float
    old_lon: float
    new_lat: float
    new_lon: float
    shift_m: float
    existing_tail: str
    label: str | None
    csr_id: str | None


@dataclass
class UpdateCdxStats:
    """Summary counters produced when updating O₂ (`23410`) sites in a `.cdx` file."""

    cdx_path: str
    output_path: str
    total_o2_sites: int = 0
    updated_existing: int = 0
    relabeled_existing: int = 0
    newly_located: int = 0
    not_found_kept: int = 0
    skipped_no_cell_id: int = 0
    queries_made: int = 0
    max_shift_m: float = 0.0
    median_shift_m: float = 0.0
    input_skipped_lines: int = 0
    output_skipped_lines: int = 0
    moved_sites: list[MovedSiteInfo] = field(default_factory=list)
    not_found_sites: list[tuple[int, str, str]] = field(default_factory=list)


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in meters between two WGS84 points."""
    earth_radius_m = 6_371_000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    return 2.0 * earth_radius_m * math.asin(min(1.0, math.sqrt(a)))


def parse_cell_spec(
    spec: str,
    rat: str = "auto",
    gnb_bits: int = DEFAULT_GNB_BITS,
) -> ParsedCell:
    """Parse an O₂ cell or CSR specification into an identifier and SpatialBuzz query.

    Supported formats:
      - `lte:<enbid>/<clid>` (28-bit ECI)
      - `nr:<gnbid>/<clid>`  (36-bit NCI with `gnb_bits`-bit gNB ID)
      - `<node>/<clid>`      (`auto` infers `NR` if `clid > 255` else `LTE`)
      - `<decimal_full_id>`  (e.g. `138785646`)
      - `0x<hex>` or `cell:<hex>` (leading zeros stripped, uppercased)
      - `csr:<id>` (e.g. `csr:4870`, `csr:004870`, `csr:CSR004870` -> 6-digit O₂/TEF CSR)

    Note:
        O₂/TEF CSR IDs are a separate namespace from Vodafone `VF` site IDs and
        should not be assumed to match Vodafone site numbers.
    """
    raw = spec.strip()
    if not raw:
        raise ValueError("Empty cell specification")

    rat_norm = rat.strip().upper()
    if rat_norm not in ("AUTO", "LTE", "NR"):
        raise ValueError(f"Unsupported RAT {rat!r}; expected auto, lte, or nr")

    if not (22 <= gnb_bits <= 32):
        raise ValueError(f"Invalid gnb_bits={gnb_bits}; expected 22..32")

    lower = raw.lower()
    if lower.startswith("cell:"):
        hex_part = raw[5:].strip()
        if not re.fullmatch(r"[0-9a-fA-F]+", hex_part):
            raise ValueError(f"Invalid hex cell specification: {spec!r}")
        full_id = int(hex_part, 16)
        if full_id <= 0:
            raise ValueError(f"Cell ID must be positive: {spec!r}")
        return ParsedCell(
            spec=raw,
            rat="RAW" if rat_norm == "AUTO" else rat_norm,
            full_id=full_id,
            hex_query=f"cell:{full_id:X}",
        )

    if lower.startswith("0x"):
        hex_part = raw[2:].strip()
        if not re.fullmatch(r"[0-9a-fA-F]+", hex_part):
            raise ValueError(f"Invalid hex cell specification: {spec!r}")
        full_id = int(hex_part, 16)
        if full_id <= 0:
            raise ValueError(f"Cell ID must be positive: {spec!r}")
        return ParsedCell(
            spec=raw,
            rat="RAW" if rat_norm == "AUTO" else rat_norm,
            full_id=full_id,
            hex_query=f"cell:{full_id:X}",
        )

    if lower.startswith("csr:"):
        csr_part = raw[4:].strip()
        if csr_part.lower().startswith("csr"):
            csr_part = csr_part[3:].strip()
        if not re.fullmatch(r"\d{1,6}", csr_part):
            raise ValueError(f"Invalid CSR specification: {spec!r}")
        csr_num = int(csr_part)
        if csr_num <= 0:
            raise ValueError(f"Invalid CSR specification: {spec!r}")
        csr_query = f"{csr_num:06d}"
        return ParsedCell(
            spec=raw,
            rat="CSR",
            full_id=csr_num,
            hex_query=csr_query,
        )

    # Optional explicit prefix: "lte:542131/110" or "nr:9903/10702"
    body = raw
    if ":" in raw:
        prefix, body = raw.split(":", 1)
        pref_up = prefix.strip().upper()
        if pref_up not in ("LTE", "NR"):
            raise ValueError(f"Unknown cell prefix {prefix!r} in {spec!r}")
        rat_norm = pref_up

    if "/" in body:
        left_s, right_s = body.split("/", 1)
        try:
            node_id = int(left_s.strip())
            clid = int(right_s.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid node/clid pair in {spec!r}") from exc
        if node_id <= 0 or clid < 0:
            raise ValueError(f"Invalid negative/zero node or clid in {spec!r}")

        effective_rat = rat_norm
        if effective_rat == "AUTO":
            effective_rat = "NR" if clid > 255 else "LTE"

        if effective_rat == "LTE":
            if node_id > 1_048_575 or clid > 255:
                raise ValueError(f"LTE eNB/CID out of range in {spec!r}")
            full_id = (node_id << 8) | clid
        else:
            cell_bits = int(NCI_BITS) - gnb_bits
            if node_id >= (1 << gnb_bits) or clid >= (1 << cell_bits):
                raise ValueError(f"NR gNB/CID out of range for gnb={gnb_bits} in {spec!r}")
            full_id = (node_id << cell_bits) | clid

        return ParsedCell(
            spec=raw,
            rat=effective_rat,
            full_id=full_id,
            hex_query=f"cell:{full_id:X}",
        )

    # Plain decimal full ECI/NCI
    if not re.fullmatch(r"\d+", body.strip()):
        raise ValueError(f"Unrecognized cell specification: {spec!r}")
    full_id = int(body.strip())
    if full_id <= 0:
        raise ValueError(f"Cell ID must be positive: {spec!r}")
    return ParsedCell(
        spec=raw,
        rat="RAW" if rat_norm == "AUTO" else rat_norm,
        full_id=full_id,
        hex_query=f"cell:{full_id:X}",
    )


def custom_encode_uri_component(text: str) -> str:
    """Encode an address string matching SpatialBuzz's JS `urlEncodeAddress`."""
    slashed = text.replace("/", "0bz02")
    encoded = urllib.parse.quote(slashed, safe="!'()*-._~")
    for ch, rep in (
        ("!", "%21"),
        ("'", "%27"),
        ("(", "%28"),
        (")", "%29"),
        ("*", "%2A"),
        ("-", "%2D"),
        (".", "%2E"),
        ("_", "%5F"),
        ("~", "%7E"),
    ):
        encoded = encoded.replace(ch, rep)
    return encoded


def build_signed_geocode_url(
    query: str,
    token: str,
    session_id: str | None = None,
    api_base: str = O2_API_BASE,
    customer: str = O2_CUSTOMER,
    sub_customer: str = O2_SUB_CUSTOMER,
    customer_enc: str = O2_CUSTOMER_ENC,
) -> str:
    """Build a CRC32-signed SpatialBuzz forward-geocode URL."""
    encoded_q = custom_encode_uri_component(query)
    path = f"/geocode/{O2_API_DATE}/forward/address/{encoded_q}/customer/{customer_enc}/auth/{token}"
    sig_input = f":::{path}:::{customer}:::{sub_customer}:::"
    crc_val = zlib.crc32(sig_input.encode("utf-8")) & 0xFFFFFFFF
    sid = session_id or str(uuid.uuid4())
    return f"{api_base.rstrip('/')}{path}:::{crc_val:08X}?id={sid}"


def parse_geocode_response(
    parsed: ParsedCell,
    payload: dict[str, Any],
) -> LookupResult:
    """Parse a SpatialBuzz forward-geocode JSON response into a LookupResult."""
    not_found = str(payload.get("not_found", "True")).lower() == "true"
    result_count = int(payload.get("result_count") or 0)
    if not_found or result_count <= 0:
        return LookupResult(
            spec=parsed.spec,
            rat=parsed.rat,
            full_id=parsed.full_id,
            hex_query=parsed.hex_query,
            found=False,
        )

    results = payload.get("search_results") or []
    first = results[0] if results and isinstance(results[0], dict) else {}
    point = first.get("point") if isinstance(first.get("point"), dict) else {}
    lat = point.get("lat", payload.get("lat"))
    lon = point.get("lon", payload.get("lon"))
    if lat is None or lon is None or float(lat) <= -900 or float(lon) <= -900:
        return LookupResult(
            spec=parsed.spec,
            rat=parsed.rat,
            full_id=parsed.full_id,
            hex_query=parsed.hex_query,
            found=False,
        )

    lat_f = float(lat)
    lon_f = float(lon)
    csr_id = str(first["id"]) if first.get("id") is not None else None
    return LookupResult(
        spec=parsed.spec,
        rat=parsed.rat,
        full_id=parsed.full_id,
        hex_query=parsed.hex_query,
        found=True,
        lat=lat_f,
        lon=lon_f,
        csr_id=csr_id,
    )


class O2CoverageClient:
    """Minimal stdlib client for O₂ UK SpatialBuzz forward-geocode lookups."""

    def __init__(
        self,
        api_base: str = O2_API_BASE,
        timeout_s: float = 15.0,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.timeout_s = timeout_s
        self.session_id = str(uuid.uuid4())
        self._geocode_token: str | None = None

    def _get_json(self, url: str) -> dict[str, Any]:
        """Fetch JSON with bounded retries on transient HTTP/network failures."""
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
        )
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                last_err = err
                if err.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError) as err:
                last_err = err
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise
        assert last_err is not None
        raise last_err

    def _ensure_token(self) -> str:
        """Fetch and cache the SpatialBuzz geocode auth token."""
        if self._geocode_token is None:
            tok_url = f"{self.api_base}/maps/{O2_API_DATE}/tokens/customer/{O2_CUSTOMER_ENC}"
            data = self._get_json(tok_url)
            tokens = data.get("tokens")
            if not isinstance(tokens, list) or len(tokens) <= GEOCODE_TOKEN_INDEX:
                raise RuntimeError("Unexpected SpatialBuzz tokens response")
            self._geocode_token = str(tokens[GEOCODE_TOKEN_INDEX])
        return self._geocode_token

    def lookup_cell(self, parsed: ParsedCell) -> LookupResult:
        """Query SpatialBuzz for `parsed.hex_query` and return coordinates and CSR ID."""
        for auth_attempt in range(2):
            token = self._ensure_token()
            url = build_signed_geocode_url(
                parsed.hex_query,
                token=token,
                session_id=self.session_id,
                api_base=self.api_base,
            )
            try:
                payload = self._get_json(url)
                return parse_geocode_response(parsed, payload)
            except urllib.error.HTTPError as err:
                if err.code in (401, 403) and auth_attempt == 0:
                    # Token may have rotated; refresh once and retry.
                    self._geocode_token = None
                    continue
                raise
        raise RuntimeError(f"Failed O2 SpatialBuzz lookup for {parsed.spec}")


def extract_unconfirmed_o2_cells_from_cdx(
    cdx_path: Path,
    gnb_bits: int = DEFAULT_GNB_BITS,
) -> list[ParsedCell]:
    """Extract O₂ (`23410`) LTE and NR cells from coordinate-less sites in a `.cdx` file."""
    lines = cdx_path.read_text(encoding="utf-8").splitlines()
    cells: list[ParsedCell] = []
    seen: set[int] = set()
    in_unconfirmed_o2 = False

    for line in lines:
        m = _SITE_HEADER_RE.match(line)
        if m:
            plmn, lat_s, lon_s = m.group(1), m.group(2), m.group(3)
            has_coords = bool(lat_s and lon_s and lat_s != "-" and lon_s != "-")
            in_unconfirmed_o2 = plmn == "23410" and not has_coords
            continue

        if not in_unconfirmed_o2 or not line.startswith("  "):
            continue

        toks = line.split()
        if len(toks) < 2:
            continue
        rat_tok, ident = toks[0].lower(), toks[1]
        if rat_tok not in ("lte", "nr") or "/" not in ident:
            continue

        parsed = parse_cell_spec(f"{rat_tok}:{ident}", gnb_bits=gnb_bits)
        if parsed.full_id not in seen:
            seen.add(parsed.full_id)
            cells.append(parsed)

    return cells


def _collect_o2_candidates(
    cell_lines: list[str],
    gnb_bits: int = DEFAULT_GNB_BITS,
) -> list[ParsedCell]:
    """Order unique O₂ cells in a site block: one per node first, then remaining sectors."""
    primary: list[ParsedCell] = []
    secondary: list[ParsedCell] = []
    seen_nodes: set[tuple[str, str]] = set()
    seen_full_ids: set[int] = set()

    for line in cell_lines:
        toks = line.split()
        if len(toks) < 2:
            continue
        rat_tok, ident = toks[0].lower(), toks[1]
        if rat_tok not in ("lte", "nr") or "/" not in ident:
            continue
        try:
            parsed = parse_cell_spec(f"{rat_tok}:{ident}", gnb_bits=gnb_bits)
        except ValueError:
            continue
        if parsed.full_id in seen_full_ids:
            continue
        seen_full_ids.add(parsed.full_id)

        node_key = (rat_tok, ident.split("/", 1)[0])
        if node_key not in seen_nodes:
            seen_nodes.add(node_key)
            primary.append(parsed)
        else:
            secondary.append(parsed)

    return primary + secondary


def update_o2_sites_in_cdx(
    cdx_path: Path,
    client: Any,
    output_path: Path | None = None,
    gnb_bits: int = DEFAULT_GNB_BITS,
    delay_s: float = 0.2,
    relabel_threshold_m: float | None = 50.0,
    reverse_geocoder: Callable[[float, float], str | None] | None = None,
) -> UpdateCdxStats:
    """Update O₂ (`23410`) site coordinates in a `.cdx` file using O₂ SpatialBuzz lookups.

    When `relabel_threshold_m` is set, existing labels are refreshed if a site
    shifted by at least that distance in meters and a label is available (either
    returned on the lookup result or fetched lazily via `reverse_geocoder`).
    Unmatched or coordinate-less NSA-only (`nr -`) O₂ sites are left untouched.
    """
    raw_bytes = cdx_path.read_bytes()
    line_ending = "\r\n" if b"\r\n" in raw_bytes else "\n"
    trailing_newline = raw_bytes.endswith((b"\r\n", b"\n"))
    lines = raw_bytes.decode("utf-8").splitlines()

    input_stats = validate_celldex("\n".join(lines))
    dest_path = output_path or cdx_path
    stats = UpdateCdxStats(
        cdx_path=str(cdx_path),
        output_path=str(dest_path),
        input_skipped_lines=input_stats.skipped_lines,
    )

    out_lines: list[str] = []
    shifts_m: list[float] = []
    idx = 0
    total_lines = len(lines)

    while idx < total_lines:
        header_line = lines[idx]
        m = _SITE_HEADER_RE.match(header_line)
        if not m:
            out_lines.append(header_line)
            idx += 1
            continue

        header_line_no = idx + 1
        idx += 1
        child_lines: list[str] = []
        while idx < total_lines and lines[idx].startswith("  ") and lines[idx].strip():
            child_lines.append(lines[idx])
            idx += 1

        plmn, lat_s, lon_s, rest = m.group(1), m.group(2), m.group(3), m.group(4)
        if plmn != "23410":
            out_lines.append(header_line)
            out_lines.extend(child_lines)
            continue

        stats.total_o2_sites += 1
        old_lat: float | None = None
        old_lon: float | None = None
        if lat_s and lon_s and lat_s != "-" and lon_s != "-":
            try:
                old_lat = float(lat_s)
                old_lon = float(lon_s)
            except ValueError:
                old_lat = None
                old_lon = None
        existing_tail = rest.strip() if rest and rest.strip() else ""

        candidates = _collect_o2_candidates(child_lines, gnb_bits=gnb_bits)
        if not candidates:
            stats.skipped_no_cell_id += 1
            out_lines.append(header_line)
            out_lines.extend(child_lines)
            continue

        hit: LookupResult | None = None
        for cand in candidates:
            if stats.queries_made > 0 and delay_s > 0:
                time.sleep(delay_s)
            stats.queries_made += 1
            res = client.lookup_cell(cand)
            if res.found and res.lat is not None and res.lon is not None:
                hit = res
                break

        if hit is None or hit.lat is None or hit.lon is None:
            stats.not_found_kept += 1
            stats.not_found_sites.append(
                (header_line_no, candidates[0].spec, existing_tail)
            )
            out_lines.append(header_line)
            out_lines.extend(child_lines)
            continue

        new_lat_s = format_coordinate(hit.lat)
        new_lon_s = format_coordinate(hit.lon)
        target_tail = existing_tail
        resolved_label = hit.label

        if old_lat is not None and old_lon is not None:
            stats.updated_existing += 1
            shift_m = _haversine_m(old_lat, old_lon, hit.lat, hit.lon)
            shifts_m.append(shift_m)
            needs_label = (not existing_tail) or (
                relabel_threshold_m is not None and shift_m >= relabel_threshold_m
            )
            # Lazily query reverse geocoder only when a label is actually needed.
            if resolved_label is None and needs_label and reverse_geocoder is not None:
                resolved_label = reverse_geocoder(hit.lat, hit.lon)
            if (
                relabel_threshold_m is not None
                and shift_m >= relabel_threshold_m
                and resolved_label
            ):
                candidate_tail = quote_celldex_string(resolved_label)
                if candidate_tail != existing_tail:
                    stats.relabeled_existing += 1
                target_tail = candidate_tail
            elif not existing_tail and resolved_label:
                target_tail = quote_celldex_string(resolved_label)
            if shift_m > 100.0:
                stats.moved_sites.append(
                    MovedSiteInfo(
                        line_no=header_line_no,
                        cell_spec=hit.spec,
                        old_lat=old_lat,
                        old_lon=old_lon,
                        new_lat=hit.lat,
                        new_lon=hit.lon,
                        shift_m=shift_m,
                        existing_tail=existing_tail,
                        label=resolved_label,
                        csr_id=hit.csr_id,
                    )
                )
        else:
            stats.newly_located += 1
            if resolved_label is None and not target_tail and reverse_geocoder is not None:
                resolved_label = reverse_geocoder(hit.lat, hit.lon)
            if not target_tail and resolved_label:
                target_tail = quote_celldex_string(resolved_label)

        if target_tail:
            new_header = f"site 23410 {new_lat_s} {new_lon_s} {target_tail}"
        else:
            new_header = f"site 23410 {new_lat_s} {new_lon_s}"

        out_lines.append(new_header)
        out_lines.extend(child_lines)

    if shifts_m:
        stats.max_shift_m = max(shifts_m)
        stats.median_shift_m = statistics.median(shifts_m)

    rendered_norm = "\n".join(out_lines) + ("\n" if trailing_newline else "")
    output_stats = validate_celldex(rendered_norm)
    stats.output_skipped_lines = output_stats.skipped_lines

    if output_stats.skipped_lines > input_stats.skipped_lines:
        raise RuntimeError(
            f"Validation regression: skipped_lines increased from "
            f"{input_stats.skipped_lines} to {output_stats.skipped_lines}"
        )
    if (
        output_stats.site_count < input_stats.site_count
        or output_stats.cell_count < input_stats.cell_count
    ):
        raise RuntimeError(
            f"Validation regression: sites/cells dropped "
            f"({input_stats.site_count}->{output_stats.site_count}, "
            f"{input_stats.cell_count}->{output_stats.cell_count})"
        )

    rendered = line_ending.join(out_lines) + (line_ending if trailing_newline else "")
    dest_path.write_bytes(rendered.encode("utf-8"))
    return stats


def configure_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach O₂ lookup CLI arguments to an existing ArgumentParser."""
    parser.add_argument(
        "cells",
        nargs="*",
        help=(
            "Cell or CSR specs: e.g. lte:542131/110, nr:9903/10702, 138785646, "
            "0x845B36E, csr:4870, or csr:004870."
        ),
    )
    parser.add_argument(
        "--rat",
        choices=("auto", "lte", "nr"),
        default="auto",
        help="RAT to assume for bare `<node>/<clid>` specs (default: auto).",
    )
    parser.add_argument(
        "--gnb-bits",
        type=int,
        default=DEFAULT_GNB_BITS,
        help="gNB ID bit length for O₂ NR (default: 22).",
    )
    parser.add_argument(
        "--from-cdx",
        type=Path,
        default=None,
        help="Extract and look up all unconfirmed O₂ (23410) cells from a .cdx file.",
    )
    parser.add_argument(
        "--update-cdx",
        type=Path,
        default=None,
        help="Update all O₂ (23410) site coordinates in a .cdx file using O₂ SpatialBuzz.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output .cdx path for --update-cdx (defaults to updating in place).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.2,
        help="Delay in seconds between SpatialBuzz API calls (default: 0.2).",
    )
    parser.add_argument(
        "--relabel-threshold-m",
        type=float,
        default=50.0,
        help="Refresh existing site label if coordinates shift by at least this many meters (<=0 disables, default: 50.0).",
    )
    parser.add_argument(
        "--reverse-geocode",
        action="store_true",
        help="Opt-in reverse geocoding via OpenStreetMap Nominatim (UK-wide, rate-limited to ~1 req/s).",
    )
    parser.add_argument(
        "--no-query",
        action="store_true",
        help="Offline mode: print `cell:<HEX>` queries only without querying O₂.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output results as JSON.",
    )
    return parser


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    """Build the standalone `o2-cell-lookup` argument parser."""
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Convert O₂ UK cell IDs to hex (or zero-padded csr:<id> queries) "
            "and look up GPS coordinates via O₂ coverage checker."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return configure_parser(parser)


def _print_update_summary(stats: UpdateCdxStats) -> None:
    """Print a concise report for `--update-cdx` runs."""
    print(f"Updated {stats.output_path}")
    print(f"  Total O₂ (23410) sites: {stats.total_o2_sites}")
    print(f"  Updated existing GPS:   {stats.updated_existing}")
    print(f"  Relabeled existing:     {stats.relabeled_existing}")
    print(f"  Newly located GPS:      {stats.newly_located}")
    print(f"  Not found (kept as-is): {stats.not_found_kept}")
    print(f"  Skipped (no cell ID):   {stats.skipped_no_cell_id}")
    print(f"  Queries sent:           {stats.queries_made}")
    print(
        f"  Shift vs old coords:    median={stats.median_shift_m:.1f} m, "
        f"max={stats.max_shift_m:.1f} m"
    )
    print(
        f"  Validation skipped:     {stats.input_skipped_lines} -> "
        f"{stats.output_skipped_lines}"
    )
    if stats.moved_sites:
        print("\n  Sites shifted > 100 m:")
        for m in sorted(stats.moved_sites, key=lambda x: -x.shift_m):
            print(
                f"    L{m.line_no} {m.cell_spec}: {m.shift_m:.1f} m "
                f"({m.old_lat:.6f},{m.old_lon:.6f} -> {m.new_lat:.6f},{m.new_lon:.6f}) "
                f"existing={m.existing_tail or '-'} | label={m.label!r}"
            )
    if stats.not_found_sites:
        print("\n  Unmatched O₂ sites kept untouched:")
        for line_no, cell_spec, tail in stats.not_found_sites:
            print(f"    L{line_no} {cell_spec} {tail}")


def run(args: argparse.Namespace) -> int:
    """Execute the O₂ lookup command from parsed argparse arguments."""
    geocoder = NominatimReverseGeocoder() if args.reverse_geocode else None

    if args.update_cdx is not None:
        client = O2CoverageClient()
        relabel_threshold = args.relabel_threshold_m if args.relabel_threshold_m > 0 else None
        stats = update_o2_sites_in_cdx(
            cdx_path=args.update_cdx,
            client=client,
            output_path=args.output,
            gnb_bits=args.gnb_bits,
            delay_s=args.delay,
            relabel_threshold_m=relabel_threshold,
            reverse_geocoder=geocoder,
        )
        if args.json:
            print(json.dumps(asdict(stats), indent=2))
        else:
            _print_update_summary(stats)
        return 0

    try:
        parsed_cells: list[ParsedCell] = [
            parse_cell_spec(spec, rat=args.rat, gnb_bits=args.gnb_bits)
            for spec in args.cells
        ]
        if args.from_cdx is not None:
            parsed_cells.extend(
                extract_unconfirmed_o2_cells_from_cdx(args.from_cdx, gnb_bits=args.gnb_bits)
            )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not parsed_cells:
        print("Provide one or more cell specs or --from-cdx <file.cdx>.", file=sys.stderr)
        return 1

    if args.no_query:
        if args.json:
            print(json.dumps([asdict(c) for c in parsed_cells], indent=2))
        else:
            for c in parsed_cells:
                print(f"{c.spec:<18} -> {c.hex_query:<15} (dec={c.full_id}, rat={c.rat})")
        return 0

    client = O2CoverageClient()
    results: list[LookupResult] = []
    for idx, cell in enumerate(parsed_cells):
        if idx > 0 and args.delay > 0:
            time.sleep(args.delay)
        res = client.lookup_cell(cell)
        if geocoder is not None and res.found and res.lat is not None and res.lon is not None:
            res = replace(res, label=geocoder.reverse(res.lat, res.lon))
        results.append(res)

    if args.json:
        print(json.dumps([asdict(r) for r in results], indent=2))
        return 0

    for r in results:
        if not r.found or r.lat is None or r.lon is None:
            print(f"{r.spec:<18} | {r.hex_query:<14} | NOT FOUND")
            continue
        lat_s = format_coordinate(r.lat)
        lon_s = format_coordinate(r.lon)
        site_line = f"site 23410 {lat_s} {lon_s}"
        if r.label:
            site_line += f" {quote_celldex_string(r.label)}"
        print(
            f"{r.spec:<18} | {r.hex_query:<14} | CSR={r.csr_id or '-':<6} | "
            f"{lat_s}, {lon_s} | {site_line}"
        )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for `o2-cell-lookup`."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
