"""UK physical mast discovery, CellDex JV co-location matching, and verification links.

Uses only Python standard library modules and open/public infrastructure sources:
  - Postcodes.io for UK postcode-to-WGS84 resolution.
  - OpenStreetMap Overpass API for physical mobile mast candidates (ODbL).
  - Local CellDex (`.cdx`) files for confirmed nearby site and JV partner matching.
  - Deep links for manual verification on CellMapper, OSM, Google Maps, Street View,
    BIDB, and Ofcom Map Your Mobile.

Does NOT query crowdsourced cell-location databases (OpenCelliD, BeaconDB) and
does NOT scrape CellMapper.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from cellmapping_tools import __version__
from cellmapping_tools.celldex import _split_kv, _split_line, format_coordinate
from cellmapping_tools.o2_lookup import O2CoverageClient, parse_cell_spec

POSTCODES_IO_BASE = "https://api.postcodes.io/postcodes"
OVERPASS_API_URL = "https://overpass-api.de/api/interpreter"
VOA_SITES_API_URL = "https://uk-telecoms-sites.mastdatabase.co.uk/sites"
USER_AGENT = f"cellmapping-tools/{__version__} (https://github.com/nlgntr/cellmapping-tools)"

UK_PLMN_TO_OPERATOR: dict[str, str] = {
    "23410": "O2",
    "23415": "Vodafone",
    "23420": "Three",
    "23430": "EE",
    "23433": "EE",
}

OPERATOR_ALIASES: dict[str, str] = {
    "o2": "23410",
    "23410": "23410",
    "vodafone": "23415",
    "vf": "23415",
    "23415": "23415",
    "three": "23420",
    "3": "23420",
    "h3g": "23420",
    "23420": "23420",
    "ee": "23430",
    "23430": "23430",
    "23433": "23430",
}

JV_PARTNERS: dict[tuple[str, str], str] = {
    ("23410", "23415"): "Cornerstone / Beacon",
    ("23420", "23430"): "MBNL",
    ("23420", "23433"): "MBNL",
    ("23415", "23420"): "VodafoneThree MOCN",
}

# Standard 3GPP DL EARFCN ranges for bands deployed in the UK.
_UK_LTE_EARFCN_BANDS: tuple[tuple[int, int, int], ...] = (
    (0, 599, 1),
    (1200, 1949, 3),
    (2750, 3449, 7),
    (3450, 3799, 8),
    (6150, 6449, 20),
    (9210, 9659, 28),
    (9920, 10359, 32),
    (37750, 38249, 38),
    (38650, 39649, 40),
)

_UK_POSTCODE_RE = re.compile(r"^[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}$", re.IGNORECASE)
_LAT_LON_RE = re.compile(
    r"^\s*(-?(?:\d+(?:\.\d*)?|\.\d+))\s*,\s*(-?(?:\d+(?:\.\d*)?|\.\d+))\s*$"
)
_CARDINALS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")

# Word-boundary patterns for safe operator inference from OSM tags.
_OSM_OPERATOR_PATTERNS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"\b(?:cornerstone|ctil|beacon)\b", re.IGNORECASE), ("23410", "23415")),
    (re.compile(r"\bmbnl\b", re.IGNORECASE), ("23420", "23430")),
    (re.compile(r"\bvodafone\s*three\b|\bvodafonethree\b", re.IGNORECASE), ("23415", "23420")),
    (
        re.compile(r"\b(?:o2|mm02|mmo2|cellnet|telefonica|telefónica|vmo2)\b", re.IGNORECASE),
        ("23410",),
    ),
    (re.compile(r"\b(?:vodafone|vf)\b", re.IGNORECASE), ("23415",)),
    (re.compile(r"\b(?:three|h3g|hutchison)\b", re.IGNORECASE), ("23420",)),
    (
        re.compile(r"\b(?:ee|everything\s+everywhere|bt|orange|t-?mobile)\b", re.IGNORECASE),
        ("23430",),
    ),
)

_MIN_OVERPASS_RADIUS_M = 10.0
_MAX_OVERPASS_RADIUS_M = 10_000.0


@dataclass(frozen=True)
class ResolvedLocation:
    """Resolved UK postcode or explicit WGS84 coordinate pair."""

    query: str
    lat: float
    lon: float
    postcode: str | None = None
    admin_district: str | None = None
    country: str | None = None
    parish: str | None = None
    parliamentary_constituency: str | None = None


@dataclass(frozen=True)
class CdxCell:
    """Parsed cell record belonging to a CellDex site."""

    rat: str
    identity: str
    tac: int | None
    pci: int | None
    channel: int | None
    bands: tuple[int, ...]
    azimuth: str | None


@dataclass(frozen=True)
class CdxSite:
    """Parsed CellDex `site` block with its nested cells."""

    line_no: int
    plmn: str
    operator: str
    lat: float | None
    lon: float | None
    label: str | None
    cells: tuple[CdxCell, ...]


@dataclass(frozen=True)
class NearbyCdxSite:
    """A confirmed CellDex site near a target coordinate, annotated with JV info."""

    site: CdxSite
    distance_m: float
    bearing_deg: float
    cardinal: str
    jv_partner: str | None


@dataclass(frozen=True)
class OsmMastCandidate:
    """Physical telecom mast or rooftop antenna discovered via OSM Overpass."""

    osm_type: str
    osm_id: int
    lat: float
    lon: float
    distance_m: float
    bearing_deg: float
    cardinal: str
    operator: str | None
    ref: str | None
    name: str | None
    height: str | None
    site_type: str | None
    inferred_plmns: tuple[str, ...]
    osm_url: str
    google_maps_url: str
    street_view_url: str


@dataclass(frozen=True)
class VoaMastCandidate:
    """Rated UK telecom mast/rooftop site from the VOA Non-Domestic Rating List."""

    voa_id: int | None
    uarn: str | None
    property_identifier: str
    business_name: str | None
    postcode: str | None
    lat: float
    lon: float
    distance_m: float
    bearing_deg: float
    cardinal: str
    inferred_plmns: tuple[str, ...]
    google_maps_url: str
    street_view_url: str
    coord_precision: str = "approx_voa"
    refined_csr_id: str | None = None


_VOA_O2_CSR_RE = re.compile(r"\(\s*(?:(?:site|csr)\s*)?(\d{4,6})\s*\)", re.IGNORECASE)


def extract_voa_o2_csr(property_identifier: str) -> str | None:
    """Extract a 4-6 digit O₂/TEF CSR from a VOA property description, zero-padded to 6 digits.

    Matches parenthesized tokens such as `(21238)`, `(SITE9086)`, or `(CSR 004870)`,
    and ignores prefixed non-O₂ codes such as `(GLN7466)` or unparenthesized street numbers.
    """
    if not property_identifier:
        return None
    match = _VOA_O2_CSR_RE.search(property_identifier)
    if not match:
        return None
    num = int(match.group(1))
    if num <= 0:
        return None
    return f"{num:06d}"


def refine_voa_candidates_with_o2_csr(
    candidates: Sequence[VoaMastCandidate],
    origin_lat: float,
    origin_lon: float,
    o2_client: Any | None = None,
    max_shift_m: float = 1500.0,
    max_queries: int = 10,
    delay_s: float = 0.1,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[VoaMastCandidate]:
    """Refine O₂/Cornerstone VOA postcode centroids using exact O₂ SpatialBuzz CSR lookups.

    Three safety guards prevent false-positive replacements:
      1. Only candidates inferred as O₂ (`"23410"`) are queried.
      2. Only candidates with a valid parenthesized 4-6 digit CSR are queried.
      3. SpatialBuzz coordinates must lie within `max_shift_m` of the VOA centroid.
    """
    client = o2_client
    queries_made = 0
    refined: list[VoaMastCandidate] = []

    for cand in candidates:
        if "23410" not in cand.inferred_plmns or queries_made >= max_queries:
            refined.append(cand)
            continue

        csr6 = extract_voa_o2_csr(cand.property_identifier)
        if csr6 is None:
            refined.append(cand)
            continue

        if client is None:
            client = O2CoverageClient()
        if queries_made > 0 and delay_s > 0:
            sleep_fn(delay_s)
        queries_made += 1

        try:
            res = client.lookup_cell(parse_cell_spec(f"csr:{csr6}"))
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, RuntimeError, ValueError, OSError):
            refined.append(cand)
            continue

        if not res.found or res.lat is None or res.lon is None:
            refined.append(cand)
            continue

        shift_m = haversine_m(cand.lat, cand.lon, res.lat, res.lon)
        if shift_m > max_shift_m:
            refined.append(cand)
            continue

        dist = haversine_m(origin_lat, origin_lon, res.lat, res.lon)
        brg = bearing_deg(origin_lat, origin_lon, res.lat, res.lon)
        lat_s = format_coordinate(res.lat)
        lon_s = format_coordinate(res.lon)
        refined.append(
            replace(
                cand,
                lat=res.lat,
                lon=res.lon,
                distance_m=dist,
                bearing_deg=brg,
                cardinal=cardinal_direction(brg),
                google_maps_url=f"https://www.google.com/maps/search/?api=1&query={lat_s},{lon_s}",
                street_view_url=f"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={lat_s},{lon_s}",
                coord_precision="exact_o2_csr",
                refined_csr_id=res.csr_id or csr6,
            )
        )

    refined.sort(key=lambda item: (item.distance_m, item.property_identifier))
    return refined


def normalize_uk_plmn(value: str) -> str:
    """Normalize a UK operator alias or PLMN string to a canonical 5-digit PLMN."""
    key = value.strip().lower().replace("-", "").replace(" ", "")
    plmn = OPERATOR_ALIASES.get(key)
    if plmn is None:
        supported = ", ".join(sorted(UK_PLMN_TO_OPERATOR))
        raise ValueError(
            f"Unsupported UK operator/PLMN {value!r}; expected O2, Vodafone, Three, EE, or one of {supported}"
        )
    return plmn


def jv_relationship(plmn_a: str, plmn_b: str) -> str | None:
    """Return the UK sharing JV name between two PLMNs, or None if unrelated."""
    if plmn_a == plmn_b:
        return None
    pair = (min(plmn_a, plmn_b), max(plmn_a, plmn_b))
    return JV_PARTNERS.get(pair)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in metres between two WGS84 points."""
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


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return initial great-circle bearing in degrees `[0, 360)` from point 1 to point 2."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_lambda = math.radians(lon2 - lon1)
    y = math.sin(d_lambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(d_lambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def cardinal_direction(deg: float) -> str:
    """Convert a bearing in degrees to an 8-point compass direction."""
    idx = int(((deg % 360.0) + 22.5) // 45.0) % 8
    return _CARDINALS[idx]


def parse_lat_lon(text: str) -> tuple[float, float] | None:
    """Parse a `lat,lon` coordinate string, returning None if not in coordinate form."""
    match = _LAT_LON_RE.match(text)
    if not match:
        return None
    lat = float(match.group(1))
    lon = float(match.group(2))
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise ValueError(f"Coordinates out of range: {text!r}")
    return lat, lon


def normalize_uk_postcode(text: str) -> str:
    """Validate a UK postcode and return its uppercase compact form (e.g. `SW1A1AA`)."""
    cleaned = " ".join(text.strip().upper().split())
    if not _UK_POSTCODE_RE.match(cleaned):
        raise ValueError(f"Invalid UK postcode: {text!r}")
    return cleaned.replace(" ", "")


def infer_uk_lte_band(earfcn: int) -> int | None:
    """Infer the 3GPP LTE band number from a DL EARFCN for common UK bands."""
    for start, end, band in _UK_LTE_EARFCN_BANDS:
        if start <= earfcn <= end:
            return band
    return None


def _default_get_json(
    url: str,
    timeout_s: float = 15.0,
    user_agent: str = USER_AGENT,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Perform a GET request returning JSON with bounded retries on transient errors."""
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": user_agent},
    )
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            last_err = err
            if err.code in (429, 500, 502, 503, 504) and attempt < 2:
                sleep_fn(1.0 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as err:
            last_err = err
            if attempt < 2:
                sleep_fn(1.0 * (attempt + 1))
                continue
            raise
    assert last_err is not None
    raise last_err


class PostcodesIoClient:
    """Minimal stdlib client for resolving UK postcodes via Postcodes.io."""

    def __init__(
        self,
        base_url: str = POSTCODES_IO_BASE,
        timeout_s: float = 15.0,
        user_agent: str = USER_AGENT,
        fetch_fn: Callable[[str], dict[str, Any]] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.user_agent = user_agent
        self._sleep_fn = sleep_fn
        self._fetch_fn = fetch_fn or (
            lambda url: _default_get_json(
                url,
                timeout_s=self.timeout_s,
                user_agent=self.user_agent,
                sleep_fn=self._sleep_fn,
            )
        )

    def lookup(self, postcode: str) -> ResolvedLocation:
        """Resolve a UK postcode into WGS84 coordinates and administrative metadata."""
        compact = normalize_uk_postcode(postcode)
        url = f"{self.base_url}/{urllib.parse.quote(compact)}"
        try:
            payload = self._fetch_fn(url)
        except urllib.error.HTTPError as err:
            if err.code == 404:
                raise ValueError(f"UK postcode not found: {postcode!r}") from err
            raise

        result = payload.get("result")
        if not isinstance(result, dict):
            raise ValueError(f"Unexpected Postcodes.io response for {postcode!r}")
        lat = result.get("latitude")
        lon = result.get("longitude")
        if lat is None or lon is None:
            raise ValueError(f"Postcode {postcode!r} has no coordinates in Postcodes.io")

        return ResolvedLocation(
            query=postcode.strip(),
            lat=float(lat),
            lon=float(lon),
            postcode=result.get("postcode") or compact,
            admin_district=result.get("admin_district"),
            country=result.get("country"),
            parish=result.get("parish"),
            parliamentary_constituency=result.get("parliamentary_constituency"),
        )


def resolve_location(
    location: str,
    postcodes_client: PostcodesIoClient | None = None,
) -> ResolvedLocation:
    """Resolve either a `lat,lon` pair or a UK postcode into a `ResolvedLocation`."""
    coords = parse_lat_lon(location)
    if coords is not None:
        lat, lon = coords
        return ResolvedLocation(query=location.strip(), lat=lat, lon=lon)

    client = postcodes_client or PostcodesIoClient()
    return client.lookup(location)


def _safe_int(value: str | None) -> int | None:
    """Parse an integer option token, returning None if missing or non-numeric."""
    if value is None or value in ("", "-"):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _parse_band_list(raw_band: str | None) -> tuple[int, ...]:
    """Parse a comma-separated `band=` option into unique sorted integer band numbers."""
    if not raw_band or raw_band == "-":
        return ()
    bands: set[int] = set()
    for part in raw_band.split(","):
        num = _safe_int(part.strip())
        if num is not None and num > 0:
            bands.add(num)
    return tuple(sorted(bands))


def parse_cdx_sites(cdx_path: Path) -> list[CdxSite]:
    """Parse `site` blocks and their active cell records from a CellDex (`.cdx`) file.

    Malformed lines and `deleted` cell records are skipped defensively.
    """
    lines = cdx_path.read_text(encoding="utf-8").splitlines()
    sites: list[CdxSite] = []

    current_line_no = 0
    current_plmn: str | None = None
    current_lat: float | None = None
    current_lon: float | None = None
    current_label: str | None = None
    current_cells: list[CdxCell] = []

    def _flush() -> None:
        if current_plmn is None:
            return
        operator = UK_PLMN_TO_OPERATOR.get(current_plmn, current_plmn)
        sites.append(
            CdxSite(
                line_no=current_line_no,
                plmn=current_plmn,
                operator=operator,
                lat=current_lat,
                lon=current_lon,
                label=current_label,
                cells=tuple(current_cells),
            )
        )

    for idx, raw_line in enumerate(lines, start=1):
        tokens = _split_line(raw_line)
        if not tokens:
            continue
        keyword = tokens[0].lower()

        if keyword == "celldex" or keyword == "net":
            continue

        if keyword == "site":
            _flush()
            current_cells = []
            args, _ = _split_kv(tokens)
            if len(args) < 4:
                current_plmn = None
                continue
            plmn_raw, lat_raw, lon_raw = args[1], args[2], args[3]
            if plmn_raw == "-":
                current_plmn = None
                continue
            current_line_no = idx
            current_plmn = plmn_raw
            if lat_raw != "-" and lon_raw != "-":
                try:
                    current_lat = float(lat_raw)
                    current_lon = float(lon_raw)
                except ValueError:
                    current_lat = None
                    current_lon = None
            else:
                current_lat = None
                current_lon = None
            label_parts = [p for p in args[4:] if p.strip()]
            current_label = " ".join(label_parts) if label_parts else None
            continue

        if current_plmn is None or keyword not in ("gsm", "umts", "lte", "nr"):
            continue

        args, options = _split_kv(tokens)
        flags = {tok.lower() for tok in args[2:]}
        if "deleted" in flags:
            continue

        identity = args[1] if len(args) >= 2 else "-"
        channel = _safe_int(options.get("ch"))
        bands = _parse_band_list(options.get("band"))
        if not bands and keyword == "lte" and channel is not None:
            inferred = infer_uk_lte_band(channel)
            if inferred is not None:
                bands = (inferred,)

        raw_az = options.get("az")
        azimuth = raw_az if raw_az and raw_az != "-" else None

        current_cells.append(
            CdxCell(
                rat=keyword.upper(),
                identity=identity,
                tac=_safe_int(options.get("tac")),
                pci=_safe_int(options.get("pci")),
                channel=channel,
                bands=bands,
                azimuth=azimuth,
            )
        )

    _flush()
    return sites


def find_nearby_cdx_sites(
    sites: Sequence[CdxSite],
    lat: float,
    lon: float,
    radius_m: float,
    target_plmn: str | None = None,
    exclude_line_no: int | None = None,
) -> list[NearbyCdxSite]:
    """Return confirmed CellDex sites within `radius_m` metres, sorted by distance."""
    norm_target = normalize_uk_plmn(target_plmn) if target_plmn else None
    matches: list[NearbyCdxSite] = []

    for site in sites:
        if exclude_line_no is not None and site.line_no == exclude_line_no:
            continue
        if site.lat is None or site.lon is None:
            continue
        dist = haversine_m(lat, lon, site.lat, site.lon)
        if dist > radius_m:
            continue
        brg = bearing_deg(lat, lon, site.lat, site.lon)
        jv = jv_relationship(norm_target, site.plmn) if norm_target else None
        matches.append(
            NearbyCdxSite(
                site=site,
                distance_m=dist,
                bearing_deg=brg,
                cardinal=cardinal_direction(brg),
                jv_partner=jv,
            )
        )

    matches.sort(key=lambda item: (item.distance_m, item.site.plmn, item.site.line_no))
    return matches


def infer_plmns_from_osm_tags(tags: dict[str, Any]) -> tuple[str, ...]:
    """Infer likely UK PLMNs from OpenStreetMap operator/name/ref/description tags."""
    if not isinstance(tags, dict):
        return ()
    haystack_parts = [
        str(tags.get(key, ""))
        for key in ("operator", "name", "ref", "description", "network", "owner")
        if tags.get(key)
    ]
    if not haystack_parts:
        return ()
    haystack = " | ".join(haystack_parts)
    inferred: set[str] = set()
    for pattern, plmns in _OSM_OPERATOR_PATTERNS:
        if pattern.search(haystack):
            inferred.update(plmns)
    return tuple(sorted(inferred))


def build_verification_links(
    lat: float,
    lon: float,
    plmn: str | None = None,
    rat: str = "LTE",
) -> dict[str, str]:
    """Build manual verification URLs (CellMapper, OSM, Google Maps, Street View, BIDB, Ofcom).

    When `plmn` is omitted, emits direct per-operator CellMapper links
    (`cellmapper_ee`, `cellmapper_o2`, `cellmapper_three`, `cellmapper_vodafone`)
    so every link opens directly on that provider's towers.
    """
    lat_s = format_coordinate(lat)
    lon_s = format_coordinate(lon)
    rat_norm = rat.strip().upper()
    cm_type = "NR" if rat_norm == "NR" else "LTE"

    def _cm_url(mnc: str) -> str:
        params = {
            "MCC": "234",
            "MNC": mnc,
            "type": cm_type,
            "latitude": lat_s,
            "longitude": lon_s,
            "zoom": "16",
        }
        return f"https://www.cellmapper.net/map?{urllib.parse.urlencode(params)}"

    links: dict[str, str] = {}
    if plmn:
        raw_plmn = plmn.strip()
        mnc = raw_plmn[3:] if re.fullmatch(r"234\d{2,3}", raw_plmn) else normalize_uk_plmn(raw_plmn)[3:]
        links["cellmapper"] = _cm_url(mnc)
    else:
        links["cellmapper_ee"] = _cm_url("30")
        links["cellmapper_o2"] = _cm_url("10")
        links["cellmapper_three"] = _cm_url("20")
        links["cellmapper_vodafone"] = _cm_url("15")

    links.update(
        {
            "openstreetmap": f"https://www.openstreetmap.org/?mlat={lat_s}&mlon={lon_s}#map=17/{lat_s}/{lon_s}",
            "google_maps": f"https://www.google.com/maps/search/?api=1&query={lat_s},{lon_s}",
            "street_view": f"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={lat_s},{lon_s}",
            "bidb": "https://bidb.uk/",
            "ofcom_map": "https://checker.ofcom.org.uk/en-gb/mobile-coverage",
        }
    )
    return links


def _build_overpass_query(lat: float, lon: float, radius_m: float) -> str:
    """Build an Overpass QL query for mobile phone masts and rooftop antennas."""
    r = int(round(radius_m))
    coord = f"{lat:.6f},{lon:.6f}"
    return (
        "[out:json][timeout:25];\n"
        "(\n"
        f'  node["communication:mobile_phone"="yes"](around:{r},{coord});\n'
        f'  way["communication:mobile_phone"="yes"](around:{r},{coord});\n'
        f'  node["man_made"="mast"]["tower:type"="communication"](around:{r},{coord});\n'
        f'  way["man_made"="mast"]["tower:type"="communication"](around:{r},{coord});\n'
        f'  node["man_made"="tower"]["tower:type"="communication"](around:{r},{coord});\n'
        f'  way["man_made"="tower"]["tower:type"="communication"](around:{r},{coord});\n'
        f'  node["telecom"="antenna"](around:{r},{coord});\n'
        f'  way["telecom"="antenna"](around:{r},{coord});\n'
        ");\n"
        "out center tags;"
    )


def _derive_site_type(tags: dict[str, Any]) -> str | None:
    """Summarize the structure type from OSM mast/tower/antenna tags."""
    for key in ("tower:construction", "tower:type", "man_made", "telecom"):
        val = tags.get(key)
        if val:
            return str(val)
    return None


class OverpassMastClient:
    """Stdlib client for querying physical UK mobile masts from OpenStreetMap Overpass."""

    def __init__(
        self,
        endpoint: str = OVERPASS_API_URL,
        timeout_s: float = 25.0,
        user_agent: str = USER_AGENT,
        fetch_fn: Callable[[str], dict[str, Any]] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.endpoint = endpoint
        self.timeout_s = timeout_s
        self.user_agent = user_agent
        self._sleep_fn = sleep_fn
        self._fetch_fn = fetch_fn or self._default_post_query

    def _default_post_query(self, query: str) -> dict[str, Any]:
        """POST an Overpass QL query with bounded retries on transient errors."""
        data = urllib.parse.urlencode({"data": query}).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint,
            data=data,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": self.user_agent,
            },
            method="POST",
        )
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                last_err = err
                if err.code in (429, 502, 503, 504) and attempt < 2:
                    self._sleep_fn(1.5 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError) as err:
                last_err = err
                if attempt < 2:
                    self._sleep_fn(1.5 * (attempt + 1))
                    continue
                raise
        assert last_err is not None
        raise last_err

    def search_around(
        self,
        lat: float,
        lon: float,
        radius_m: float = 500.0,
        plmn: str | None = None,
        include_untagged: bool = True,
        limit: int = 25,
    ) -> list[OsmMastCandidate]:
        """Search OSM Overpass for physical mobile masts around `(lat, lon)`."""
        if not (_MIN_OVERPASS_RADIUS_M <= radius_m <= _MAX_OVERPASS_RADIUS_M):
            raise ValueError(
                f"radius_m={radius_m} out of range; expected "
                f"{_MIN_OVERPASS_RADIUS_M:.0f}..{_MAX_OVERPASS_RADIUS_M:.0f}"
            )
        norm_plmn = normalize_uk_plmn(plmn) if plmn else None
        # Treat EE 23430 and 23433 as equivalent when matching operator tags.
        match_plmns = {"23430", "23433"} if norm_plmn == "23430" else ({norm_plmn} if norm_plmn else set())

        query = _build_overpass_query(lat, lon, radius_m)
        payload = self._fetch_fn(query)
        elements = payload.get("elements")
        if not isinstance(elements, list):
            return []

        seen: set[tuple[str, int]] = set()
        candidates: list[OsmMastCandidate] = []

        for el in elements:
            if not isinstance(el, dict):
                continue
            osm_type = str(el.get("type", ""))
            osm_id = el.get("id")
            if osm_type not in ("node", "way") or not isinstance(osm_id, int):
                continue
            dedup_key = (osm_type, osm_id)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            if osm_type == "node":
                el_lat = el.get("lat")
                el_lon = el.get("lon")
            else:
                center = el.get("center") if isinstance(el.get("center"), dict) else {}
                el_lat = center.get("lat")
                el_lon = center.get("lon")

            if el_lat is None or el_lon is None:
                continue
            c_lat = float(el_lat)
            c_lon = float(el_lon)

            tags = el.get("tags") if isinstance(el.get("tags"), dict) else {}
            inferred = infer_plmns_from_osm_tags(tags)
            if match_plmns:
                if inferred:
                    if not match_plmns.intersection(inferred):
                        continue
                elif not include_untagged:
                    continue

            dist = haversine_m(lat, lon, c_lat, c_lon)
            if dist > radius_m:
                continue
            brg = bearing_deg(lat, lon, c_lat, c_lon)
            lat_s = format_coordinate(c_lat)
            lon_s = format_coordinate(c_lon)

            candidates.append(
                OsmMastCandidate(
                    osm_type=osm_type,
                    osm_id=osm_id,
                    lat=c_lat,
                    lon=c_lon,
                    distance_m=dist,
                    bearing_deg=brg,
                    cardinal=cardinal_direction(brg),
                    operator=str(tags["operator"]) if tags.get("operator") else None,
                    ref=str(tags["ref"]) if tags.get("ref") else None,
                    name=str(tags["name"]) if tags.get("name") else None,
                    height=str(tags["height"]) if tags.get("height") else None,
                    site_type=_derive_site_type(tags),
                    inferred_plmns=inferred,
                    osm_url=f"https://www.openstreetmap.org/{osm_type}/{osm_id}",
                    google_maps_url=f"https://www.google.com/maps/search/?api=1&query={lat_s},{lon_s}",
                    street_view_url=f"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={lat_s},{lon_s}",
                )
            )

        candidates.sort(key=lambda item: (item.distance_m, item.osm_type, item.osm_id))
        return candidates[: max(0, limit)]


class VoaMastClient:
    """Stdlib client querying VOA rated UK telecom mast/rooftop sites (OGL v3.0)."""

    def __init__(
        self,
        endpoint: str = VOA_SITES_API_URL,
        timeout_s: float = 15.0,
        user_agent: str = USER_AGENT,
        fetch_fn: Callable[[str], dict[str, Any]] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.endpoint = endpoint
        self.timeout_s = timeout_s
        self.user_agent = user_agent
        self._sleep_fn = sleep_fn
        self._fetch_fn = fetch_fn or (
            lambda url: _default_get_json(
                url,
                timeout_s=self.timeout_s,
                user_agent=self.user_agent,
                sleep_fn=self._sleep_fn,
            )
        )

    def search_around(
        self,
        lat: float,
        lon: float,
        radius_m: float = 1000.0,
        plmn: str | None = None,
        include_untagged: bool = True,
        limit: int = 25,
    ) -> list[VoaMastCandidate]:
        """Return VOA rated telecom sites within `radius_m` metres of `(lat, lon)`."""
        if not (_MIN_OVERPASS_RADIUS_M <= radius_m <= _MAX_OVERPASS_RADIUS_M):
            raise ValueError(
                f"radius_m={radius_m} out of range; expected "
                f"{_MIN_OVERPASS_RADIUS_M:.0f}..{_MAX_OVERPASS_RADIUS_M:.0f}"
            )
        norm_plmn = normalize_uk_plmn(plmn) if plmn else None
        match_plmns = {"23430", "23433"} if norm_plmn == "23430" else ({norm_plmn} if norm_plmn else set())

        cos_lat = max(0.01, math.cos(math.radians(lat)))
        d_lat = radius_m / 111_320.0
        d_lon = radius_m / (111_320.0 * cos_lat)
        params = urllib.parse.urlencode(
            {
                "ne_lat": f"{lat + d_lat:.6f}",
                "ne_lng": f"{lon + d_lon:.6f}",
                "sw_lat": f"{lat - d_lat:.6f}",
                "sw_lng": f"{lon - d_lon:.6f}",
            }
        )
        url = f"{self.endpoint}?{params}"
        payload = self._fetch_fn(url)
        rows = payload.get("data")
        if not isinstance(rows, list):
            return []

        candidates: list[VoaMastCandidate] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                c_lat = float(row["lat"])
                c_lon = float(row["lng"])
            except (KeyError, TypeError, ValueError):
                continue

            dist = haversine_m(lat, lon, c_lat, c_lon)
            if dist > radius_m:
                continue

            prop_id = str(row.get("property identifier") or "").strip()
            biz_name = str(row["business name"]).strip() if row.get("business name") else None
            tag_text = {
                "operator": biz_name or "",
                "name": prop_id,
            }
            inferred = infer_plmns_from_osm_tags(tag_text)
            if match_plmns:
                if inferred:
                    if not match_plmns.intersection(inferred):
                        continue
                elif not include_untagged:
                    continue

            brg = bearing_deg(lat, lon, c_lat, c_lon)
            lat_s = format_coordinate(c_lat)
            lon_s = format_coordinate(c_lon)
            voa_id = row.get("id") if isinstance(row.get("id"), int) else None
            postcode = str(row["postcode"]).strip() if row.get("postcode") else None
            uarn = str(row["uarn"]).strip() if row.get("uarn") else None

            candidates.append(
                VoaMastCandidate(
                    voa_id=voa_id,
                    uarn=uarn,
                    property_identifier=prop_id or "(unnamed site)",
                    business_name=biz_name,
                    postcode=postcode,
                    lat=c_lat,
                    lon=c_lon,
                    distance_m=dist,
                    bearing_deg=brg,
                    cardinal=cardinal_direction(brg),
                    inferred_plmns=inferred,
                    google_maps_url=f"https://www.google.com/maps/search/?api=1&query={lat_s},{lon_s}",
                    street_view_url=f"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={lat_s},{lon_s}",
                )
            )

        candidates.sort(key=lambda item: (item.distance_m, item.property_identifier))
        return candidates[: max(0, limit)]


def _format_site_cells(site: CdxSite) -> str:
    """Return a compact summary of a site's RATs and bands."""
    rats = sorted({cell.rat for cell in site.cells})
    bands = sorted({band for cell in site.cells for band in cell.bands})
    parts: list[str] = []
    if rats:
        parts.append("/".join(rats))
    if bands:
        parts.append("B" + ",".join(str(b) for b in bands))
    return " ".join(parts) or "-"


def _print_single_location_report(
    resolved: ResolvedLocation,
    radius_m: float,
    plmn: str | None,
    cdx_provided: bool,
    cdx_matches: list[NearbyCdxSite],
    voa_candidates: list[VoaMastCandidate],
    voa_skipped: bool,
    osm_candidates: list[OsmMastCandidate],
    osm_skipped: bool,
    links: dict[str, str],
) -> None:
    """Print a human-readable physical mast report for a single location."""
    lat_s = format_coordinate(resolved.lat)
    lon_s = format_coordinate(resolved.lon)
    print(f"Location: {resolved.query} -> {lat_s}, {lon_s} (radius {radius_m:.0f} m)")
    meta_parts = [
        p
        for p in (resolved.postcode, resolved.admin_district, resolved.country)
        if p
    ]
    if meta_parts:
        print(f"  Area: {' | '.join(meta_parts)}")
    if plmn:
        print(f"  Operator filter: {UK_PLMN_TO_OPERATOR.get(plmn, plmn)} ({plmn})")

    if cdx_provided:
        if cdx_matches:
            print(f"\nNearby confirmed CellDex sites ({len(cdx_matches)}):")
            for item in cdx_matches:
                jv_note = f" [JV: {item.jv_partner}]" if item.jv_partner else ""
                label_note = f' "{item.site.label}"' if item.site.label else ""
                print(
                    f"  {item.distance_m:6.0f} m {item.cardinal:<2} | "
                    f"{item.site.operator:<8} ({item.site.plmn}) | "
                    f"L{item.site.line_no} | {_format_site_cells(item.site)}{label_note}{jv_note}"
                )
        else:
            print("\nNearby confirmed CellDex sites: none in range")

    if not voa_skipped:
        if voa_candidates:
            print(f"\nVOA rated telecom mast sites ({len(voa_candidates)}):")
            for cand in voa_candidates:
                pc = f" [{cand.postcode}]" if cand.postcode else ""
                ops = (
                    " (" + "/".join(UK_PLMN_TO_OPERATOR.get(p, p) for p in cand.inferred_plmns) + ")"
                    if cand.inferred_plmns
                    else ""
                )
                if cand.coord_precision == "exact_o2_csr":
                    dist_str = f"{f'{cand.distance_m:.0f} m':>7}"
                    prec_tag = f"exact (O2 CSR {cand.refined_csr_id or '?'})"
                else:
                    dist_str = f"{f'~{cand.distance_m:.0f} m':>7}"
                    prec_tag = "~approx (VOA postcode/road)"
                print(
                    f"  {dist_str} {cand.cardinal:<2} | {prec_tag} | "
                    f"{cand.property_identifier}{pc}{ops}"
                )
                print(f"             Maps: {cand.google_maps_url}")
                print(f"             Street View: {cand.street_view_url}")
        else:
            print("\nVOA rated telecom mast sites: none found")

    if not osm_skipped:
        if osm_candidates:
            print(f"\nOSM physical mast candidates ({len(osm_candidates)}):")
            for cand in osm_candidates:
                op = cand.operator or "untagged"
                ref = f" ref={cand.ref}" if cand.ref else ""
                name = f' "{cand.name}"' if cand.name else ""
                print(
                    f"  {cand.distance_m:6.0f} m {cand.cardinal:<2} | "
                    f"{cand.osm_type}/{cand.osm_id} | {op}{ref}{name} | {cand.osm_url}"
                )
        else:
            print("\nOSM physical mast candidates: none found")

    print("\nVerification links:")
    for key, url in links.items():
        print(f"  {key:<20}: {url}")


def _run_batch_suggestions(
    cdx_path: Path,
    target_plmn: str,
    radius_m: float,
    use_osm: bool,
    strict_operator: bool,
    limit: int,
    as_json: bool,
) -> int:
    """Emit read-only JV co-location and optional OSM mast suggestions for a PLMN."""
    sites = parse_cdx_sites(cdx_path)
    target_sites = [
        s
        for s in sites
        if s.plmn == target_plmn and s.lat is not None and s.lon is not None
    ]
    overpass = OverpassMastClient() if use_osm else None
    results: list[dict[str, Any]] = []

    for site in target_sites:
        assert site.lat is not None and site.lon is not None
        nearby = find_nearby_cdx_sites(
            sites,
            site.lat,
            site.lon,
            radius_m=radius_m,
            target_plmn=target_plmn,
            exclude_line_no=site.line_no,
        )
        jv_matches = [item for item in nearby if item.jv_partner is not None][:limit]
        osm_matches: list[OsmMastCandidate] = []
        if overpass is not None:
            osm_matches = overpass.search_around(
                site.lat,
                site.lon,
                radius_m=radius_m,
                plmn=target_plmn,
                include_untagged=not strict_operator,
                limit=limit,
            )

        links = build_verification_links(site.lat, site.lon, plmn=target_plmn)
        results.append(
            {
                "site": asdict(site),
                "jv_matches": [asdict(m) for m in jv_matches],
                "osm_candidates": [asdict(c) for c in osm_matches],
                "links": links,
            }
        )

    if as_json:
        print(json.dumps(results, indent=2))
        return 0

    print(
        f"Co-location suggestions for {UK_PLMN_TO_OPERATOR.get(target_plmn, target_plmn)} "
        f"({target_plmn}) in {cdx_path} ({len(results)} confirmed sites, radius {radius_m:.0f} m):"
    )
    for entry in results:
        site_d = entry["site"]
        label = f' "{site_d["label"]}"' if site_d.get("label") else ""
        print(
            f"\nL{site_d['line_no']} {site_d['lat']},{site_d['lon']}{label} "
            f"({len(site_d['cells'])} cells)"
        )
        if entry["jv_matches"]:
            for m in entry["jv_matches"]:
                ms = m["site"]
                mlabel = f' "{ms["label"]}"' if ms.get("label") else ""
                print(
                    f"  JV {m['distance_m']:5.0f} m {m['cardinal']:<2} | "
                    f"{ms['operator']} ({ms['plmn']}) [{m['jv_partner']}] L{ms['line_no']}{mlabel}"
                )
        else:
            print("  JV matches: none in range")
        if use_osm:
            if entry["osm_candidates"]:
                for c in entry["osm_candidates"]:
                    print(
                        f"  OSM {c['distance_m']:4.0f} m {c['cardinal']:<2} | "
                        f"{c['osm_type']}/{c['osm_id']} | {c['operator'] or 'untagged'}"
                    )
            else:
                print("  OSM candidates: none in range")
        print(f"  CellMapper: {entry['links']['cellmapper']}")

    return 0


def configure_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach `masts` subcommand arguments to an existing ArgumentParser."""
    parser.add_argument(
        "location",
        nargs="?",
        default=None,
        help="UK postcode (e.g. 'SW1A 1AA') or WGS84 'lat,lon' pair.",
    )
    parser.add_argument(
        "--radius-m",
        type=float,
        default=500.0,
        help="Search radius in metres (default: 500).",
    )
    parser.add_argument(
        "--plmn",
        default=None,
        help="Optional operator filter: o2/23410, vodafone/23415, three/23420, or ee/23430.",
    )
    parser.add_argument(
        "--cdx",
        type=Path,
        default=None,
        help="Optional local CellDex (.cdx) file for nearby confirmed site & JV matching.",
    )
    parser.add_argument(
        "--suggest-for-plmn",
        default=None,
        help="Batch mode with --cdx: suggest JV/OSM matches for confirmed sites of this PLMN (read-only).",
    )
    parser.add_argument(
        "--osm",
        action="store_true",
        help="Enable Overpass queries during --suggest-for-plmn batch mode.",
    )
    parser.add_argument(
        "--no-osm",
        action="store_true",
        help="Skip OpenStreetMap Overpass queries in single-location mode.",
    )
    parser.add_argument(
        "--no-voa",
        action="store_true",
        help="Skip VOA rated UK telecom mast site queries in single-location mode.",
    )
    parser.add_argument(
        "--no-refine-o2",
        action="store_true",
        help="Skip refining O₂/Cornerstone VOA mast pins via O₂ SpatialBuzz CSR lookup.",
    )
    parser.add_argument(
        "--strict-operator",
        action="store_true",
        help="When --plmn is set, exclude untagged OSM masts.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=15,
        help="Maximum number of OSM/JV candidates to return (default: 15).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output results as JSON.",
    )
    return parser


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    """Build a standalone `masts` ArgumentParser."""
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Find UK physical telecom masts (OSM Overpass), nearby CellDex JV "
            "co-locations, and manual verification links."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return configure_parser(parser)


def run(args: argparse.Namespace) -> int:
    """Execute the `masts` subcommand from parsed argparse arguments."""
    try:
        if args.radius_m <= 0:
            raise ValueError("--radius-m must be positive")
        if args.suggest_for_plmn is not None:
            if args.cdx is None:
                raise ValueError("--suggest-for-plmn requires --cdx <file.cdx>")
            target_plmn = normalize_uk_plmn(args.suggest_for_plmn)
            return _run_batch_suggestions(
                cdx_path=args.cdx,
                target_plmn=target_plmn,
                radius_m=args.radius_m,
                use_osm=bool(args.osm and not args.no_osm),
                strict_operator=bool(args.strict_operator),
                limit=args.limit,
                as_json=bool(args.json),
            )

        if not args.location:
            print("Provide a UK postcode or 'lat,lon' location (or use --cdx with --suggest-for-plmn).", file=sys.stderr)
            return 2

        norm_plmn = normalize_uk_plmn(args.plmn) if args.plmn else None
        resolved = resolve_location(args.location)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    cdx_matches: list[NearbyCdxSite] = []
    if args.cdx is not None:
        sites = parse_cdx_sites(args.cdx)
        cdx_matches = find_nearby_cdx_sites(
            sites,
            resolved.lat,
            resolved.lon,
            radius_m=args.radius_m,
            target_plmn=norm_plmn,
        )[: max(0, args.limit)]

    voa_candidates: list[VoaMastCandidate] = []
    if not args.no_voa:
        voa_client = VoaMastClient()
        try:
            voa_candidates = voa_client.search_around(
                resolved.lat,
                resolved.lon,
                radius_m=args.radius_m,
                plmn=norm_plmn,
                include_untagged=not bool(args.strict_operator),
                limit=args.limit,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except (urllib.error.URLError, TimeoutError, OSError):
            voa_candidates = []
        if voa_candidates and not args.no_refine_o2:
            voa_candidates = refine_voa_candidates_with_o2_csr(
                voa_candidates,
                origin_lat=resolved.lat,
                origin_lon=resolved.lon,
            )

    osm_candidates: list[OsmMastCandidate] = []
    if not args.no_osm:
        client = OverpassMastClient()
        try:
            osm_candidates = client.search_around(
                resolved.lat,
                resolved.lon,
                radius_m=args.radius_m,
                plmn=norm_plmn,
                include_untagged=not bool(args.strict_operator),
                limit=args.limit,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except (urllib.error.URLError, TimeoutError, OSError):
            osm_candidates = []

    links = build_verification_links(resolved.lat, resolved.lon, plmn=norm_plmn)

    if args.json:
        payload = {
            "location": asdict(resolved),
            "radius_m": args.radius_m,
            "plmn": norm_plmn,
            "cdx_matches": [asdict(m) for m in cdx_matches],
            "voa_candidates": [asdict(c) for c in voa_candidates],
            "osm_candidates": [asdict(c) for c in osm_candidates],
            "links": links,
        }
        print(json.dumps(payload, indent=2))
        return 0

    _print_single_location_report(
        resolved=resolved,
        radius_m=args.radius_m,
        plmn=norm_plmn,
        cdx_provided=args.cdx is not None,
        cdx_matches=cdx_matches,
        voa_candidates=voa_candidates,
        voa_skipped=bool(args.no_voa),
        osm_candidates=osm_candidates,
        osm_skipped=bool(args.no_osm),
        links=links,
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Standalone CLI entry point for `masts`."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
