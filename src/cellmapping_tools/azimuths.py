"""Clean-room sector azimuth estimation from self-recorded GPS + serving-cell logs.

Estimates antenna azimuths (`az=0..359`) for confirmed CellDex (`.cdx`) sites strictly
from user-supplied GPS-tagged measurement logs (CSV/TSV/NTM/gz, JSON/NDJSON/GeoJSON,
or read-only SQLite/GeoPackage including Tower Collector and Android Network Survey
exports). Uses RSRP-weighted circular statistics with spatial grid deduplication to
avoid stationary dwell-time bias.

Zero runtime dependencies (Python 3.10+ standard library only). Does NOT query
crowdsourced databases or scrape CellMapper.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import math
import re
import sqlite3
import statistics
import struct
import sys
import urllib.parse
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from cellmapping_tools.cdx_ops import _parse_plmn_filter, collect_cdx_files
from cellmapping_tools.celldex import NCI_BITS, _split_kv, _split_line, validate_celldex

_EARTH_RADIUS_M = 6_371_000.0
_DEFAULT_MIN_SAMPLES = 5
_DEFAULT_MIN_DISTANCE_M = 50.0
_DEFAULT_MAX_DISTANCE_M = 10_000.0
_DEFAULT_MAX_GPS_ACCURACY_M = 50.0
_DEFAULT_MIN_CONCENTRATION = 0.45
_DEFAULT_GNB_BITS = 22

_TEXT_LOG_SUFFIXES = frozenset({".csv", ".tsv", ".ntm", ".txt"})
_JSON_LOG_SUFFIXES = frozenset({".json", ".jsonl", ".ndjson", ".geojson"})
_SQLITE_LOG_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3", ".gpkg"})
_ALL_LOG_SUFFIXES = _TEXT_LOG_SUFFIXES | _JSON_LOG_SUFFIXES | _SQLITE_LOG_SUFFIXES

_AZ_TOKEN_RE = re.compile(r"(?<!\S)az=\S+", re.IGNORECASE)
_SLASH_ID_RE = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*$")
_PLMN_DIGITS_RE = re.compile(r"^\d{5,6}$")
_NAME_RAT_RE = re.compile(r"(?:^|[^a-z0-9])(lte|nr|umts|gsm)(?:[^a-z0-9]|$)", re.IGNORECASE)
_UNAVAILABLE_CELL_IDS = frozenset({0, 268_435_455, 2_147_483_647, 68_719_476_735})
_GPKG_ENVELOPE_BYTES: dict[int, int] = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
_TRUTHY = frozenset({"1", "true", "yes", "y", "t"})
_FALSY = frozenset({"0", "false", "no", "n", "f"})


@dataclass(frozen=True)
class MeasurementSample:
    """Single GPS-tagged serving or neighbor cell measurement loaded from user logs."""

    plmn: str | None
    rat: str
    node_id: int | None
    cell_id: int | None
    full_id: int | None
    lat: float
    lon: float
    rsrp_dbm: float | None = None
    accuracy_m: float | None = None
    serving: bool = True
    ta: int | None = None


@dataclass(frozen=True)
class CellAzimuthEstimate:
    """Computed circular-mean azimuth estimate for a single confirmed cell."""

    plmn: str
    rat: str
    identity: str
    mast_lat: float
    mast_lon: float
    azimuth_deg: int
    raw_mean_deg: float
    concentration_r: float
    circular_std_deg: float
    raw_sample_count: int
    spatial_point_count: int
    median_distance_m: float


@dataclass(frozen=True)
class FileAzimuthUpdateStats:
    """Summary counters for one processed `.cdx` file."""

    path: str
    output_path: str
    confirmed_sites: int
    matched_cells: int
    updated_cells: int
    skipped_existing_az: int
    skipped_low_samples: int
    skipped_low_concentration: int
    wrote_file: bool


@dataclass(frozen=True)
class AzimuthRunReport:
    """Aggregated result across all processed log and `.cdx` files."""

    log_files: tuple[str, ...]
    total_samples_loaded: int
    skipped_log_rows: int
    dry_run: bool
    files: tuple[FileAzimuthUpdateStats, ...]
    estimates: tuple[CellAzimuthEstimate, ...]


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in meters between two WGS84 points."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    return 2.0 * _EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return forward initial bearing in `[0.0, 360.0)` clockwise from true North."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_lambda = math.radians(lon2 - lon1)
    y = math.sin(d_lambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(d_lambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def rsrp_weight(rsrp_dbm: float | None) -> float:
    """Return smooth, outlier-resistant sample weight derived from signal level in dBm.

    Clamps `rsrp_dbm` to `[-130.0, -65.0]` so very strong close-range samples do not
    overwhelm a sector, scaling so roughly +12 dB gives ~2x weight. Returns `1.0` when
    no signal measurement is available.
    """
    if rsrp_dbm is None:
        return 1.0
    clamped = max(-130.0, min(-65.0, float(rsrp_dbm)))
    return 10.0 ** ((clamped + 130.0) / 40.0)


def _valid_coord(lat: float, lon: float) -> bool:
    """Check whether `(lat, lon)` is finite, in WGS84 bounds, and not null-island `(0, 0)`."""
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return False
    if lat == 0.0 and lon == 0.0:
        return False
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0


def estimate_azimuth(
    mast_lat: float,
    mast_lon: float,
    samples: Sequence[MeasurementSample],
    *,
    plmn: str,
    rat: str,
    identity: str,
    min_samples: int = _DEFAULT_MIN_SAMPLES,
    min_distance_m: float = _DEFAULT_MIN_DISTANCE_M,
    max_distance_m: float = _DEFAULT_MAX_DISTANCE_M,
    max_gps_accuracy_m: float = _DEFAULT_MAX_GPS_ACCURACY_M,
    min_concentration: float = _DEFAULT_MIN_CONCENTRATION,
    spatial_dedup: bool = True,
) -> tuple[CellAzimuthEstimate | None, str | None]:
    """Estimate a cell's boresight azimuth using RSRP-weighted circular statistics.

    Returns `(estimate, None)` on success, or `(None, reason)` where `reason` is
    `"low_samples"` or `"low_concentration"`.
    """
    filtered: list[tuple[MeasurementSample, float]] = []
    for sample in samples:
        if not _valid_coord(sample.lat, sample.lon):
            continue
        if (
            max_gps_accuracy_m > 0
            and sample.accuracy_m is not None
            and sample.accuracy_m > max_gps_accuracy_m
        ):
            continue
        dist_m = haversine_m(mast_lat, mast_lon, sample.lat, sample.lon)
        if dist_m < min_distance_m or dist_m > max_distance_m:
            continue
        filtered.append((sample, dist_m))

    raw_count = len(filtered)
    if spatial_dedup:
        # Bucket by ~11 m grid so stationary dwell time does not dominate the bearing.
        buckets: dict[tuple[float, float], tuple[MeasurementSample, float]] = {}
        for sample, dist_m in filtered:
            key = (round(sample.lat, 4), round(sample.lon, 4))
            existing = buckets.get(key)
            if existing is None:
                buckets[key] = (sample, dist_m)
                continue
            old_rsrp = existing[0].rsrp_dbm
            new_rsrp = sample.rsrp_dbm
            if new_rsrp is not None and (old_rsrp is None or new_rsrp > old_rsrp):
                buckets[key] = (sample, dist_m)
        points = list(buckets.values())
    else:
        points = filtered

    if len(points) < min_samples:
        return None, "low_samples"

    sum_cos = 0.0
    sum_sin = 0.0
    sum_w = 0.0
    distances: list[float] = []
    for sample, dist_m in points:
        bearing_rad = math.radians(initial_bearing_deg(mast_lat, mast_lon, sample.lat, sample.lon))
        w = rsrp_weight(sample.rsrp_dbm)
        sum_cos += w * math.cos(bearing_rad)
        sum_sin += w * math.sin(bearing_rad)
        sum_w += w
        distances.append(dist_m)

    if sum_w <= 0.0:
        return None, "low_samples"

    concentration = math.hypot(sum_cos, sum_sin) / sum_w
    if concentration < min_concentration:
        return None, "low_concentration"

    raw_mean_deg = (math.degrees(math.atan2(sum_sin, sum_cos)) + 360.0) % 360.0
    # Wrap round(359.7) == 360 back to 0 to satisfy celldex 1's 0..359 bound.
    azimuth_deg = round(raw_mean_deg) % 360
    circular_std_deg = (
        math.degrees(math.sqrt(-2.0 * math.log(max(concentration, 1e-12))))
        if concentration < 1.0
        else 0.0
    )

    return (
        CellAzimuthEstimate(
            plmn=plmn,
            rat=rat,
            identity=identity,
            mast_lat=mast_lat,
            mast_lon=mast_lon,
            azimuth_deg=azimuth_deg,
            raw_mean_deg=round(raw_mean_deg, 2),
            concentration_r=round(concentration, 4),
            circular_std_deg=round(circular_std_deg, 2),
            raw_sample_count=raw_count,
            spatial_point_count=len(points),
            median_distance_m=round(float(statistics.median(distances)), 1),
        ),
        None,
    )


def _normalize_key_dict(row: dict[str, Any]) -> dict[str, Any]:
    """Return a dict with stripped, lowercased keys."""
    return {str(k).strip().lower(): v for k, v in row.items() if k is not None}


def _first_present(row: dict[str, Any], keys: Sequence[str]) -> Any:
    """Return the first non-None, non-blank value among `keys`."""
    for key in keys:
        if key in row:
            val = row[key]
            if val is None:
                continue
            if isinstance(val, str) and not val.strip():
                continue
            return val
    return None


def _parse_int_value(value: Any) -> int | None:
    """Parse an integer from int/float/numeric string (ignoring negative sentinels)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        return int(value) if value.is_integer() else None
    text = str(value).strip()
    if not text or text == "-":
        return None
    try:
        if "." in text:
            num = float(text)
            return int(num) if (math.isfinite(num) and num >= 0 and num.is_integer()) else None
        num_i = int(text)
        return num_i if num_i >= 0 else None
    except ValueError:
        return None


def _parse_float_value(value: Any) -> float | None:
    """Parse a finite float from int/float/string."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(str(value).strip())
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def _parse_signal_dbm(value: Any) -> float | None:
    """Parse a signal level in dBm, discarding Android sentinel values."""
    num = _parse_float_value(value)
    if num is None:
        return None
    if num == 0.0 or num == 99.0 or num >= 2_147_483_000.0:
        return None
    if not (-150.0 <= num <= -30.0):
        return None
    return num


def _normalize_plmn_from_row(row: dict[str, Any]) -> str | None:
    """Extract a 5- or 6-digit PLMN from `plmn` or `(mcc, mnc)` fields."""
    raw_plmn = _first_present(row, ("plmn", "operator_plmn"))
    if raw_plmn is not None:
        digits = re.sub(r"\D", "", str(raw_plmn).split(".", 1)[0])
        if _PLMN_DIGITS_RE.match(digits):
            return digits

    raw_mcc = _first_present(row, ("mcc",))
    raw_mnc = _first_present(row, ("mnc",))
    if raw_mcc is None or raw_mnc is None:
        return None
    mcc_i = _parse_int_value(raw_mcc)
    mnc_str = str(raw_mnc).strip()
    if mcc_i is None or not mnc_str:
        return None
    mcc_s = str(mcc_i).zfill(3) if mcc_i < 1000 else str(mcc_i)
    mnc_i = _parse_int_value(mnc_str)
    if mnc_i is None:
        return None
    # Preserve explicit leading zero strings like "005" while padding integer 5 -> "05".
    if re.fullmatch(r"\d{2,3}", mnc_str):
        mnc_s = mnc_str
    elif len(mcc_s) == 3 and mnc_i < 10:
        mnc_s = f"{mnc_i:02d}"
    else:
        mnc_s = str(mnc_i)
    combined = f"{mcc_s}{mnc_s}"
    return combined if _PLMN_DIGITS_RE.match(combined) else None


def _normalize_rat(raw_rat: Any) -> str | None:
    """Normalize diverse RAT/network-type strings into `lte`, `nr`, `umts`, or `gsm`."""
    if raw_rat is None:
        return None
    text = str(raw_rat).strip().lower()
    if not text:
        return None
    if text in ("lte", "4g", "4g+", "lte-a", "lte_ca", "eutran", "volte") or text.startswith("4g"):
        return "lte"
    if (
        text in ("nr", "5g", "5g sa", "5g nsa", "nr_sa", "nr_nsa", "nr5g", "ngran")
        or text.startswith("5g")
        or text.startswith("nr")
    ):
        return "nr"
    if (
        text in ("umts", "3g", "wcdma", "hspa", "hspa+", "hsdpa", "hsupa", "utran", "dc-hspa+")
        or text.startswith("3g")
        or text.startswith("hspa")
    ):
        return "umts"
    if text in ("gsm", "2g", "edge", "gprs", "geran") or text.startswith("2g"):
        return "gsm"
    return None


def _parse_bool_flag(value: Any) -> bool | None:
    """Parse common truthy/falsy representations; return None if unrecognized."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    text = str(value).strip().lower()
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    return None


def _infer_rat_from_name(name: str) -> str | None:
    """Infer RAT (`lte`, `nr`, `umts`, or `gsm`) from a filename or SQL table name."""
    match = _NAME_RAT_RE.search(name)
    return match.group(1).lower() if match else None


def _infer_rat_from_row(row: dict[str, Any], default_rat: str | None = None) -> str | None:
    """Infer RAT from technology-specific column presence when no explicit `rat` column exists."""
    if _first_present(row, ("nci", "narfcn", "nrarfcn", "ssrsrp", "csirsrp")) is not None:
        return "nr"
    if _first_present(row, ("eci", "earfcn", "ltebandwidth")) is not None:
        return "lte"
    if _first_present(row, ("uarfcn", "rscp")) is not None:
        return "umts"
    if (
        _first_present(row, ("bsic", "arfcn")) is not None
        and _first_present(row, ("earfcn", "narfcn", "nrarfcn", "uarfcn")) is None
    ):
        return "gsm"
    return default_rat


def _decode_gpkg_point(blob: Any) -> tuple[float, float] | None:
    """Decode a GeoPackage binary WKB 2D/3D/M/ZM Point into `(lat, lon)`."""
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        return None
    data = bytes(blob)
    if len(data) < 29 or data[:2] != b"GP":
        return None
    flags = data[3]
    if (flags >> 4) & 1:  # empty geometry flag
        return None
    envelope_ind = (flags >> 1) & 0x07
    envelope_len = _GPKG_ENVELOPE_BYTES.get(envelope_ind)
    if envelope_len is None:
        return None
    wkb_offset = 8 + envelope_len
    if len(data) < wkb_offset + 21:
        return None
    byte_order = data[wkb_offset]
    endian = ">" if byte_order == 0 else ("<" if byte_order == 1 else None)
    if endian is None:
        return None
    (geom_type,) = struct.unpack_from(f"{endian}I", data, wkb_offset + 1)
    if geom_type not in (1, 1001, 2001, 3001):
        return None
    lon, lat = struct.unpack_from(f"{endian}dd", data, wkb_offset + 5)
    if not _valid_coord(lat, lon):
        return None
    return (lat, lon)


def _parse_timing_advance(value: Any) -> int | None:
    """Parse a valid LTE/NR Timing Advance step (`0 <= ta < 1282`), ignoring sentinels."""
    ta_val = _parse_int_value(value)
    if ta_val is None or ta_val >= 1282:
        return None
    return ta_val


def _normalize_row_to_sample(
    raw_row: dict[str, Any],
    *,
    include_neighbors: bool = False,
    default_rat: str | None = None,
) -> MeasurementSample | None:
    """Convert a flexible log row dict into a `MeasurementSample`, or None if invalid/skipped."""
    row = _normalize_key_dict(raw_row)

    # Check serving vs neighboring flags before parsing geometry.
    serving = True
    raw_neighbor = _first_present(row, ("neighboring", "is_neighbor", "neighbour", "is_neighbour"))
    if raw_neighbor is not None:
        is_neighbor = _parse_bool_flag(raw_neighbor)
        if is_neighbor is True:
            serving = False
    raw_serving = _first_present(row, ("serving", "is_serving", "servingcell"))
    if raw_serving is not None:
        is_serving = _parse_bool_flag(raw_serving)
        if is_serving is False:
            serving = False
    raw_conn_status = _first_present(row, ("connectionstatus", "connection_status"))
    if raw_conn_status is not None:
        status_text = str(raw_conn_status).strip().lower()
        if "neighbor" in status_text or "neighbour" in status_text or status_text == "none":
            serving = False
    if not serving and not include_neighbors:
        return None

    lat = _parse_float_value(_first_present(row, ("lat", "latitude")))
    lon = _parse_float_value(_first_present(row, ("lon", "lng", "longitude")))
    if lat is None or lon is None or not _valid_coord(lat, lon):
        geom_pt = _decode_gpkg_point(_first_present(row, ("geom", "geometry")))
        if geom_pt is None:
            return None
        lat, lon = geom_pt

    rat = _normalize_rat(
        _first_present(row, ("rat", "tech", "technology", "net_type", "network_type", "radio", "type"))
    )
    if rat is None:
        rat = _infer_rat_from_row(row, default_rat)
    if rat is None:
        return None

    node_id: int | None = None
    cell_id: int | None = None
    full_id: int | None = None

    raw_ident = _first_present(row, ("identity", "cell_ident"))
    if raw_ident is not None:
        m = _SLASH_ID_RE.match(str(raw_ident))
        if m:
            node_id = int(m.group(1))
            cell_id = int(m.group(2))
        else:
            full_id = _parse_int_value(raw_ident)

    if node_id is None:
        node_id = _parse_int_value(_first_present(row, ("enb", "gnb", "rnc", "node_id", "enbid", "gnbid")))
    if cell_id is None:
        cell_id = _parse_int_value(
            _first_present(row, ("clid", "sector", "short_cell_id", "sector_id", "lcid"))
        )
    if full_id is None:
        full_id = _parse_int_value(_first_present(row, ("eci", "nci", "cid", "cell_id", "ci")))

    has_pair = node_id is not None and cell_id is not None
    if not has_pair and (full_id is None or full_id in _UNAVAILABLE_CELL_IDS):
        return None

    plmn = _normalize_plmn_from_row(row)
    rsrp_dbm = _parse_signal_dbm(
        _first_present(
            row,
            (
                "rsrp",
                "ss_rsrp",
                "ssrsrp",
                "csi_rsrp",
                "csirsrp",
                "dbm",
                "signal",
                "signalstrength",
                "rssi",
                "rscp",
            ),
        )
    )
    accuracy_raw = _parse_float_value(
        _first_present(row, ("accuracy", "gps_accuracy", "h_acc", "horizontal_accuracy"))
    )
    accuracy_m = accuracy_raw if (accuracy_raw is not None and accuracy_raw >= 0.0) else None
    ta = _parse_timing_advance(_first_present(row, ("ta", "timing_advance", "timingadvance")))

    return MeasurementSample(
        plmn=plmn,
        rat=rat,
        node_id=node_id,
        cell_id=cell_id,
        full_id=full_id,
        lat=lat,
        lon=lon,
        rsrp_dbm=rsrp_dbm,
        accuracy_m=accuracy_m,
        serving=serving,
        ta=ta,
    )


def sample_cell_identity(sample: MeasurementSample, gnb_bits: int = _DEFAULT_GNB_BITS) -> str | None:
    """Resolve a `MeasurementSample` into CellDex cell identity syntax (e.g. `542131/110`)."""
    if sample.node_id is not None and sample.cell_id is not None:
        return f"{sample.node_id}/{sample.cell_id}"
    if sample.full_id is None:
        return None
    if sample.rat == "lte":
        if sample.full_id > 255:
            return f"{sample.full_id >> 8}/{sample.full_id & 0xFF}"
        return None
    if sample.rat == "nr":
        cid_bits = NCI_BITS - gnb_bits
        if cid_bits <= 0 or cid_bits >= NCI_BITS:
            return None
        return f"{sample.full_id >> cid_bits}/{sample.full_id & ((1 << cid_bits) - 1)}"
    if sample.rat == "umts":
        if sample.full_id > 65_535:
            return f"{sample.full_id >> 16}/{sample.full_id & 0xFFFF}"
        return None
    if sample.rat == "gsm":
        return str(sample.full_id)
    return None


def _effective_log_suffix(path: Path) -> str:
    """Return the logical file extension, peeling off a trailing `.gz` if present."""
    if path.suffix.lower() == ".gz":
        return Path(path.stem).suffix.lower()
    return path.suffix.lower()


def collect_log_files(paths: Sequence[Path]) -> list[Path]:
    """Expand log files and directories recursively (skipping hidden dot-paths)."""
    found: set[Path] = set()
    for path in paths:
        if not path.exists():
            raise FileNotFoundError(f"Log path not found: {path}")
        if path.is_file():
            found.add(path.resolve())
            continue
        for child in path.rglob("*"):
            if not child.is_file():
                continue
            rel_parts = child.relative_to(path).parts
            if any(part.startswith(".") for part in rel_parts):
                continue
            if _effective_log_suffix(child) in _ALL_LOG_SUFFIXES:
                found.add(child.resolve())
    return sorted(found)


def _detect_delimiter(first_line: str, suffix: str) -> str:
    """Choose delimiter (`;`, `\\t`, or `,`) for a CSV/TSV/NTM file."""
    if suffix == ".tsv":
        return "\t"
    counts = {";": first_line.count(";"), "\t": first_line.count("\t"), ",": first_line.count(",")}
    for delim in (";", "\t", ","):
        if counts[delim] > 0 and counts[delim] == max(counts.values()):
            return delim
    return ","


def _open_text_log(path: Path):
    """Open plain or `.gz`-compressed UTF-8 text logs (stripping optional BOM)."""
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rt", encoding="utf-8-sig", newline="")
    return path.open("r", encoding="utf-8-sig", newline="")


def _is_headerless_ntm_line(line: str) -> bool:
    """Detect a headerless NetMonster `.ntm` record (`RAT;MCC;MNC;CID;TAC;ENB;PCI;LAT;LON;...`)."""
    parts = line.split(";")
    if len(parts) < 9:
        return False
    if _normalize_rat(parts[0]) is None:
        return False
    return bool(re.fullmatch(r"\d{3}", parts[1].strip()) and re.fullmatch(r"\d{1,3}", parts[2].strip()))


def _parse_headerless_ntm_row(line: str) -> MeasurementSample | None:
    """Parse one headerless NetMonster `.ntm` row into a `MeasurementSample`."""
    parts = [p.strip() for p in line.split(";")]
    if len(parts) < 9:
        return None
    rat = _normalize_rat(parts[0])
    if rat is None:
        return None
    lat = _parse_float_value(parts[7])
    lon = _parse_float_value(parts[8])
    if lat is None or lon is None or not _valid_coord(lat, lon):
        return None
    plmn = _normalize_plmn_from_row({"mcc": parts[1], "mnc": parts[2]})
    cid_val = _parse_int_value(parts[3])
    enb_val = _parse_int_value(parts[5])
    if rat == "lte" and enb_val is not None and cid_val is not None:
        node_id: int | None = enb_val
        cell_id: int | None = cid_val
        full_id: int | None = None
    elif cid_val is not None:
        node_id = None
        cell_id = None
        full_id = cid_val
    else:
        return None
    return MeasurementSample(
        plmn=plmn,
        rat=rat,
        node_id=node_id,
        cell_id=cell_id,
        full_id=full_id,
        lat=lat,
        lon=lon,
        rsrp_dbm=None,
        accuracy_m=None,
        serving=True,
    )


def _load_text_log(
    path: Path,
    *,
    include_neighbors: bool,
) -> tuple[list[MeasurementSample], int]:
    """Load samples from CSV, TSV, NTM (headered or headerless NetMonster), or TXT logs."""
    samples: list[MeasurementSample] = []
    skipped = 0
    suffix = _effective_log_suffix(path)
    with _open_text_log(path) as handle:
        first_line = ""
        for line in handle:
            if line.strip() and not line.lstrip().startswith("#"):
                first_line = line
                break
        if not first_line:
            return [], 0
        handle.seek(0)
        if _is_headerless_ntm_line(first_line):
            for raw_line in handle:
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                sample = _parse_headerless_ntm_row(stripped)
                if sample is None:
                    skipped += 1
                else:
                    samples.append(sample)
            return samples, skipped
        delimiter = _detect_delimiter(first_line, suffix)
        default_rat = _infer_rat_from_name(path.name)
        filtered_lines = (line for line in handle if line.strip() and not line.lstrip().startswith("#"))
        reader = csv.DictReader(filtered_lines, delimiter=delimiter)
        for row in reader:
            sample = _normalize_row_to_sample(
                row,
                include_neighbors=include_neighbors,
                default_rat=default_rat,
            )
            if sample is None:
                skipped += 1
            else:
                samples.append(sample)
    return samples, skipped


def _extract_json_objects(payload: Any) -> list[dict[str, Any]]:
    """Extract row dicts from a JSON array, wrapper object, or GeoJSON FeatureCollection."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        if payload.get("type") == "FeatureCollection" and isinstance(payload.get("features"), list):
            rows: list[dict[str, Any]] = []
            for feat in payload["features"]:
                if not isinstance(feat, dict):
                    continue
                props = feat.get("properties")
                geom = feat.get("geometry")
                row = dict(props) if isinstance(props, dict) else {}
                if isinstance(geom, dict) and geom.get("type") == "Point":
                    coords = geom.get("coordinates")
                    if isinstance(coords, list) and len(coords) >= 2:
                        row.setdefault("lon", coords[0])
                        row.setdefault("lat", coords[1])
                rows.append(row)
            return rows
        for key in ("samples", "measurements", "cells"):
            if isinstance(payload.get(key), list):
                return [item for item in payload[key] if isinstance(item, dict)]
        return [payload]
    return []


def _load_json_log(
    path: Path,
    *,
    include_neighbors: bool,
) -> tuple[list[MeasurementSample], int]:
    """Load samples from JSON, GeoJSON, JSONL, or NDJSON logs (optionally `.gz`)."""
    samples: list[MeasurementSample] = []
    skipped = 0
    suffix = _effective_log_suffix(path)
    with _open_text_log(path) as handle:
        content = handle.read().strip()
    if not content:
        return [], 0

    rows: list[dict[str, Any]] = []
    if suffix in (".jsonl", ".ndjson"):
        for line in content.splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                skipped += 1
                continue
            if isinstance(obj, dict):
                rows.append(obj)
            else:
                skipped += 1
    else:
        try:
            payload = json.loads(content)
        except ValueError:
            # Fallback to line-delimited JSON if full-document parse fails.
            for line in content.splitlines():
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except ValueError:
                    skipped += 1
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
                else:
                    skipped += 1
        else:
            rows = _extract_json_objects(payload)

    default_rat = _infer_rat_from_name(path.name)
    for row in rows:
        sample = _normalize_row_to_sample(
            row,
            include_neighbors=include_neighbors,
            default_rat=default_rat,
        )
        if sample is None:
            skipped += 1
        else:
            samples.append(sample)
    return samples, skipped


def _quote_ident(name: str) -> str:
    """Safely double-quote a SQLite table or column identifier."""
    return '"' + name.replace('"', '""') + '"'


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    """Return column names for a SQLite table via `PRAGMA table_info`."""
    cur = conn.execute(f"PRAGMA table_info({_quote_ident(table)})")
    return [str(row[1]) for row in cur.fetchall()]


def _load_sqlite_log(
    path: Path,
    *,
    include_neighbors: bool,
) -> tuple[list[MeasurementSample], int]:
    """Load samples from a read-only SQLite database (including Tower Collector schema)."""
    samples: list[MeasurementSample] = []
    skipped = 0
    uri = f"file:{urllib.parse.quote(str(path.resolve()))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
        tables = {str(r[0]) for r in cur.fetchall()}

        # Detect Tower Collector 3-table schema: measurements + cells + locations.
        if {"measurements", "cells", "locations"}.issubset(tables):
            meas_cols = {c.lower(): c for c in _table_columns(conn, "measurements")}
            cell_cols = {c.lower(): c for c in _table_columns(conn, "cells")}
            loc_cols = {c.lower(): c for c in _table_columns(conn, "locations")}
            if (
                "cell_id" in meas_cols
                and "location_id" in meas_cols
                and "lat" in loc_cols
                and "lon" in loc_cols
            ):
                select_parts = [
                    f"l.{_quote_ident(loc_cols['lat'])} AS lat",
                    f"l.{_quote_ident(loc_cols['lon'])} AS lon",
                ]
                if "accuracy" in loc_cols:
                    select_parts.append(f"l.{_quote_ident(loc_cols['accuracy'])} AS accuracy")
                for col_key, alias in (
                    ("mcc", "mcc"),
                    ("mnc", "mnc"),
                    ("cid", "cid"),
                    ("lac", "lac"),
                    ("net_type", "net_type"),
                    ("neighboring", "neighboring"),
                ):
                    if col_key in cell_cols:
                        select_parts.append(f"c.{_quote_ident(cell_cols[col_key])} AS {alias}")
                for col_key, alias in (("rsrp", "rsrp"), ("dbm", "dbm"), ("rssi", "rssi"), ("rscp", "rscp")):
                    if col_key in meas_cols:
                        select_parts.append(f"m.{_quote_ident(meas_cols[col_key])} AS {alias}")

                cell_pk = cell_cols.get("row_id") or cell_cols.get("id") or "row_id"
                loc_pk = loc_cols.get("row_id") or loc_cols.get("id") or "row_id"
                sql = (
                    f"SELECT {', '.join(select_parts)} "
                    f"FROM {_quote_ident('measurements')} m "
                    f"JOIN {_quote_ident('cells')} c ON m.{_quote_ident(meas_cols['cell_id'])} = c.{_quote_ident(cell_pk)} "
                    f"JOIN {_quote_ident('locations')} l ON m.{_quote_ident(meas_cols['location_id'])} = l.{_quote_ident(loc_pk)}"
                )
                row_cur = conn.execute(sql)
                col_names = [d[0] for d in row_cur.description]
                for values in row_cur:
                    row = dict(zip(col_names, values, strict=True))
                    sample = _normalize_row_to_sample(row, include_neighbors=include_neighbors)
                    if sample is None:
                        skipped += 1
                    else:
                        samples.append(sample)
                return samples, skipped

        # Generic fallback: scan tables that have coordinates (lat/lon or GeoPackage geom) and cell IDs.
        coord_lat_keys = {"lat", "latitude"}
        coord_lon_keys = {"lon", "lng", "longitude"}
        geom_keys = {"geom", "geometry"}
        id_keys = {"eci", "nci", "cid", "cell_id", "ci", "identity", "cell_ident", "enb", "gnb", "node_id"}
        for table in sorted(tables):
            cols = _table_columns(conn, table)
            lower_cols = {c.lower() for c in cols}
            has_coords = (lower_cols & coord_lat_keys and lower_cols & coord_lon_keys) or bool(
                lower_cols & geom_keys
            )
            if not (has_coords and lower_cols & id_keys):
                continue
            table_rat = _infer_rat_from_name(table)
            row_cur = conn.execute(f"SELECT * FROM {_quote_ident(table)}")
            col_names = [d[0] for d in row_cur.description]
            for values in row_cur:
                row = dict(zip(col_names, values, strict=True))
                sample = _normalize_row_to_sample(
                    row,
                    include_neighbors=include_neighbors,
                    default_rat=table_rat,
                )
                if sample is None:
                    skipped += 1
                else:
                    samples.append(sample)
    finally:
        conn.close()
    return samples, skipped


def load_log_samples(
    log_paths: Sequence[Path],
    *,
    include_neighbors: bool = False,
) -> tuple[list[str], list[MeasurementSample], int]:
    """Load measurement samples from one or more user-recorded log files/directories."""
    files = collect_log_files(log_paths)
    all_samples: list[MeasurementSample] = []
    skipped_total = 0
    for path in files:
        suffix = _effective_log_suffix(path)
        if suffix in _TEXT_LOG_SUFFIXES:
            samples, skipped = _load_text_log(path, include_neighbors=include_neighbors)
        elif suffix in _JSON_LOG_SUFFIXES:
            samples, skipped = _load_json_log(path, include_neighbors=include_neighbors)
        elif suffix in _SQLITE_LOG_SUFFIXES:
            samples, skipped = _load_sqlite_log(path, include_neighbors=include_neighbors)
        else:
            continue
        all_samples.extend(samples)
        skipped_total += skipped
    return [str(f) for f in files], all_samples, skipped_total


def _find_unquoted_comment_index(line: str) -> int | None:
    """Return index of the first unquoted `#` comment marker, or None."""
    in_quotes = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            continue
        if ch == "#" and not in_quotes:
            return idx
    return None


def _update_cell_line_azimuth(line: str, azimuth_deg: int, overwrite_existing: bool) -> str:
    """Insert or replace `az=<deg>` in a CellDex cell line while preserving comments/indent."""
    comment_idx = _find_unquoted_comment_index(line)
    if comment_idx is not None:
        code_part = line[:comment_idx].rstrip()
        comment_part = line[comment_idx:]
        ws_between = line[len(code_part) : comment_idx] or " "
    else:
        code_part = line.rstrip()
        comment_part = ""
        ws_between = ""

    if _AZ_TOKEN_RE.search(code_part):
        if not overwrite_existing:
            return line
        updated_code = _AZ_TOKEN_RE.sub(f"az={azimuth_deg}", code_part, count=1)
    else:
        # Insert before trailing `nsa` bare flag if present so options remain grouped cleanly.
        m_nsa = re.search(r"(\s+nsa)$", code_part, re.IGNORECASE)
        if m_nsa:
            updated_code = f"{code_part[:m_nsa.start()]} az={azimuth_deg}{m_nsa.group(1)}"
        else:
            updated_code = f"{code_part} az={azimuth_deg}"

    return f"{updated_code}{ws_between}{comment_part}" if comment_part else updated_code


def _build_sample_index(
    samples: Sequence[MeasurementSample],
    gnb_bits_by_plmn: dict[str, int],
    default_gnb_bits: int,
) -> dict[tuple[str | None, str, str], list[MeasurementSample]]:
    """Index samples by `(plmn, rat, identity)` for fast lookup against `.cdx` cells."""
    index: dict[tuple[str | None, str, str], list[MeasurementSample]] = {}
    for sample in samples:
        gnb_bits = (
            gnb_bits_by_plmn.get(sample.plmn, default_gnb_bits)
            if sample.plmn is not None
            else default_gnb_bits
        )
        identity = sample_cell_identity(sample, gnb_bits=gnb_bits)
        if identity is None:
            continue
        index.setdefault((sample.plmn, sample.rat, identity), []).append(sample)
    return index


def apply_azimuths_to_cdx_file(
    cdx_path: Path,
    samples: Sequence[MeasurementSample],
    *,
    output_path: Path | None = None,
    in_place: bool = False,
    overwrite_existing: bool = False,
    plmn_filter: str | None = None,
    min_samples: int = _DEFAULT_MIN_SAMPLES,
    min_distance_m: float = _DEFAULT_MIN_DISTANCE_M,
    max_distance_m: float = _DEFAULT_MAX_DISTANCE_M,
    max_gps_accuracy_m: float = _DEFAULT_MAX_GPS_ACCURACY_M,
    min_concentration: float = _DEFAULT_MIN_CONCENTRATION,
    gnb_bits: int = _DEFAULT_GNB_BITS,
    spatial_dedup: bool = True,
) -> tuple[FileAzimuthUpdateStats, list[CellAzimuthEstimate]]:
    """Compute and optionally write `az=` estimates for confirmed sites in one `.cdx` file."""
    raw_bytes = cdx_path.read_bytes()
    line_ending = "\r\n" if b"\r\n" in raw_bytes else "\n"
    trailing_newline = raw_bytes.endswith((b"\r\n", b"\n"))
    lines = raw_bytes.decode("utf-8").splitlines()

    input_stats = validate_celldex("\n".join(lines))
    allowed_plmns = _parse_plmn_filter(plmn_filter)

    # First pass: collect per-PLMN NR `gnb=` bit lengths from `net` headers.
    gnb_bits_by_plmn: dict[str, int] = {}
    for line in lines:
        tokens = _split_line(line)
        if tokens and tokens[0].lower() == "net":
            args, opts = _split_kv(tokens)
            if len(args) >= 2 and "gnb" in opts:
                parsed_gnb = _parse_int_value(opts["gnb"])
                if parsed_gnb is not None and 22 <= parsed_gnb <= 32:
                    gnb_bits_by_plmn[args[1]] = parsed_gnb

    sample_index = _build_sample_index(samples, gnb_bits_by_plmn, gnb_bits)

    out_lines: list[str] = []
    estimates: list[CellAzimuthEstimate] = []
    confirmed_sites = 0
    matched_cells = 0
    updated_cells = 0
    skipped_existing_az = 0
    skipped_low_samples = 0
    skipped_low_concentration = 0

    idx = 0
    total = len(lines)
    while idx < total:
        raw_line = lines[idx]
        tokens = _split_line(raw_line)
        if not tokens or tokens[0].lower() != "site":
            out_lines.append(raw_line)
            idx += 1
            continue

        out_lines.append(raw_line)
        idx += 1
        child_lines: list[str] = []
        while idx < total and lines[idx].startswith("  ") and lines[idx].strip():
            child_lines.append(lines[idx])
            idx += 1

        args, _ = _split_kv(tokens)
        if len(args) < 4:
            out_lines.extend(child_lines)
            continue

        plmn, lat_raw, lon_raw = args[1], args[2], args[3]
        if plmn == "-" or (allowed_plmns is not None and plmn not in allowed_plmns):
            out_lines.extend(child_lines)
            continue

        if lat_raw == "-" or lon_raw == "-":
            out_lines.extend(child_lines)
            continue

        try:
            mast_lat = float(lat_raw)
            mast_lon = float(lon_raw)
        except ValueError:
            out_lines.extend(child_lines)
            continue

        if not _valid_coord(mast_lat, mast_lon):
            out_lines.extend(child_lines)
            continue

        confirmed_sites += 1
        for child_line in child_lines:
            ctoks = _split_line(child_line)
            if not ctoks:
                out_lines.append(child_line)
                continue
            rat = ctoks[0].lower()
            if rat not in ("gsm", "umts", "lte", "nr"):
                out_lines.append(child_line)
                continue
            cargs, copts = _split_kv(ctoks)
            if any(tok.lower() == "deleted" for tok in cargs[2:]):
                out_lines.append(child_line)
                continue
            identity = cargs[1] if len(cargs) >= 2 else "-"
            if identity == "-":
                out_lines.append(child_line)
                continue

            if "az" in copts and not overwrite_existing:
                skipped_existing_az += 1
                out_lines.append(child_line)
                continue

            matching = list(sample_index.get((plmn, rat, identity), ()))
            # Fall back to samples that lacked PLMN metadata if no exact-PLMN rows matched.
            if not matching:
                matching = list(sample_index.get((None, rat, identity), ()))
            if not matching:
                out_lines.append(child_line)
                continue

            matched_cells += 1
            est, reason = estimate_azimuth(
                mast_lat,
                mast_lon,
                matching,
                plmn=plmn,
                rat=rat,
                identity=identity,
                min_samples=min_samples,
                min_distance_m=min_distance_m,
                max_distance_m=max_distance_m,
                max_gps_accuracy_m=max_gps_accuracy_m,
                min_concentration=min_concentration,
                spatial_dedup=spatial_dedup,
            )
            if est is None:
                if reason == "low_samples":
                    skipped_low_samples += 1
                elif reason == "low_concentration":
                    skipped_low_concentration += 1
                out_lines.append(child_line)
                continue

            estimates.append(est)
            updated_cells += 1
            out_lines.append(_update_cell_line_azimuth(child_line, est.azimuth_deg, overwrite_existing))

    dest_path = output_path if output_path is not None else cdx_path
    should_write = (output_path is not None or in_place) and updated_cells > 0
    if output_path is not None and not should_write:
        # Still write explicit `--output` so callers always receive the destination file.
        should_write = True

    wrote_file = False
    if should_write:
        rendered = line_ending.join(out_lines) + (line_ending if trailing_newline else "")
        out_stats = validate_celldex(rendered)
        if out_stats.skipped_lines > input_stats.skipped_lines or (
            input_stats.skipped_lines == 0 and out_stats.skipped_lines > 0
        ):
            raise RuntimeError(
                f"Refusing to write {dest_path}: validation skipped lines increased "
                f"({input_stats.skipped_lines} -> {out_stats.skipped_lines})"
            )
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_text(rendered, encoding="utf-8")
        wrote_file = True

    return (
        FileAzimuthUpdateStats(
            path=str(cdx_path),
            output_path=str(dest_path),
            confirmed_sites=confirmed_sites,
            matched_cells=matched_cells,
            updated_cells=updated_cells,
            skipped_existing_az=skipped_existing_az,
            skipped_low_samples=skipped_low_samples,
            skipped_low_concentration=skipped_low_concentration,
            wrote_file=wrote_file,
        ),
        estimates,
    )


def compute_and_apply_azimuths(
    cdx_paths: Sequence[Path],
    log_paths: Sequence[Path],
    *,
    output_path: Path | None = None,
    in_place: bool = False,
    overwrite_existing: bool = False,
    plmn_filter: str | None = None,
    min_samples: int = _DEFAULT_MIN_SAMPLES,
    min_distance_m: float = _DEFAULT_MIN_DISTANCE_M,
    max_distance_m: float = _DEFAULT_MAX_DISTANCE_M,
    max_gps_accuracy_m: float = _DEFAULT_MAX_GPS_ACCURACY_M,
    min_concentration: float = _DEFAULT_MIN_CONCENTRATION,
    gnb_bits: int = _DEFAULT_GNB_BITS,
    include_neighbors: bool = False,
    spatial_dedup: bool = True,
) -> AzimuthRunReport:
    """Load self-recorded logs and compute/apply azimuths across one or more `.cdx` files."""
    cdx_files = collect_cdx_files(cdx_paths)
    if not cdx_files:
        raise ValueError("No .cdx files found")
    if output_path is not None and len(cdx_files) > 1:
        raise ValueError("--output can only be used with a single input .cdx file (use --in-place for multiple files)")

    log_files, samples, skipped_rows = load_log_samples(
        log_paths,
        include_neighbors=include_neighbors,
    )
    file_stats: list[FileAzimuthUpdateStats] = []
    all_estimates: list[CellAzimuthEstimate] = []
    for cdx_file in cdx_files:
        stats, ests = apply_azimuths_to_cdx_file(
            cdx_file,
            samples,
            output_path=output_path,
            in_place=in_place,
            overwrite_existing=overwrite_existing,
            plmn_filter=plmn_filter,
            min_samples=min_samples,
            min_distance_m=min_distance_m,
            max_distance_m=max_distance_m,
            max_gps_accuracy_m=max_gps_accuracy_m,
            min_concentration=min_concentration,
            gnb_bits=gnb_bits,
            spatial_dedup=spatial_dedup,
        )
        file_stats.append(stats)
        all_estimates.extend(ests)

    return AzimuthRunReport(
        log_files=tuple(log_files),
        total_samples_loaded=len(samples),
        skipped_log_rows=skipped_rows,
        dry_run=(output_path is None and not in_place),
        files=tuple(file_stats),
        estimates=tuple(all_estimates),
    )


def configure_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach `azimuths` subcommand arguments to an existing ArgumentParser."""
    parser.add_argument(
        "cdx_paths",
        nargs="+",
        type=Path,
        help="One or more confirmed .cdx files or directories.",
    )
    parser.add_argument(
        "--logs",
        required=True,
        nargs="+",
        type=Path,
        help="One or more self-recorded log files/directories (CSV/TSV/NTM/gz, JSON/GeoJSON, SQLite).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output .cdx path (single input .cdx file only). Omit with --in-place for dry-run.",
    )
    parser.add_argument(
        "--in-place",
        action="store_true",
        help="Update input .cdx file(s) in place after validation.",
    )
    parser.add_argument(
        "--overwrite-existing",
        action="store_true",
        help="Replace existing az= values instead of leaving them untouched.",
    )
    parser.add_argument(
        "--plmn",
        default=None,
        help="Optional operator filter (e.g. o2/23410, vodafone/23415, three/23420, ee/23430).",
    )
    parser.add_argument(
        "--min-samples",
        type=int,
        default=_DEFAULT_MIN_SAMPLES,
        help=f"Minimum spatial points required per cell (default: {_DEFAULT_MIN_SAMPLES}).",
    )
    parser.add_argument(
        "--min-distance-m",
        type=float,
        default=_DEFAULT_MIN_DISTANCE_M,
        help=f"Ignore samples closer than this distance in metres (default: {_DEFAULT_MIN_DISTANCE_M:.0f}).",
    )
    parser.add_argument(
        "--max-distance-m",
        type=float,
        default=_DEFAULT_MAX_DISTANCE_M,
        help=f"Ignore samples farther than this distance in metres (default: {_DEFAULT_MAX_DISTANCE_M:.0f}).",
    )
    parser.add_argument(
        "--max-gps-accuracy-m",
        type=float,
        default=_DEFAULT_MAX_GPS_ACCURACY_M,
        help=f"Ignore samples with GPS accuracy worse than this in metres (default: {_DEFAULT_MAX_GPS_ACCURACY_M:.0f}).",
    )
    parser.add_argument(
        "--min-concentration",
        type=float,
        default=_DEFAULT_MIN_CONCENTRATION,
        help=f"Minimum circular resultant length R in [0, 1] (default: {_DEFAULT_MIN_CONCENTRATION}).",
    )
    parser.add_argument(
        "--gnb-bits",
        type=int,
        default=_DEFAULT_GNB_BITS,
        help=f"Default NR gNB ID bit length when not declared in net header (default: {_DEFAULT_GNB_BITS}).",
    )
    parser.add_argument(
        "--include-neighbors",
        action="store_true",
        help="Include neighboring-cell log rows (skipped by default).",
    )
    parser.add_argument(
        "--no-spatial-dedup",
        action="store_true",
        help="Disable ~11 m spatial grid deduplication.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output report and estimates as JSON.",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    """Execute the `azimuths` subcommand."""
    try:
        report = compute_and_apply_azimuths(
            args.cdx_paths,
            args.logs,
            output_path=args.output,
            in_place=bool(args.in_place),
            overwrite_existing=bool(args.overwrite_existing),
            plmn_filter=args.plmn,
            min_samples=args.min_samples,
            min_distance_m=args.min_distance_m,
            max_distance_m=args.max_distance_m,
            max_gps_accuracy_m=args.max_gps_accuracy_m,
            min_concentration=args.min_concentration,
            gnb_bits=args.gnb_bits,
            include_neighbors=bool(args.include_neighbors),
            spatial_dedup=not bool(args.no_spatial_dedup),
        )
    except (FileNotFoundError, ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(asdict(report), indent=2))
        return 0

    mode = "DRY RUN" if report.dry_run else "APPLIED"
    print(
        f"[{mode}] Loaded {report.total_samples_loaded} sample(s) from "
        f"{len(report.log_files)} log file(s) (skipped {report.skipped_log_rows} row(s))"
    )
    for f in report.files:
        status = f"wrote {f.output_path}" if f.wrote_file else "preview only"
        print(
            f"  {f.path}: confirmed_sites={f.confirmed_sites} matched={f.matched_cells} "
            f"updated={f.updated_cells} existing_az_kept={f.skipped_existing_az} "
            f"low_samples={f.skipped_low_samples} low_R={f.skipped_low_concentration} ({status})"
        )
    if report.estimates:
        print("\nComputed azimuths:")
        for est in report.estimates:
            print(
                f"  {est.plmn} {est.rat:<4} {est.identity:<14} -> az={est.azimuth_deg:3d}° "
                f"(mean={est.raw_mean_deg:6.2f}°, R={est.concentration_r:.3f}, "
                f"std={est.circular_std_deg:5.1f}°, pts={est.spatial_point_count}/{est.raw_sample_count}, "
                f"med_dist={est.median_distance_m:.0f} m)"
            )
    return 0
