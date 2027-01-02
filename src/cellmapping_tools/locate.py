"""Clean-room UK mobile mast locator from self-recorded GPS drive logs.

Estimates unmapped eNB/gNB coordinates using RSRP-weighted peak estimation combined
with empirically calibrated LTE Timing Advance (`ta`) optimization, then snaps each
estimate to open UK physical mast candidates:
  - Confirmed JV co-location pins from local CellDex (`.cdx`) files
    (Cornerstone O₂↔Vodafone, MBNL EE↔Three, VodafoneThree MOCN).
  - OpenStreetMap physical masts (ODbL) via a single batched Overpass bbox query.
  - VOA rated UK telecom sites (OGL v3.0) via mastdatabase.co.uk.

Does NOT query crowdsourced cell databases (OpenCelliD, BeaconDB) and does NOT
scrape CellMapper. Zero runtime dependencies (Python 3.10+ standard library only).
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.error
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from cellmapping_tools.azimuths import (
    MeasurementSample,
    haversine_m,
    load_log_samples,
    sample_cell_identity,
)
from cellmapping_tools.cdx_ops import _parse_plmn_filter, collect_cdx_files
from cellmapping_tools.celldex import format_coordinate
from cellmapping_tools.masts import (
    JV_PARTNERS,
    UK_PLMN_TO_OPERATOR,
    OsmMastCandidate,
    OverpassMastClient,
    VoaMastClient,
    _derive_site_type,
    bearing_deg,
    cardinal_direction,
    infer_plmns_from_osm_tags,
    parse_cdx_sites,
)

_LTE_TA_STEP_M = 78.12
_DEFAULT_TA_BIAS_M = 150.0
_DEFAULT_MIN_POINTS = 8
_DEFAULT_MIN_SECTORS = 1
_DEFAULT_MAX_GPS_ACCURACY_M = 50.0
_DEFAULT_CANDIDATE_RADIUS_M = 400.0
_DEFAULT_LIMIT = 20
_DEFAULT_GNB_BITS = 22
_MAX_BBOX_SPAN_DEG = 0.6
_MIN_TA_POINTS = 5
_CONFIDENCE_ORDER = {"very_high": 0, "high": 1, "medium": 2, "low": 3}
_CONFIDENCE_LABELS = {
    "very_high": "VERY HIGH",
    "high": "HIGH",
    "medium": "MEDIUM",
    "low": "LOW",
}
_CORROBORATE_MAX_DISTANCE_M = 250.0


@dataclass(frozen=True)
class PhysicalMastMatch:
    """Candidate physical UK mast near an RF-estimated node location."""

    source: str  # "cdx_jv", "osm", or "voa"
    label: str
    lat: float
    lon: float
    distance_m: float
    bearing_deg: float
    cardinal: str
    operator_match: bool
    jv_partner: str | None
    coord_precision: str
    google_maps_url: str
    street_view_url: str
    osm_url: str | None = None


@dataclass(frozen=True)
class NodeLocationEstimate:
    """Clean-room RF/TA location estimate for one logged eNB/gNB node."""

    plmn: str
    operator: str
    rat: str
    node_id: str
    sectors: tuple[str, ...]
    est_lat: float
    est_lon: float
    method: str  # "ta+rsrp" or "rsrp"
    confidence: str  # "very_high", "high", "medium", or "low"
    spatial_points: int
    raw_samples: int
    ta_points: int
    max_rsrp_dbm: float | None
    spread_m: float
    google_maps_url: str
    street_view_url: str
    already_mapped_error_m: float | None = None
    candidates: tuple[PhysicalMastMatch, ...] = ()
    active_sectors: int = 0
    track_aspect: float = 0.0


@dataclass(frozen=True)
class LocateRunReport:
    """Aggregated result produced by `locate_nodes_from_logs`."""

    log_files: tuple[str, ...]
    total_samples_loaded: int
    skipped_log_rows: int
    candidate_nodes_found: int
    shown_nodes: int
    skipped_already_mapped: int
    osm_masts_loaded: int
    estimates: tuple[NodeLocationEstimate, ...]


def _maps_and_sv_urls(lat: float, lon: float) -> tuple[str, str]:
    """Return `(google_maps_url, street_view_url)` formatted for WGS84 coordinates."""
    lat_s = format_coordinate(lat)
    lon_s = format_coordinate(lon)
    return (
        f"https://www.google.com/maps/search/?api=1&query={lat_s},{lon_s}",
        f"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={lat_s},{lon_s}",
    )


def _jv_info(target_plmn: str, other_plmn: str) -> str | None:
    """Return UK JV partnership label if `target_plmn` and `other_plmn` share a JV."""
    t_norm = "23430" if target_plmn == "23433" else target_plmn
    o_norm = "23430" if other_plmn == "23433" else other_plmn
    return JV_PARTNERS.get((t_norm, o_norm)) or JV_PARTNERS.get((o_norm, t_norm))


def _operator_match_plmns(target_plmn: str, inferred_plmns: Sequence[str]) -> tuple[bool, str | None]:
    """Return `(operator_match, jv_partner)` comparing a target PLMN to candidate tags."""
    if not inferred_plmns:
        return (False, None)
    t_norm = "23430" if target_plmn == "23433" else target_plmn
    norm_inferred = ["23430" if p == "23433" else p for p in inferred_plmns]
    if t_norm in norm_inferred:
        return (True, None)
    for other in norm_inferred:
        jv = _jv_info(t_norm, other)
        if jv is not None:
            return (True, jv)
    return (False, None)


def _rsrp_weighted_centroid(points: Sequence[MeasurementSample]) -> tuple[float, float]:
    """Compute an RSRP-weighted centroid (falling back to uniform mean when RSRP is missing)."""
    rsrps = [p.rsrp_dbm for p in points if p.rsrp_dbm is not None]
    if not rsrps:
        n = float(len(points))
        return (sum(p.lat for p in points) / n, sum(p.lon for p in points) / n)
    max_rsrp = max(rsrps)
    sum_w = 0.0
    sum_lat = 0.0
    sum_lon = 0.0
    for p in points:
        w = 10.0 ** ((p.rsrp_dbm - max_rsrp) / 10.0) if p.rsrp_dbm is not None else 0.1
        sum_w += w
        sum_lat += w * p.lat
        sum_lon += w * p.lon
    return (sum_lat / sum_w, sum_lon / sum_w)


def _refine_with_lte_ta(
    lat0: float,
    lon0: float,
    ta_points: Sequence[tuple[float, float, float]],
) -> tuple[float, float]:
    """Refine an initial RSRP peak estimate using robust Huber loss over LTE TA rings."""
    cos_lat = max(0.01, math.cos(math.radians(lat0)))
    best_lat, best_lon = lat0, lon0
    for half_m, step_m in ((800.0, 50.0), (100.0, 10.0)):
        best_loss = float("inf")
        c_lat, c_lon = best_lat, best_lon
        steps = int(half_m / step_m)
        for dy in range(-steps, steps + 1):
            cand_lat = c_lat + (dy * step_m) / 111_320.0
            for dx in range(-steps, steps + 1):
                cand_lon = c_lon + (dx * step_m) / (111_320.0 * cos_lat)
                loss = 0.0
                for plat, plon, target_d in ta_points:
                    err = haversine_m(cand_lat, cand_lon, plat, plon) - target_d
                    loss += (err * err) / (1.0 + (err / 250.0) ** 2)
                d_prior = haversine_m(cand_lat, cand_lon, lat0, lon0)
                loss += 0.05 * d_prior * d_prior
                if loss < best_loss:
                    best_loss = loss
                    best_lat, best_lon = cand_lat, cand_lon
    return (best_lat, best_lon)


def _compute_track_aspect(points: Sequence[MeasurementSample]) -> float:
    """Return 2D PCA minor/major axis ratio of unique `~11 m` coords (`0` = line, `1` = circle)."""
    unique = list({(round(p.lat, 4), round(p.lon, 4)) for p in points})
    if len(unique) < 3:
        return 0.0
    mean_lat = sum(u[0] for u in unique) / len(unique)
    mean_lon = sum(u[1] for u in unique) / len(unique)
    cos_lat = max(0.01, math.cos(math.radians(mean_lat)))
    xs = [(u[1] - mean_lon) * 111_320.0 * cos_lat for u in unique]
    ys = [(u[0] - mean_lat) * 111_320.0 for u in unique]
    n = float(len(unique))
    cxx = sum(x * x for x in xs) / n
    cyy = sum(y * y for y in ys) / n
    cxy = sum(x * y for x, y in zip(xs, ys, strict=True)) / n
    trace = cxx + cyy
    det = cxx * cyy - cxy * cxy
    disc = math.sqrt(max(0.0, (trace * trace) / 4.0 - det))
    lam1 = trace / 2.0 + disc
    lam2 = max(0.0, trace / 2.0 - disc)
    if lam1 <= 1.0:
        return 0.0
    return round(math.sqrt(lam2 / lam1), 2)


def _apply_candidate_confidence_boost(est: NodeLocationEstimate) -> NodeLocationEstimate:
    """Promote confidence cautiously using corroborated physical mast candidates.

    - `high` -> `very_high`: only with an **exact** operator-matched pin (`cdx_jv` or `osm`)
      within `150 m` and strong RSRP (`>= -95 dBm`); approximate VOA centroids never promote
      to `very_high`.
    - `medium` -> `high`: requires `>= 2` active sectors, `>= 15` spatial points, RSRP
      `>= -90 dBm`, and an operator-matched candidate within `250 m`.
    - `low`: never promoted.
    """
    if est.confidence == "low":
        return est
    max_rsrp = est.max_rsrp_dbm
    if est.confidence == "high":
        has_exact = any(
            c.source in ("cdx_jv", "osm") and c.operator_match and c.distance_m <= 150.0
            for c in est.candidates
        )
        if has_exact and max_rsrp is not None and max_rsrp >= -95.0:
            return replace(est, confidence="very_high")
        return est
    if est.confidence == "medium":
        has_corroboration = any(
            c.operator_match and c.distance_m <= _CORROBORATE_MAX_DISTANCE_M
            for c in est.candidates
        )
        if (
            has_corroboration
            and est.active_sectors >= 2
            and est.spatial_points >= 15
            and max_rsrp is not None
            and max_rsrp >= -90.0
        ):
            return replace(est, confidence="high")
    return est


def estimate_node_location(
    plmn: str,
    rat: str,
    node_id: str,
    samples: Sequence[tuple[MeasurementSample, str]],
    *,
    min_points: int = _DEFAULT_MIN_POINTS,
    min_sectors: int = _DEFAULT_MIN_SECTORS,
    max_gps_accuracy_m: float = _DEFAULT_MAX_GPS_ACCURACY_M,
    ta_bias_m: float = _DEFAULT_TA_BIAS_M,
) -> NodeLocationEstimate | None:
    """Estimate a single node's location from its `(MeasurementSample, sector)` readings."""
    # Filter accuracy and deduplicate to ~11 m spatial-sector buckets.
    raw_valid = 0
    buckets: dict[tuple[float, float, str], MeasurementSample] = {}
    for sample, sector in samples:
        if (
            max_gps_accuracy_m > 0
            and sample.accuracy_m is not None
            and sample.accuracy_m > max_gps_accuracy_m
        ):
            continue
        raw_valid += 1
        key = (round(sample.lat, 4), round(sample.lon, 4), sector)
        existing = buckets.get(key)
        if existing is None:
            buckets[key] = sample
            continue
        old_r = existing.rsrp_dbm
        new_r = sample.rsrp_dbm
        if new_r is not None and (old_r is None or new_r > old_r):
            # Preserve a valid TA reading if the stronger RSRP fix lacked one.
            buckets[key] = replace(sample, ta=sample.ta if sample.ta is not None else existing.ta)
        elif existing.ta is None and sample.ta is not None:
            buckets[key] = replace(existing, ta=sample.ta)

    points = list(buckets.values())
    sector_counts: dict[str, int] = {}
    for _, _, sec in buckets:
        sector_counts[sec] = sector_counts.get(sec, 0) + 1
    sectors = tuple(sorted(sector_counts))
    active_sectors = sum(1 for count in sector_counts.values() if count >= 3)
    if len(points) < min_points or len(sectors) < min_sectors:
        return None

    track_aspect = _compute_track_aspect(points)
    lat0, lon0 = _rsrp_weighted_centroid(points)
    ta_points = [
        (p.lat, p.lon, max(20.0, (p.ta + 0.5) * _LTE_TA_STEP_M - ta_bias_m))
        for p in points
        if p.ta is not None
    ]
    if rat == "lte" and len(ta_points) >= _MIN_TA_POINTS:
        est_lat, est_lon = _refine_with_lte_ta(lat0, lon0, ta_points)
        method = "ta+rsrp"
    else:
        est_lat, est_lon = lat0, lon0
        method = "rsrp"

    rsrps = [p.rsrp_dbm for p in points if p.rsrp_dbm is not None]
    max_rsrp = max(rsrps) if rsrps else None
    spread_m = max(haversine_m(est_lat, est_lon, p.lat, p.lon) for p in points)

    # Calibrated against confirmed UK O2 SpatialBuzz ground truth:
    # TA + multi-sector + 2D track diversity + reasonable signal separates ~30-65 m locks
    # from far-field single-sector straight-road ambiguities.
    if (
        method == "ta+rsrp"
        and len(ta_points) >= 10
        and active_sectors >= 2
        and track_aspect >= 0.20
        and (len(ta_points) >= 20 or (max_rsrp is not None and max_rsrp >= -95.0))
    ):
        confidence = "very_high"
    elif (
        method == "ta+rsrp"
        and len(ta_points) >= 10
        and (active_sectors >= 2 or (track_aspect >= 0.20 and max_rsrp is not None and max_rsrp >= -95.0))
    ):
        confidence = "high"
    elif (
        (method == "ta+rsrp" and (active_sectors >= 2 or (max_rsrp is not None and max_rsrp >= -105.0)))
        or (
            active_sectors >= 2
            and len(points) >= 12
            and max_rsrp is not None
            and max_rsrp >= -85.0
        )
        or (max_rsrp is not None and max_rsrp >= -75.0 and len(points) >= 10)
    ):
        confidence = "medium"
    else:
        confidence = "low"

    gmaps_url, sv_url = _maps_and_sv_urls(est_lat, est_lon)
    return NodeLocationEstimate(
        plmn=plmn,
        operator=UK_PLMN_TO_OPERATOR.get(plmn, plmn),
        rat=rat,
        node_id=node_id,
        sectors=sectors,
        est_lat=round(est_lat, 6),
        est_lon=round(est_lon, 6),
        method=method,
        confidence=confidence,
        spatial_points=len(points),
        raw_samples=raw_valid,
        ta_points=len(ta_points),
        max_rsrp_dbm=max_rsrp,
        spread_m=round(spread_m, 1),
        google_maps_url=gmaps_url,
        street_view_url=sv_url,
        active_sectors=active_sectors,
        track_aspect=track_aspect,
    )


def _build_overpass_bbox_query(south: float, west: float, north: float, east: float) -> str:
    """Build a single Overpass QL query covering all UK mobile mast elements in a bbox."""
    bbox = f"{south:.5f},{west:.5f},{north:.5f},{east:.5f}"
    return (
        "[out:json][timeout:30];\n"
        "(\n"
        f'  node["man_made"="mast"]["tower:type"="communication"]({bbox});\n'
        f'  way["man_made"="mast"]["tower:type"="communication"]({bbox});\n'
        f'  node["man_made"="tower"]["tower:type"="communication"]({bbox});\n'
        f'  way["man_made"="tower"]["tower:type"="communication"]({bbox});\n'
        f'  node["communication:mobile_phone"="yes"]({bbox});\n'
        f'  way["communication:mobile_phone"="yes"]({bbox});\n'
        f'  node["telecom"="antenna"]({bbox});\n'
        f'  way["telecom"="antenna"]({bbox});\n'
        ");\n"
        "out center tags;"
    )


def fetch_osm_masts_in_bbox(
    south: float,
    west: float,
    north: float,
    east: float,
    overpass_client: OverpassMastClient | None = None,
) -> list[OsmMastCandidate]:
    """Fetch and normalize all OSM telecom mast candidates within a bounding box."""
    client = overpass_client or OverpassMastClient()
    query = _build_overpass_bbox_query(south, west, north, east)
    payload = client._fetch_fn(query)
    elements = payload.get("elements")
    if not isinstance(elements, list):
        return []

    seen: set[tuple[str, int]] = set()
    masts: list[OsmMastCandidate] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        osm_type = str(el.get("type", ""))
        osm_id = el.get("id")
        if osm_type not in ("node", "way") or not isinstance(osm_id, int):
            continue
        key = (osm_type, osm_id)
        if key in seen:
            continue
        seen.add(key)

        if osm_type == "node":
            el_lat, el_lon = el.get("lat"), el.get("lon")
        else:
            center = el.get("center") if isinstance(el.get("center"), dict) else {}
            el_lat, el_lon = center.get("lat"), center.get("lon")
        if el_lat is None or el_lon is None:
            continue

        c_lat, c_lon = float(el_lat), float(el_lon)
        tags = el.get("tags") if isinstance(el.get("tags"), dict) else {}
        gmaps_url, sv_url = _maps_and_sv_urls(c_lat, c_lon)
        masts.append(
            OsmMastCandidate(
                osm_type=osm_type,
                osm_id=osm_id,
                lat=c_lat,
                lon=c_lon,
                distance_m=0.0,
                bearing_deg=0.0,
                cardinal="",
                operator=str(tags["operator"]) if tags.get("operator") else None,
                ref=str(tags["ref"]) if tags.get("ref") else None,
                name=str(tags["name"]) if tags.get("name") else None,
                height=str(tags["height"]) if tags.get("height") else None,
                site_type=_derive_site_type(tags),
                inferred_plmns=infer_plmns_from_osm_tags(tags),
                osm_url=f"https://www.openstreetmap.org/{osm_type}/{osm_id}",
                google_maps_url=gmaps_url,
                street_view_url=sv_url,
            )
        )
    return masts


def _load_cdx_index(
    cdx_paths: Sequence[Path] | None,
) -> tuple[dict[tuple[str, str, str], tuple[float, float]], list[tuple[str, float, float, str | None]]]:
    """Return `(node_coords, confirmed_sites)` parsed from optional `--cdx` files."""
    node_coords: dict[tuple[str, str, str], tuple[float, float]] = {}
    confirmed_sites: list[tuple[str, float, float, str | None]] = []
    if not cdx_paths:
        return node_coords, confirmed_sites

    for cdx_file in collect_cdx_files(cdx_paths):
        for site in parse_cdx_sites(cdx_file):
            if site.lat is None or site.lon is None:
                continue
            confirmed_sites.append((site.plmn, site.lat, site.lon, site.label))
            plmn_norm = "23430" if site.plmn == "23433" else site.plmn
            for cell in site.cells:
                if "/" not in cell.identity:
                    continue
                node_id = cell.identity.split("/", 1)[0]
                node_coords[(plmn_norm, cell.rat.lower(), node_id)] = (site.lat, site.lon)
    return node_coords, confirmed_sites


def _match_candidates(
    est: NodeLocationEstimate,
    confirmed_sites: Sequence[tuple[str, float, float, str | None]],
    osm_masts: Sequence[OsmMastCandidate],
    voa_client: VoaMastClient | None,
    *,
    radius_m: float,
    max_matches: int = 3,
) -> tuple[PhysicalMastMatch, ...]:
    """Find and rank physical JV, OSM, and VOA mast candidates around an estimate."""
    matches: list[PhysicalMastMatch] = []

    # 1. Confirmed CellDex JV co-locations (e.g. Cornerstone O2 <-> Vodafone, MBNL EE <-> Three)
    for site_plmn, s_lat, s_lon, s_label in confirmed_sites:
        jv = _jv_info(est.plmn, site_plmn)
        if jv is None:
            continue
        dist = haversine_m(est.est_lat, est.est_lon, s_lat, s_lon)
        if dist > radius_m:
            continue
        brg = bearing_deg(est.est_lat, est.est_lon, s_lat, s_lon)
        gmaps, sv = _maps_and_sv_urls(s_lat, s_lon)
        op_name = UK_PLMN_TO_OPERATOR.get(site_plmn, site_plmn)
        label = f"{s_label} ({op_name})" if s_label else f"{op_name} confirmed site"
        matches.append(
            PhysicalMastMatch(
                source="cdx_jv",
                label=label,
                lat=s_lat,
                lon=s_lon,
                distance_m=round(dist, 1),
                bearing_deg=round(brg, 1),
                cardinal=cardinal_direction(brg),
                operator_match=True,
                jv_partner=jv,
                coord_precision="exact (CellDex JV)",
                google_maps_url=gmaps,
                street_view_url=sv,
            )
        )

    # 2. Exact OSM physical masts
    for m in osm_masts:
        dist = haversine_m(est.est_lat, est.est_lon, m.lat, m.lon)
        if dist > radius_m:
            continue
        brg = bearing_deg(est.est_lat, est.est_lon, m.lat, m.lon)
        op_match, jv = _operator_match_plmns(est.plmn, m.inferred_plmns)
        parts = [p for p in (m.operator, m.name, m.ref, m.site_type) if p]
        label = " | ".join(parts) if parts else f"OSM {m.osm_type}/{m.osm_id}"
        matches.append(
            PhysicalMastMatch(
                source="osm",
                label=label,
                lat=m.lat,
                lon=m.lon,
                distance_m=round(dist, 1),
                bearing_deg=round(brg, 1),
                cardinal=cardinal_direction(brg),
                operator_match=op_match,
                jv_partner=jv,
                coord_precision="exact (OSM)",
                google_maps_url=m.google_maps_url,
                street_view_url=m.street_view_url,
                osm_url=m.osm_url,
            )
        )

    # 3. VOA rated telecom sites (approximate postcode/road centroid)
    if voa_client is not None:
        try:
            voa_hits = voa_client.search_around(est.est_lat, est.est_lon, radius_m=radius_m, limit=10)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError, OSError):
            voa_hits = []
        for v in voa_hits:
            op_match, jv = _operator_match_plmns(est.plmn, v.inferred_plmns)
            label = v.property_identifier
            if v.postcode and v.postcode not in label:
                label = f"{label} [{v.postcode}]"
            matches.append(
                PhysicalMastMatch(
                    source="voa",
                    label=label,
                    lat=v.lat,
                    lon=v.lon,
                    distance_m=round(v.distance_m, 1),
                    bearing_deg=round(v.bearing_deg, 1),
                    cardinal=v.cardinal,
                    operator_match=op_match,
                    jv_partner=jv,
                    coord_precision="~approx (VOA)",
                    google_maps_url=v.google_maps_url,
                    street_view_url=v.street_view_url,
                )
            )

    matches.sort(
        key=lambda item: (
            0 if item.operator_match else 1,
            0 if item.source in ("cdx_jv", "osm") else 1,
            item.distance_m,
        )
    )
    return tuple(matches[:max_matches])


def locate_nodes_from_logs(
    log_paths: Sequence[Path],
    *,
    cdx_paths: Sequence[Path] | None = None,
    plmn_filter: str | None = None,
    rat_filter: str = "all",
    min_points: int = _DEFAULT_MIN_POINTS,
    min_sectors: int = _DEFAULT_MIN_SECTORS,
    max_gps_accuracy_m: float = _DEFAULT_MAX_GPS_ACCURACY_M,
    ta_bias_m: float = _DEFAULT_TA_BIAS_M,
    candidate_radius_m: float = _DEFAULT_CANDIDATE_RADIUS_M,
    min_confidence: str = "low",
    limit: int = _DEFAULT_LIMIT,
    include_mapped: bool = False,
    include_osm: bool = True,
    include_voa: bool = True,
    gnb_bits: int = _DEFAULT_GNB_BITS,
    overpass_client: OverpassMastClient | None = None,
    voa_client: VoaMastClient | None = None,
) -> LocateRunReport:
    """Estimate unmapped mast positions from drive logs and snap to open physical candidates."""
    allowed_plmns = _parse_plmn_filter(plmn_filter)
    node_coords, confirmed_sites = _load_cdx_index(cdx_paths)
    log_files, samples, skipped_rows = load_log_samples(log_paths, include_neighbors=False)

    grouped: dict[tuple[str, str, str], list[tuple[MeasurementSample, str]]] = {}
    for sample in samples:
        if not sample.plmn or sample.rat not in ("lte", "nr"):
            continue
        if allowed_plmns is not None and sample.plmn not in allowed_plmns:
            continue
        if rat_filter != "all" and sample.rat != rat_filter:
            continue
        ident = sample_cell_identity(sample, gnb_bits=gnb_bits)
        if not ident or "/" not in ident:
            continue
        node_id, sector = ident.split("/", 1)
        grouped.setdefault((sample.plmn, sample.rat, node_id), []).append((sample, sector))

    estimates: list[NodeLocationEstimate] = []
    skipped_mapped = 0
    for (plmn, rat, node_id), node_samples in sorted(grouped.items()):
        plmn_norm = "23430" if plmn == "23433" else plmn
        mapped_coord = node_coords.get((plmn_norm, rat, node_id))
        if mapped_coord is not None and not include_mapped:
            skipped_mapped += 1
            continue
        est = estimate_node_location(
            plmn,
            rat,
            node_id,
            node_samples,
            min_points=min_points,
            min_sectors=min_sectors,
            max_gps_accuracy_m=max_gps_accuracy_m,
            ta_bias_m=ta_bias_m,
        )
        if est is None:
            continue
        if mapped_coord is not None:
            err_m = haversine_m(mapped_coord[0], mapped_coord[1], est.est_lat, est.est_lon)
            est = replace(est, already_mapped_error_m=round(err_m, 1))
        estimates.append(est)

    estimates.sort(
        key=lambda e: (
            _CONFIDENCE_ORDER.get(e.confidence, 9),
            -e.active_sectors,
            -e.spatial_points,
        )
    )
    min_rank = _CONFIDENCE_ORDER.get(min_confidence, 3)
    # Snap a wider pool when filtering by min_confidence so corroborated promotions are retained.
    if limit <= 0:
        pool = estimates
    elif min_confidence != "low":
        pool = estimates[: max(limit * 2, 30)]
    else:
        pool = estimates[:limit]

    osm_masts: list[OsmMastCandidate] = []
    if include_osm and pool:
        client = overpass_client or OverpassMastClient()
        pad_deg = (candidate_radius_m + 100.0) / 111_320.0
        south = min(e.est_lat for e in pool) - pad_deg
        north = max(e.est_lat for e in pool) + pad_deg
        west = min(e.est_lon for e in pool) - pad_deg * 1.6
        east = max(e.est_lon for e in pool) + pad_deg * 1.6
        try:
            if (north - south) <= _MAX_BBOX_SPAN_DEG and (east - west) <= _MAX_BBOX_SPAN_DEG:
                osm_masts = fetch_osm_masts_in_bbox(south, west, north, east, overpass_client=client)
            else:
                seen_osm: set[tuple[str, int]] = set()
                for idx, e in enumerate(pool):
                    if idx > 0 and overpass_client is None:
                        time.sleep(1.0)
                    for m in client.search_around(e.est_lat, e.est_lon, radius_m=candidate_radius_m, limit=10):
                        key = (m.osm_type, m.osm_id)
                        if key not in seen_osm:
                            seen_osm.add(key)
                            osm_masts.append(m)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError, OSError):
            osm_masts = []

    active_voa = (voa_client or VoaMastClient()) if include_voa else None
    snapped_all: list[NodeLocationEstimate] = []
    for idx, est in enumerate(pool):
        if active_voa is not None and idx > 0 and voa_client is None:
            time.sleep(0.15)
        cands = _match_candidates(
            est,
            confirmed_sites,
            osm_masts,
            active_voa,
            radius_m=candidate_radius_m,
        )
        snapped_all.append(_apply_candidate_confidence_boost(replace(est, candidates=cands)))

    snapped_all.sort(
        key=lambda e: (
            _CONFIDENCE_ORDER.get(e.confidence, 9),
            -e.active_sectors,
            -e.spatial_points,
        )
    )
    filtered = [e for e in snapped_all if _CONFIDENCE_ORDER.get(e.confidence, 9) <= min_rank]
    snapped = filtered if limit <= 0 else filtered[:limit]
    candidate_nodes_found = len(filtered) if min_confidence != "low" else len(estimates)

    return LocateRunReport(
        log_files=tuple(log_files),
        total_samples_loaded=len(samples),
        skipped_log_rows=skipped_rows,
        candidate_nodes_found=candidate_nodes_found,
        shown_nodes=len(snapped),
        skipped_already_mapped=skipped_mapped,
        osm_masts_loaded=len(osm_masts),
        estimates=tuple(snapped),
    )


def configure_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach `locate` subcommand arguments to an existing ArgumentParser."""
    parser.add_argument(
        "--logs",
        required=True,
        nargs="+",
        type=Path,
        help="Self-recorded GPS + serving-cell log files/directories.",
    )
    parser.add_argument(
        "--cdx",
        nargs="+",
        type=Path,
        default=None,
        help="Confirmed .cdx file(s)/directories (skips mapped nodes & matches JV co-locations).",
    )
    parser.add_argument(
        "--plmn",
        default=None,
        help="Optional operator filter (ee/23430, vodafone/23415, three/23420, o2/23410).",
    )
    parser.add_argument(
        "--rat",
        choices=("all", "lte", "nr"),
        default="all",
        help="Filter to LTE, NR, or both (default: all).",
    )
    parser.add_argument(
        "--min-points",
        type=int,
        default=_DEFAULT_MIN_POINTS,
        help=f"Minimum ~11 m spatial-sector points per node (default: {_DEFAULT_MIN_POINTS}).",
    )
    parser.add_argument(
        "--min-sectors",
        type=int,
        default=_DEFAULT_MIN_SECTORS,
        help=f"Minimum distinct sectors per node (default: {_DEFAULT_MIN_SECTORS}).",
    )
    parser.add_argument(
        "--max-gps-accuracy-m",
        type=float,
        default=_DEFAULT_MAX_GPS_ACCURACY_M,
        help=f"Ignore samples with GPS accuracy worse than this (default: {_DEFAULT_MAX_GPS_ACCURACY_M:.0f} m).",
    )
    parser.add_argument(
        "--ta-bias-m",
        type=float,
        default=_DEFAULT_TA_BIAS_M,
        help=f"Subtracted LTE TA bias offset in metres (default: {_DEFAULT_TA_BIAS_M:.0f} m).",
    )
    parser.add_argument(
        "--candidate-radius-m",
        type=float,
        default=_DEFAULT_CANDIDATE_RADIUS_M,
        help=f"Search radius for OSM/VOA/JV candidate snapping (default: {_DEFAULT_CANDIDATE_RADIUS_M:.0f} m).",
    )
    parser.add_argument(
        "--min-confidence",
        choices=("low", "medium", "high", "very_high"),
        default="low",
        help="Minimum confidence tier to display (default: low).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=_DEFAULT_LIMIT,
        help=f"Maximum nodes to display/snap (0 = all; default: {_DEFAULT_LIMIT}).",
    )
    parser.add_argument(
        "--include-mapped",
        action="store_true",
        help="Include nodes already in --cdx and report error vs confirmed coordinates.",
    )
    parser.add_argument(
        "--no-osm",
        action="store_true",
        help="Skip OpenStreetMap Overpass mast snapping.",
    )
    parser.add_argument(
        "--no-voa",
        action="store_true",
        help="Skip VOA rated telecom site snapping.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output JSON report.",
    )
    return parser


def _print_locate_report(report: LocateRunReport) -> None:
    """Print a human-readable summary of estimated node locations and candidate masts."""
    print(
        f"Loaded {report.total_samples_loaded} serving sample(s) from {len(report.log_files)} "
        f"log file(s) (skipped {report.skipped_log_rows} row(s))"
    )
    print(
        f"Nodes meeting thresholds: {report.candidate_nodes_found} "
        f"(showing {report.shown_nodes}, skipped {report.skipped_already_mapped} already mapped, "
        f"OSM masts cached: {report.osm_masts_loaded})"
    )
    if not report.estimates:
        print("\nNo matching nodes met the requested thresholds.")
        return

    for est in report.estimates:
        rsrp_s = f"{est.max_rsrp_dbm:.0f} dBm" if est.max_rsrp_dbm is not None else "n/a"
        err_s = (
            f" | err_vs_cdx={est.already_mapped_error_m:.1f} m"
            if est.already_mapped_error_m is not None
            else ""
        )
        conf_lbl = _CONFIDENCE_LABELS.get(est.confidence, est.confidence.upper())
        print(
            f"\n[{conf_lbl:<9}] {est.operator} ({est.plmn}) {est.rat.upper()} "
            f"node {est.node_id} -> {est.est_lat:.6f}, {est.est_lon:.6f} ({est.method})"
        )
        print(
            f"  sectors={len(est.sectors)} (act={est.active_sectors}, {','.join(est.sectors[:6])}) | "
            f"pts={est.spatial_points}/{est.raw_samples} | ta={est.ta_points} | "
            f"aspect={est.track_aspect:.2f} | max_rsrp={rsrp_s}{err_s}"
        )
        print(f"  Est Maps: {est.google_maps_url}")
        print(f"  Est SV:   {est.street_view_url}")
        if est.candidates:
            print("  Physical candidates:")
            for cand in est.candidates:
                match_tag = " [MATCH]" if cand.operator_match else ""
                jv_tag = f" ({cand.jv_partner})" if cand.jv_partner else ""
                print(
                    f"    {cand.distance_m:5.0f} m {cand.cardinal:<2} | {cand.coord_precision}"
                    f"{match_tag}{jv_tag} | {cand.label}"
                )
                print(f"           Maps: {cand.google_maps_url}")
                print(f"           SV:   {cand.street_view_url}")
        else:
            print("  Physical candidates: none in radius")


def run(args: argparse.Namespace) -> int:
    """Execute the `locate` subcommand."""
    try:
        report = locate_nodes_from_logs(
            args.logs,
            cdx_paths=args.cdx,
            plmn_filter=args.plmn,
            rat_filter=args.rat,
            min_points=args.min_points,
            min_sectors=args.min_sectors,
            max_gps_accuracy_m=args.max_gps_accuracy_m,
            ta_bias_m=args.ta_bias_m,
            candidate_radius_m=args.candidate_radius_m,
            min_confidence=args.min_confidence,
            limit=args.limit,
            include_mapped=bool(args.include_mapped),
            include_osm=not bool(args.no_osm),
            include_voa=not bool(args.no_voa),
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(asdict(report), indent=2))
        return 0

    _print_locate_report(report)
    return 0
