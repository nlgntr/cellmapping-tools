"""Coverage accuracy companion comparing Ofcom predictions with local CellDex data.

Compares EE, O2, Three, and Vodafone at any UK postcode or coordinate using:
  - Optional Ofcom Mobile Coverage API predictions (live via `Ocp-Apim-Subscription-Key`
    and configurable URL template, or offline via `--ofcom-json`).
  - Optional local CellDex (`.cdx`) mapped mast & band infrastructure analysis.
  - Optional nearby OpenStreetMap Overpass physical masts.
  - Discrepancy / not-spot flags and manual verification deep links.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from cellmapping_tools import __version__
from cellmapping_tools.celldex import format_coordinate
from cellmapping_tools.masts import (
    CdxSite,
    OsmMastCandidate,
    OverpassMastClient,
    ResolvedLocation,
    bearing_deg,
    build_verification_links,
    cardinal_direction,
    haversine_m,
    normalize_uk_postcode,
    parse_cdx_sites,
    resolve_location,
)

DEFAULT_OFCOM_URL_TEMPLATE = "https://api-proxy.ofcom.org.uk/mobile/coverage/{postcode}"
USER_AGENT = f"cellmapping-tools/{__version__} (https://github.com/nlgntr/cellmapping-tools)"

UK_OPERATORS: tuple[str, ...] = ("EE", "O2", "Three", "Vodafone")
OPERATOR_PLMNS: dict[str, tuple[str, ...]] = {
    "EE": ("23430", "23433"),
    "O2": ("23410",),
    "Three": ("23420",),
    "Vodafone": ("23415",),
}
MID_HIGH_LTE_BANDS: frozenset[int] = frozenset({1, 3, 7, 32, 38, 40})

OFCOM_MYM_LABELS: dict[int, str] = {
    0: "Poor to none outdoor",
    1: "Variable outdoor",
    2: "Good outdoor",
    3: "Variable in-home, good outdoor",
    4: "Good outdoor and in-home",
}
OFCOM_LEGACY_LABELS: dict[int, str] = {
    0: "None",
    3: "Limited",
    4: "Likely",
}

_MYM_KEYS: dict[str, str] = {
    "mc_EE": "EE",
    "mc_O2": "O2",
    "mc_TH": "Three",
    "mc_VO": "Vodafone",
}

_OPERATOR_NAME_MAP: dict[str, str] = {
    "ee": "EE",
    "everything everywhere": "EE",
    "o2": "O2",
    "telefonica": "O2",
    "vmo2": "O2",
    "three": "Three",
    "3": "Three",
    "h3g": "Three",
    "hutchison": "Three",
    "vodafone": "Vodafone",
    "vf": "Vodafone",
    "vo": "Vodafone",
}

_FLAT_PREFIXES: tuple[tuple[str, str], ...] = (
    ("vodafone", "Vodafone"),
    ("three", "Three"),
    ("ee", "EE"),
    ("o2", "O2"),
    ("h3", "Three"),
    ("vf", "Vodafone"),
    ("vo", "Vodafone"),
)


@dataclass(frozen=True)
class OfcomOperatorCoverage:
    """Normalized Ofcom coverage prediction for one UK operator."""

    operator: str
    schema: str  # "mym", "structured", or "legacy_flat"
    score_min: int | None = None
    score_median: float | None = None
    score_max: int | None = None
    label: str | None = None
    uprn_count: int = 0
    voice_indoor: int | None = None
    voice_outdoor: int | None = None
    data_indoor: int | None = None
    data_outdoor: int | None = None
    data_4g: int | None = None
    data_5g: int | None = None


@dataclass(frozen=True)
class NetworkInfraSummary:
    """Local CellDex (`.cdx`) mapped mast summary for one UK operator."""

    operator: str
    plmns: tuple[str, ...]
    sites_within_radius: int
    nearest_distance_m: float | None
    nearest_bearing_deg: float | None
    nearest_cardinal: str | None
    nearest_lat: float | None
    nearest_lon: float | None
    nearest_label: str | None
    rats: tuple[str, ...]
    lte_bands: tuple[int, ...]
    nr_bands: tuple[int, ...]
    has_5g: bool
    has_mid_high_band: bool


@dataclass(frozen=True)
class ProviderCoverageAssessment:
    """Combined Ofcom + local CellDex view and discrepancy flags for one operator."""

    operator: str
    ofcom: OfcomOperatorCoverage | None
    infra: NetworkInfraSummary | None
    flags: tuple[str, ...]


@dataclass(frozen=True)
class CoverageReport:
    """Full coverage accuracy comparison report for a UK location."""

    location: ResolvedLocation
    radius_m: float
    ofcom_source: str | None
    providers: tuple[ProviderCoverageAssessment, ...]
    osm_masts: tuple[OsmMastCandidate, ...]
    links: dict[str, str]


def _normalize_operator_name(raw: Any) -> str | None:
    """Map an Ofcom operator string to canonical `EE`, `O2`, `Three`, or `Vodafone`."""
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower()
    return _OPERATOR_NAME_MAP.get(key)


def _as_int_score(value: Any) -> int | None:
    """Parse an integer Ofcom coverage score, ignoring booleans and non-numeric values."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def _label_for_score(score: float | None, schema: str) -> str | None:
    """Return a human-readable label for a numeric Ofcom score."""
    if score is None:
        return None
    rounded = int(round(score))
    if schema == "mym":
        return OFCOM_MYM_LABELS.get(rounded)
    return OFCOM_LEGACY_LABELS.get(rounded)


def _extract_rows(payload: dict[str, Any], uprn: str | None) -> list[dict[str, Any]]:
    """Extract availability row dicts from an Ofcom JSON payload, filtering by UPRN."""
    raw_avail = payload.get("availability")
    rows: list[dict[str, Any]]
    if isinstance(raw_avail, list):
        rows = [item for item in raw_avail if isinstance(item, dict)]
    elif isinstance(raw_avail, dict):
        rows = [raw_avail]
    else:
        rows = [payload]

    if uprn is not None:
        target = str(uprn).strip()
        filtered = [r for r in rows if str(r.get("uprn", "")).strip() == target]
        if filtered:
            return filtered
    return rows


def _parse_mym_rows(rows: list[dict[str, Any]]) -> dict[str, OfcomOperatorCoverage]:
    """Parse Schema 1 (Map Your Mobile 0-4 scores under `mc_EE`/`mc_O2`/`mc_TH`/`mc_VO`)."""
    scores_by_op: dict[str, list[int]] = {op: [] for op in UK_OPERATORS}
    for row in rows:
        for key, op in _MYM_KEYS.items():
            score = _as_int_score(row.get(key))
            if score is not None:
                scores_by_op[op].append(score)

    out: dict[str, OfcomOperatorCoverage] = {}
    for op, scores in scores_by_op.items():
        if not scores:
            continue
        med = float(statistics.median(scores))
        out[op] = OfcomOperatorCoverage(
            operator=op,
            schema="mym",
            score_min=min(scores),
            score_median=med,
            score_max=max(scores),
            label=_label_for_score(med, "mym"),
            uprn_count=len(scores),
        )
    return out


def _parse_structured_rows(rows: list[dict[str, Any]]) -> dict[str, OfcomOperatorCoverage]:
    """Parse Schema 2 (`{operator, voice: {...}, data: {...}}` entries)."""
    out: dict[str, OfcomOperatorCoverage] = {}
    for row in rows:
        op = _normalize_operator_name(row.get("operator"))
        if op is None:
            continue
        voice = row.get("voice") if isinstance(row.get("voice"), dict) else {}
        data = row.get("data") if isinstance(row.get("data"), dict) else {}

        v_in = _as_int_score(voice.get("indoor"))
        v_out = _as_int_score(voice.get("outdoor"))
        d_in = _as_int_score(data.get("indoor"))
        d_out = _as_int_score(data.get("outdoor"))
        d_4g = _as_int_score(data.get("data4g"))
        d_5g = _as_int_score(data.get("data5g"))

        headline_candidates = [s for s in (d_in, d_out, d_4g, v_in, v_out) if s is not None]
        primary = d_in if d_in is not None else (d_out if d_out is not None else (headline_candidates[0] if headline_candidates else None))
        out[op] = OfcomOperatorCoverage(
            operator=op,
            schema="structured",
            score_min=min(headline_candidates) if headline_candidates else None,
            score_median=float(primary) if primary is not None else None,
            score_max=max(headline_candidates) if headline_candidates else None,
            label=_label_for_score(float(primary), "structured") if primary is not None else None,
            uprn_count=1,
            voice_indoor=v_in,
            voice_outdoor=v_out,
            data_indoor=d_in,
            data_outdoor=d_out,
            data_4g=d_4g,
            data_5g=d_5g,
        )
    return out


def _parse_flat_legacy_rows(rows: list[dict[str, Any]]) -> dict[str, OfcomOperatorCoverage]:
    """Parse Schema 3 (flat per-UPRN keys such as `eeVoiceIndoor`, `h3DataOutdoor`)."""
    metrics: dict[str, dict[str, list[int]]] = {
        op: {
            "voice_indoor": [],
            "voice_outdoor": [],
            "data_indoor": [],
            "data_outdoor": [],
            "data_4g": [],
            "data_5g": [],
        }
        for op in UK_OPERATORS
    }

    for row in rows:
        for raw_key, raw_val in row.items():
            score = _as_int_score(raw_val)
            if score is None:
                continue
            key_l = str(raw_key).lower()
            matched_op: str | None = None
            remainder = ""
            for prefix, op in _FLAT_PREFIXES:
                if key_l.startswith(prefix):
                    matched_op = op
                    remainder = key_l[len(prefix) :]
                    break
            if matched_op is None:
                continue
            if "voice" in remainder and "indoor" in remainder:
                metrics[matched_op]["voice_indoor"].append(score)
            elif "voice" in remainder and "outdoor" in remainder:
                metrics[matched_op]["voice_outdoor"].append(score)
            elif "data" in remainder and "indoor" in remainder:
                metrics[matched_op]["data_indoor"].append(score)
            elif "data" in remainder and "outdoor" in remainder:
                metrics[matched_op]["data_outdoor"].append(score)
            elif "4g" in remainder:
                metrics[matched_op]["data_4g"].append(score)
            elif "5g" in remainder:
                metrics[matched_op]["data_5g"].append(score)

    out: dict[str, OfcomOperatorCoverage] = {}
    for op, fields in metrics.items():
        all_values = [v for vals in fields.values() for v in vals]
        if not all_values:
            continue

        def _med(vals: list[int]) -> int | None:
            return int(round(statistics.median(vals))) if vals else None

        d_in = _med(fields["data_indoor"])
        d_out = _med(fields["data_outdoor"])
        v_in = _med(fields["voice_indoor"])
        v_out = _med(fields["voice_outdoor"])
        d_4g = _med(fields["data_4g"])
        d_5g = _med(fields["data_5g"])
        primary_vals = fields["data_indoor"] or fields["data_outdoor"] or all_values
        med_score = float(statistics.median(primary_vals))
        uprn_count = max(len(vals) for vals in fields.values())

        out[op] = OfcomOperatorCoverage(
            operator=op,
            schema="legacy_flat",
            score_min=min(primary_vals),
            score_median=med_score,
            score_max=max(primary_vals),
            label=_label_for_score(med_score, "legacy_flat"),
            uprn_count=uprn_count,
            voice_indoor=v_in,
            voice_outdoor=v_out,
            data_indoor=d_in,
            data_outdoor=d_out,
            data_4g=d_4g,
            data_5g=d_5g,
        )
    return out


def parse_ofcom_response(
    payload: dict[str, Any],
    uprn: str | None = None,
) -> dict[str, OfcomOperatorCoverage]:
    """Parse an Ofcom Mobile Coverage API response across supported JSON schemas.

    Supports:
      1. Map Your Mobile (`availability` rows containing `mc_EE`, `mc_O2`, `mc_TH`, `mc_VO`).
      2. Structured operator list (`availability` rows containing `{operator, voice, data}`).
      3. Flat legacy per-UPRN keys (e.g. `eeVoiceIndoor`, `h3DataOutdoor`, `vfDataOutdoor`).
    """
    if not isinstance(payload, dict):
        return {}
    rows = _extract_rows(payload, uprn=uprn)
    if not rows:
        return {}

    if any(key in row for row in rows for key in _MYM_KEYS):
        return _parse_mym_rows(rows)
    if any("operator" in row for row in rows):
        return _parse_structured_rows(rows)
    return _parse_flat_legacy_rows(rows)


class OfcomCoverageClient:
    """Stdlib client for Ofcom Connected Nations Mobile Coverage APIs."""

    def __init__(
        self,
        api_key: str,
        url_template: str = DEFAULT_OFCOM_URL_TEMPLATE,
        timeout_s: float = 15.0,
        fetch_fn: Callable[[str, dict[str, str]], dict[str, Any]] | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("Ofcom API subscription key must not be empty")
        self.api_key = api_key.strip()
        self.url_template = url_template
        self.timeout_s = timeout_s
        self._fetch_fn = fetch_fn or self._default_fetch_json

    def _default_fetch_json(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        """Perform an authenticated GET request to the Ofcom API gateway."""
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def lookup_postcode(self, postcode: str) -> dict[str, Any]:
        """Fetch raw Ofcom mobile coverage JSON for a UK postcode."""
        compact = normalize_uk_postcode(postcode)
        url = self.url_template.format(postcode=urllib.parse.quote(compact))
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Ocp-Apim-Subscription-Key": self.api_key,
        }
        try:
            return self._fetch_fn(url, headers)
        except urllib.error.HTTPError as err:
            if err.code == 401:
                raise RuntimeError(
                    "Ofcom API returned HTTP 401 Unauthorized. Check your "
                    "--ofcom-api-key / OFCOM_API_KEY subscription key."
                ) from err
            if err.code == 404:
                raise RuntimeError(
                    f"Ofcom API returned HTTP 404 Not Found for {url}. Note that Ofcom "
                    "decommissioned its legacy mobile API on 30 November 2026 in favour "
                    "of separate 2G and 4G/5G APIs at https://api.ofcom.org.uk — pass "
                    "--ofcom-url (or set OFCOM_MOBILE_URL) to match the exact endpoint "
                    "from your Developer Portal subscription."
                ) from err
            raise RuntimeError(f"Ofcom API request failed with HTTP {err.code} for {url}") from err


def analyze_cdx_coverage(
    sites: Sequence[CdxSite],
    lat: float,
    lon: float,
    radius_m: float = 3000.0,
) -> dict[str, NetworkInfraSummary]:
    """Summarize confirmed local `.cdx` masts and bands for each UK operator."""
    summaries: dict[str, NetworkInfraSummary] = {}

    for op in UK_OPERATORS:
        plmns = OPERATOR_PLMNS[op]
        op_sites = [
            s
            for s in sites
            if s.plmn in plmns and s.lat is not None and s.lon is not None
        ]

        nearest_site: CdxSite | None = None
        nearest_dist: float | None = None
        nearest_brg: float | None = None

        sites_in_radius = 0
        rats: set[str] = set()
        lte_bands: set[int] = set()
        nr_bands: set[int] = set()

        for site in op_sites:
            assert site.lat is not None and site.lon is not None
            dist = haversine_m(lat, lon, site.lat, site.lon)
            if nearest_dist is None or dist < nearest_dist:
                nearest_dist = dist
                nearest_site = site
                nearest_brg = bearing_deg(lat, lon, site.lat, site.lon)

            if dist <= radius_m:
                sites_in_radius += 1
                for cell in site.cells:
                    rats.add(cell.rat)
                    if cell.rat == "LTE":
                        lte_bands.update(cell.bands)
                    elif cell.rat == "NR":
                        nr_bands.update(cell.bands)

        has_5g = "NR" in rats
        has_mid_high = has_5g or bool(lte_bands.intersection(MID_HIGH_LTE_BANDS))

        summaries[op] = NetworkInfraSummary(
            operator=op,
            plmns=plmns,
            sites_within_radius=sites_in_radius,
            nearest_distance_m=nearest_dist,
            nearest_bearing_deg=nearest_brg,
            nearest_cardinal=cardinal_direction(nearest_brg) if nearest_brg is not None else None,
            nearest_lat=nearest_site.lat if nearest_site is not None else None,
            nearest_lon=nearest_site.lon if nearest_site is not None else None,
            nearest_label=nearest_site.label if nearest_site is not None else None,
            rats=tuple(sorted(rats)),
            lte_bands=tuple(sorted(lte_bands)),
            nr_bands=tuple(sorted(nr_bands)),
            has_5g=has_5g,
            has_mid_high_band=has_mid_high,
        )

    return summaries


def evaluate_provider_flags(
    ofcom: OfcomOperatorCoverage | None,
    infra: NetworkInfraSummary | None,
) -> tuple[str, ...]:
    """Identify coverage discrepancies, not-spots, and capacity warnings."""
    flags: list[str] = []

    if ofcom is not None and ofcom.score_median is not None:
        if ofcom.score_median <= 1:
            flags.append("Ofcom predicts poor/variable coverage (not-spot)")

    if ofcom is not None and infra is not None:
        strong_in_home = (
            (ofcom.schema == "mym" and ofcom.score_median is not None and ofcom.score_median >= 3)
            or (ofcom.data_indoor is not None and ofcom.data_indoor >= 4)
        )
        if strong_in_home and (
            infra.nearest_distance_m is None or infra.nearest_distance_m > 2500.0
        ):
            flags.append(
                "Ofcom predicts in-home coverage, but nearest mapped mast is >2.5 km away "
                "(potential over-prediction or unmapped mast)"
            )

        outdoor_plus = (
            (ofcom.schema == "mym" and ofcom.score_median is not None and ofcom.score_median >= 2)
            or (ofcom.data_outdoor is not None and ofcom.data_outdoor >= 3)
        )
        if (
            outdoor_plus
            and infra.sites_within_radius > 0
            and not infra.has_mid_high_band
            and bool(infra.lte_bands)
        ):
            flags.append("Only low-band LTE mapped nearby (capacity may be limited)")

    if infra is not None and infra.sites_within_radius == 0:
        flags.append("No mapped masts within search radius")

    return tuple(flags)


def _format_ofcom_cell(ofcom: OfcomOperatorCoverage | None) -> str:
    """Format an operator's Ofcom prediction succinctly for table display."""
    if ofcom is None:
        return "-"
    if ofcom.schema == "mym":
        if ofcom.score_median is None:
            return "-"
        score_str = (
            f"{ofcom.score_min}-{ofcom.score_max}"
            if ofcom.score_min is not None and ofcom.score_max is not None and ofcom.score_min != ofcom.score_max
            else f"{int(round(ofcom.score_median))}"
        )
        return f"{score_str}/4 ({ofcom.label or '?'})"
    parts: list[str] = []
    if ofcom.data_indoor is not None:
        parts.append(f"in={ofcom.data_indoor}")
    if ofcom.data_outdoor is not None:
        parts.append(f"out={ofcom.data_outdoor}")
    if ofcom.data_5g is not None:
        parts.append(f"5g={ofcom.data_5g}")
    if parts:
        return " ".join(parts) + (f" ({ofcom.label})" if ofcom.label else "")
    return ofcom.label or "-"


def _format_infra_cell(infra: NetworkInfraSummary | None) -> str:
    """Format an operator's local CellDex summary succinctly for table display."""
    if infra is None:
        return "-"
    nearest = (
        f"{infra.nearest_distance_m:.0f} m {infra.nearest_cardinal}"
        if infra.nearest_distance_m is not None and infra.nearest_cardinal
        else "none"
    )
    band_parts: list[str] = []
    if infra.lte_bands:
        band_parts.append("L" + ",".join(str(b) for b in infra.lte_bands))
    if infra.nr_bands:
        band_parts.append("n" + ",".join(str(b) for b in infra.nr_bands))
    elif infra.has_5g:
        band_parts.append("NR")
    bands = " ".join(band_parts) or "-"
    return f"{infra.sites_within_radius} sites | nearest {nearest} | {bands}"


def _print_coverage_report(report: CoverageReport, has_any_source: bool) -> None:
    """Print a human-readable coverage comparison report."""
    lat_s = format_coordinate(report.location.lat)
    lon_s = format_coordinate(report.location.lon)
    print(f"Coverage report: {report.location.query} -> {lat_s}, {lon_s} (radius {report.radius_m:.0f} m)")
    meta = [
        p
        for p in (
            report.location.postcode,
            report.location.admin_district,
            report.location.country,
        )
        if p
    ]
    if meta:
        print(f"  Area: {' | '.join(meta)}")
    if report.ofcom_source:
        print(f"  Ofcom source: {report.ofcom_source}")

    if not has_any_source:
        print(
            "\nTip: Supply --cdx <file.cdx>, --ofcom-api-key <key> (or OFCOM_API_KEY), "
            "--ofcom-json <file.json>, or --include-osm-masts for full comparison data."
        )
    else:
        print()
        for assessment in report.providers:
            print(
                f"  {assessment.operator:<8} | Ofcom: {_format_ofcom_cell(assessment.ofcom):<34} | "
                f"CDX: {_format_infra_cell(assessment.infra)}"
            )
            for flag in assessment.flags:
                print(f"           ! {flag}")

    if report.osm_masts:
        print(f"\nNearby OSM physical masts ({len(report.osm_masts)}):")
        for mast in report.osm_masts:
            ref = f" ref={mast.ref}" if mast.ref else ""
            print(
                f"  {mast.distance_m:6.0f} m {mast.cardinal:<2} | "
                f"{mast.osm_type}/{mast.osm_id} | {mast.operator or 'untagged'}{ref}"
            )

    print("\nVerification links:")
    for key, url in report.links.items():
        print(f"  {key:<14}: {url}")


def configure_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach `coverage` subcommand arguments to an existing ArgumentParser."""
    parser.add_argument(
        "location",
        help="UK postcode (e.g. 'SW1A 1AA') or WGS84 'lat,lon' pair.",
    )
    parser.add_argument(
        "--cdx",
        type=Path,
        default=None,
        help="Optional local CellDex (.cdx) file for nearby mast and band analysis.",
    )
    parser.add_argument(
        "--radius-m",
        type=float,
        default=3000.0,
        help="CellDex infrastructure analysis radius in metres (default: 3000).",
    )
    parser.add_argument(
        "--ofcom-api-key",
        default=os.environ.get("OFCOM_API_KEY"),
        help="Ofcom Developer Portal subscription key (defaults to $OFCOM_API_KEY).",
    )
    parser.add_argument(
        "--ofcom-url",
        default=os.environ.get("OFCOM_MOBILE_URL") or DEFAULT_OFCOM_URL_TEMPLATE,
        help="Ofcom mobile endpoint URL template with {postcode} (defaults to $OFCOM_MOBILE_URL).",
    )
    parser.add_argument(
        "--ofcom-json",
        type=Path,
        default=None,
        help="Load a saved Ofcom Mobile Coverage API JSON response offline.",
    )
    parser.add_argument(
        "--uprn",
        default=None,
        help="Optional UPRN selector when the Ofcom response contains multiple premises.",
    )
    parser.add_argument(
        "--include-osm-masts",
        action="store_true",
        help="Also query OpenStreetMap Overpass for nearby physical masts.",
    )
    parser.add_argument(
        "--osm-radius-m",
        type=float,
        default=500.0,
        help="Overpass search radius in metres for --include-osm-masts (default: 500).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output the coverage report as JSON.",
    )
    return parser


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    """Build a standalone `coverage` ArgumentParser."""
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Compare UK provider coverage predictions (Ofcom) against local "
            "CellDex (.cdx) mapped masts and OSM physical structures."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return configure_parser(parser)


def run(args: argparse.Namespace) -> int:
    """Execute the `coverage` subcommand from parsed argparse arguments."""
    try:
        if args.radius_m <= 0:
            raise ValueError("--radius-m must be positive")
        resolved = resolve_location(args.location)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    ofcom_by_op: dict[str, OfcomOperatorCoverage] = {}
    ofcom_source: str | None = None

    if args.ofcom_json is not None:
        try:
            payload = json.loads(args.ofcom_json.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"Error reading --ofcom-json: {exc}", file=sys.stderr)
            return 2
        ofcom_by_op = parse_ofcom_response(payload, uprn=args.uprn)
        ofcom_source = f"file:{args.ofcom_json}"
    elif args.ofcom_api_key:
        if not resolved.postcode:
            print(
                "Error: Live Ofcom API queries require a UK postcode location.",
                file=sys.stderr,
            )
            return 2
        try:
            client = OfcomCoverageClient(
                api_key=args.ofcom_api_key,
                url_template=args.ofcom_url,
            )
            payload = client.lookup_postcode(resolved.postcode)
        except (ValueError, RuntimeError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        ofcom_by_op = parse_ofcom_response(payload, uprn=args.uprn)
        ofcom_source = "api:ofcom"

    infra_by_op: dict[str, NetworkInfraSummary] = {}
    if args.cdx is not None:
        sites = parse_cdx_sites(args.cdx)
        infra_by_op = analyze_cdx_coverage(
            sites,
            resolved.lat,
            resolved.lon,
            radius_m=args.radius_m,
        )

    osm_masts: list[OsmMastCandidate] = []
    if args.include_osm_masts:
        overpass = OverpassMastClient()
        try:
            osm_masts = overpass.search_around(
                resolved.lat,
                resolved.lon,
                radius_m=args.osm_radius_m,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    providers = tuple(
        ProviderCoverageAssessment(
            operator=op,
            ofcom=ofcom_by_op.get(op),
            infra=infra_by_op.get(op),
            flags=evaluate_provider_flags(ofcom_by_op.get(op), infra_by_op.get(op)),
        )
        for op in UK_OPERATORS
    )

    links = build_verification_links(resolved.lat, resolved.lon)
    report = CoverageReport(
        location=resolved,
        radius_m=args.radius_m,
        ofcom_source=ofcom_source,
        providers=providers,
        osm_masts=tuple(osm_masts),
        links=links,
    )

    if args.json:
        print(json.dumps(asdict(report), indent=2))
        return 0

    has_any_source = bool(ofcom_source or args.cdx is not None or args.include_osm_masts)
    _print_coverage_report(report, has_any_source=has_any_source)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Standalone CLI entry point for `coverage`."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
