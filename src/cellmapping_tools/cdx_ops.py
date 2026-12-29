"""Batch validation, splitting, and merging helpers for CellDex (`.cdx`) dataset repos.

Provides three CLI subcommands (zero runtime dependencies, stdlib only):
  - `validate`: checks structural `celldex 1` validity plus optional UK sanity checks
    (UK bounding box, commercial LTE/NR band whitelists, and UK PLMNs).
  - `merge`: merges multiple `.cdx` files into a deduplicated, deterministically sorted
    `celldex 1` file (optionally filtered to a single operator PLMN), validating the
    rendered output before writing.
  - `split`: partitions combined multi-network `.cdx` files into
    `<output-dir>/<plmn>/<POSTCODE_AREA>.cdx` files via bulk Postcodes.io reverse
    geocoding (or offline `--by-plmn-only`), idempotently merging with existing files.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from cellmapping_tools import __version__
from cellmapping_tools.celldex import (
    NCI_BITS,
    _split_kv,
    _split_line,
    format_coordinate,
    quote_celldex_string,
    validate_celldex,
)
from cellmapping_tools.masts import (
    POSTCODES_IO_BASE,
    infer_uk_lte_band,
    normalize_uk_plmn,
    parse_cdx_sites,
)

USER_AGENT = f"cellmapping-tools/{__version__} (https://github.com/nlgntr/cellmapping-tools)"
_POSTCODE_AREA_RE = re.compile(r"^\s*([A-Z]{1,2})\d", re.IGNORECASE)
_BULK_GEOCODE_BATCH_SIZE = 100

UK_PLMNS: frozenset[str] = frozenset({"23410", "23415", "23420", "23430", "23433"})
UK_COMMERCIAL_LTE_BANDS: frozenset[int] = frozenset({1, 3, 7, 8, 20, 28, 32, 38, 40, 42, 43})
UK_COMMERCIAL_NR_BANDS: frozenset[int] = frozenset({1, 3, 7, 8, 20, 28, 38, 40, 77, 78})
UK_LAT_BOUNDS: tuple[float, float] = (49.0, 61.5)
UK_LON_BOUNDS: tuple[float, float] = (-9.0, 2.5)
_MAX_LTE_ECI = (1 << 28) - 1
_MAX_LTE_TAC = 65_535
_DEFAULT_GNB_BITS = 22


def _find_suspicious_lte_as_nr_warnings(text: str) -> list[str]:
    """Flag UK `nr` cells whose 28-bit NCI and 16-bit TAC match a 4G LTE anchor ECI."""
    warnings: list[str] = []
    gnb_bits_by_plmn: dict[str, int] = {}
    current_plmn: str | None = None

    for line_no, raw_line in enumerate(text.splitlines(), 1):
        tokens = _split_line(raw_line)
        if not tokens:
            continue
        kw = tokens[0].lower()

        if kw == "net":
            args, options = _split_kv(tokens)
            if len(args) >= 2 and "gnb" in options:
                try:
                    bits = int(options["gnb"])
                    if 22 <= bits <= 32:
                        gnb_bits_by_plmn[args[1]] = bits
                except ValueError:
                    pass
            current_plmn = None
            continue

        if kw == "site":
            args, _ = _split_kv(tokens)
            current_plmn = args[1] if len(args) >= 2 else None
            continue

        if not raw_line.startswith("  ") or kw != "nr" or current_plmn not in UK_PLMNS:
            continue

        args, options = _split_kv(tokens)
        if any(tok.lower() == "deleted" for tok in args[2:]):
            continue
        identity = args[1] if len(args) >= 2 else "-"
        if identity == "-" or "/" not in identity:
            continue
        tac_raw = options.get("tac")
        if not tac_raw or tac_raw == "-":
            continue
        try:
            gnb_id, sector_id = (int(part) for part in identity.split("/", 1))
            tac = int(tac_raw)
        except ValueError:
            continue

        gnb_bits = gnb_bits_by_plmn.get(current_plmn, _DEFAULT_GNB_BITS)
        nci = (gnb_id << (NCI_BITS - gnb_bits)) | sector_id
        if nci <= _MAX_LTE_ECI and tac <= _MAX_LTE_TAC:
            decoded_enb = nci >> 8
            decoded_cid = nci & 0xFF
            warnings.append(
                f"L{line_no}: suspicious UK NR cell {identity} with 28-bit NCI and "
                f"16-bit LTE-range tac={tac} (decodes to LTE {decoded_enb}/{decoded_cid}; "
                "likely 5G NSA anchor ECI logged as NR)"
            )

    return warnings


@dataclass(frozen=True)
class FileValidationReport:
    """Validation report produced for a single `.cdx` file."""

    path: str
    ok: bool
    site_count: int
    cell_count: int
    nr_count: int
    lte_count: int
    skipped_lines: int
    errors: tuple[str, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class MergeStats:
    """Summary counters produced when merging `.cdx` files."""

    input_files: tuple[str, ...]
    output_path: str
    net_count: int
    site_count: int
    cell_count: int
    duplicate_cells_dropped: int
    skipped_lines: int


@dataclass(frozen=True)
class SplitBucketSummary:
    """Summary for one `<plmn>/<AREA>.cdx` bucket produced by `split_cdx_files`."""

    output_path: str
    plmn_folder: str
    area: str
    incoming_sites: int
    incoming_cells: int
    merged_with_existing: bool
    final_site_count: int | None
    final_cell_count: int | None


@dataclass(frozen=True)
class SplitStats:
    """Summary counters produced when splitting `.cdx` files by operator and area."""

    input_files: tuple[str, ...]
    output_dir: str
    dry_run: bool
    buckets: tuple[SplitBucketSummary, ...]
    total_sites_written: int
    skipped_unconfirmed: int
    skipped_non_uk: int
    skipped_area_filter: int


def extract_postcode_area(postcode_or_outcode: str | None) -> str | None:
    """Extract the 1-2 letter UK postcode area prefix (e.g. `SW1A 2DX` -> `SW`)."""
    if not postcode_or_outcode or not isinstance(postcode_or_outcode, str):
        return None
    match = _POSTCODE_AREA_RE.match(postcode_or_outcode.strip())
    if not match:
        return None
    return match.group(1).upper()


class PostcodesIoBulkAreaClient:
    """Bulk reverse-geocoder using Postcodes.io (100 coords/POST, free, no API key)."""

    def __init__(
        self,
        endpoint: str = POSTCODES_IO_BASE,
        timeout_s: float = 20.0,
        user_agent: str = USER_AGENT,
        fetch_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.timeout_s = timeout_s
        self.user_agent = user_agent
        self._sleep_fn = sleep_fn
        self._fetch_fn = fetch_fn or self._default_post_json

    def _default_post_json(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST JSON to Postcodes.io with bounded retries on transient errors."""
        raw_body = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=raw_body,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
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
                if err.code in (429, 500, 502, 503, 504) and attempt < 2:
                    self._sleep_fn(1.0 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError) as err:
                last_err = err
                if attempt < 2:
                    self._sleep_fn(1.0 * (attempt + 1))
                    continue
                raise
        assert last_err is not None
        raise last_err

    def lookup_areas(self, coords: Sequence[tuple[float, float]]) -> dict[tuple[float, float], str]:
        """Map `(round(lat, 4), round(lon, 4))` keys to UK postcode areas (`UNKNOWN` on miss)."""
        unique_keys: list[tuple[float, float]] = []
        seen: set[tuple[float, float]] = set()
        for lat, lon in coords:
            key = (round(lat, 4), round(lon, 4))
            if key not in seen:
                seen.add(key)
                unique_keys.append(key)

        result_map: dict[tuple[float, float], str] = {}
        for start in range(0, len(unique_keys), _BULK_GEOCODE_BATCH_SIZE):
            batch = unique_keys[start : start + _BULK_GEOCODE_BATCH_SIZE]
            payload = {
                "geolocations": [
                    {
                        "longitude": lon,
                        "latitude": lat,
                        "radius": 2000,
                        "limit": 1,
                        "widesearch": True,
                    }
                    for lat, lon in batch
                ]
            }
            response = self._fetch_fn(self.endpoint, payload)
            entries = response.get("result")
            if not isinstance(entries, list):
                for key in batch:
                    result_map[key] = "UNKNOWN"
                continue
            for idx, key in enumerate(batch):
                area: str | None = None
                if idx < len(entries) and isinstance(entries[idx], dict):
                    matches = entries[idx].get("result")
                    if isinstance(matches, list) and matches and isinstance(matches[0], dict):
                        first = matches[0]
                        area = extract_postcode_area(
                            first.get("postcode") or first.get("outcode")
                        )
                result_map[key] = area or "UNKNOWN"
        return result_map


def collect_cdx_files(paths: Sequence[Path]) -> list[Path]:
    """Expand files and directories into a sorted, deduplicated list of `.cdx` paths."""
    found: set[Path] = set()
    for path in paths:
        if not path.exists():
            raise FileNotFoundError(f"Path not found: {path}")
        if path.is_file():
            found.add(path.resolve())
            continue
        for child in path.rglob("*.cdx"):
            if not child.is_file():
                continue
            rel_parts = child.relative_to(path).parts
            if any(part.startswith(".") for part in rel_parts):
                continue
            found.add(child.resolve())
    return sorted(found)


def validate_cdx_file(
    path: Path,
    strict: bool = True,
    uk_checks: bool = True,
    strict_uk: bool = False,
    uk_only: bool = False,
) -> FileValidationReport:
    """Validate one `.cdx` file against `celldex 1` rules and optional UK sanity checks."""
    errors: list[str] = []
    warnings: list[str] = []

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return FileValidationReport(
            path=str(path),
            ok=False,
            site_count=0,
            cell_count=0,
            nr_count=0,
            lte_count=0,
            skipped_lines=0,
            errors=(f"Unable to read file: {exc}",),
            warnings=(),
        )

    try:
        stats = validate_celldex(text)
    except ValueError as exc:
        return FileValidationReport(
            path=str(path),
            ok=False,
            site_count=0,
            cell_count=0,
            nr_count=0,
            lte_count=0,
            skipped_lines=0,
            errors=(str(exc),),
            warnings=(),
        )

    if strict and stats.skipped_lines > 0:
        errors.append(f"{stats.skipped_lines} skipped/malformed line(s)")

    if uk_checks or uk_only:
        sites = parse_cdx_sites(path)
        for site in sites:
            if uk_only and site.plmn not in UK_PLMNS:
                warnings.append(f"L{site.line_no}: non-UK PLMN {site.plmn}")
            if uk_checks and site.lat is not None and site.lon is not None:
                if not (
                    UK_LAT_BOUNDS[0] <= site.lat <= UK_LAT_BOUNDS[1]
                    and UK_LON_BOUNDS[0] <= site.lon <= UK_LON_BOUNDS[1]
                ):
                    warnings.append(
                        f"L{site.line_no}: coordinates ({site.lat}, {site.lon}) outside UK bounds"
                    )
            if uk_checks:
                for cell in site.cells:
                    if cell.rat == "LTE":
                        for band in cell.bands:
                            if band not in UK_COMMERCIAL_LTE_BANDS:
                                warnings.append(
                                    f"L{site.line_no}: unexpected UK LTE band B{band} on {cell.identity}"
                                )
                    elif cell.rat == "NR":
                        for band in cell.bands:
                            if band not in UK_COMMERCIAL_NR_BANDS:
                                warnings.append(
                                    f"L{site.line_no}: unexpected UK NR band n{band} on {cell.identity}"
                                )
        if uk_checks:
            warnings.extend(_find_suspicious_lte_as_nr_warnings(text))

    ok = not errors and (not strict_uk or not warnings)
    return FileValidationReport(
        path=str(path),
        ok=ok,
        site_count=stats.site_count,
        cell_count=stats.cell_count,
        nr_count=stats.nr_count,
        lte_count=stats.lte_count,
        skipped_lines=stats.skipped_lines,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def validate_cdx_paths(
    paths: Sequence[Path],
    strict: bool = True,
    uk_checks: bool = True,
    strict_uk: bool = False,
    uk_only: bool = False,
) -> list[FileValidationReport]:
    """Collect and validate all `.cdx` files under the supplied paths."""
    files = collect_cdx_files(paths)
    return [
        validate_cdx_file(
            f,
            strict=strict,
            uk_checks=uk_checks,
            strict_uk=strict_uk,
            uk_only=uk_only,
        )
        for f in files
    ]


def _cell_richness_score(raw_line: str) -> tuple[int, int]:
    """Prefer cell lines with more `key=value` options, then longer text."""
    tokens = _split_line(raw_line) or []
    _, options = _split_kv(tokens)
    non_empty_opts = sum(1 for val in options.values() if val and val != "-")
    return (non_empty_opts, len(raw_line.strip()))


def _parse_plmn_filter(plmn: str | None) -> set[str] | None:
    """Resolve an optional operator alias or 5/6-digit PLMN into matching PLMN codes."""
    if not plmn:
        return None
    raw = plmn.strip()
    if raw.isdigit() and len(raw) in (5, 6):
        if raw == "23430":
            return {"23430", "23433"}
        return {raw}
    norm = normalize_uk_plmn(raw)
    if norm == "23430":
        return {"23430", "23433"}
    return {norm}


@dataclass
class _MergedSite:
    """Mutable accumulator for a merged CellDex site block."""

    plmn: str
    lat: float | None
    lon: float | None
    label: str | None
    cells: dict[tuple[str, str], str]  # (rat, identity) -> raw normalized cell line


def _normalize_cell_line(raw_line: str) -> tuple[str, str, str] | None:
    """Return `(rat, identity, normalized_line)` for an active cell line, or None."""
    tokens = _split_line(raw_line)
    if not tokens:
        return None
    rat = tokens[0].lower()
    if rat not in ("gsm", "umts", "lte", "nr"):
        return None
    args, options = _split_kv(tokens)
    if any(tok.lower() == "deleted" for tok in args[2:]):
        return None
    identity = args[1] if len(args) >= 2 else "-"
    # If LTE has ch= without band=, keep the original line verbatim (band is inferred during checks).
    stripped = "  " + raw_line.strip()
    # Keep track of nci for anonymous NR cells so dedup key stays unique.
    key_identity = identity
    if rat == "nr" and identity == "-" and options.get("nci"):
        key_identity = f"nci:{options['nci']}"
    _ = infer_uk_lte_band  # Imported for shared UK band conventions.
    return (rat, key_identity, stripped)


def merge_cdx_files(
    inputs: Sequence[Path],
    output_path: Path,
    plmn_filter: str | None = None,
    allow_empty: bool = False,
) -> MergeStats:
    """Merge `.cdx` files into one deduplicated, validated, sorted `celldex 1` file."""
    files = collect_cdx_files(inputs)
    if not files and not allow_empty:
        raise ValueError("No .cdx input files found")

    allowed_plmns = _parse_plmn_filter(plmn_filter)
    net_lines: dict[str, str] = {}
    net_gnb: dict[str, str] = {}

    confirmed_sites: dict[tuple[str, int, int], _MergedSite] = {}
    unconfirmed_sites: list[_MergedSite] = []
    duplicate_cells_dropped = 0

    for path in files:
        lines = path.read_text(encoding="utf-8").splitlines()
        validate_celldex("\n".join(lines))

        idx = 0
        total = len(lines)
        while idx < total:
            raw_line = lines[idx]
            tokens = _split_line(raw_line)
            if not tokens:
                idx += 1
                continue
            kw = tokens[0].lower()

            if kw == "celldex":
                idx += 1
                continue

            if kw == "net":
                args, options = _split_kv(tokens)
                if len(args) >= 2:
                    plmn = args[1]
                    gnb = options.get("gnb")
                    if gnb is not None and gnb != "-":
                        existing_gnb = net_gnb.get(plmn)
                        if existing_gnb is not None and existing_gnb != gnb:
                            raise ValueError(
                                f"Conflicting gnb={existing_gnb} vs gnb={gnb} for PLMN {plmn} in {path}"
                            )
                        net_gnb[plmn] = gnb
                    if allowed_plmns is None or plmn in allowed_plmns:
                        existing_net = net_lines.get(plmn)
                        candidate_net = raw_line.strip()
                        if existing_net is None or len(candidate_net) > len(existing_net):
                            net_lines[plmn] = candidate_net
                idx += 1
                continue

            if kw != "site":
                idx += 1
                continue

            idx += 1
            child_lines: list[str] = []
            while idx < total and lines[idx].startswith("  ") and lines[idx].strip():
                child_lines.append(lines[idx])
                idx += 1

            args, _ = _split_kv(tokens)
            if len(args) < 4:
                continue
            plmn = args[1]
            if plmn == "-" or (allowed_plmns is not None and plmn not in allowed_plmns):
                continue

            lat_raw, lon_raw = args[2], args[3]
            lat: float | None = None
            lon: float | None = None
            if lat_raw != "-" and lon_raw != "-":
                try:
                    lat = float(lat_raw)
                    lon = float(lon_raw)
                except ValueError:
                    lat = None
                    lon = None

            label_parts = [p for p in args[4:] if p.strip()]
            label = " ".join(label_parts) if label_parts else None

            parsed_cells: list[tuple[str, str, str]] = []
            for cl in child_lines:
                norm = _normalize_cell_line(cl)
                if norm is not None:
                    parsed_cells.append(norm)
            if not parsed_cells:
                continue

            if lat is not None and lon is not None:
                key = (plmn, round(lat * 100_000), round(lon * 100_000))
                target = confirmed_sites.get(key)
                if target is None:
                    target = _MergedSite(plmn=plmn, lat=lat, lon=lon, label=label, cells={})
                    confirmed_sites[key] = target
                elif not target.label and label:
                    target.label = label
                for rat, identity, norm_line in parsed_cells:
                    ckey = (rat, identity)
                    existing_line = target.cells.get(ckey)
                    if existing_line is None:
                        target.cells[ckey] = norm_line
                    else:
                        duplicate_cells_dropped += 1
                        if _cell_richness_score(norm_line) > _cell_richness_score(existing_line):
                            target.cells[ckey] = norm_line
            else:
                site_obj = _MergedSite(plmn=plmn, lat=None, lon=None, label=label, cells={})
                for rat, identity, norm_line in parsed_cells:
                    ckey = (rat, identity)
                    existing_line = site_obj.cells.get(ckey)
                    if existing_line is None:
                        site_obj.cells[ckey] = norm_line
                    else:
                        duplicate_cells_dropped += 1
                        if _cell_richness_score(norm_line) > _cell_richness_score(existing_line):
                            site_obj.cells[ckey] = norm_line
                unconfirmed_sites.append(site_obj)

    # Drop unconfirmed cells that already exist on a confirmed site for the same PLMN.
    confirmed_cell_keys: set[tuple[str, str, str]] = set()
    for site in confirmed_sites.values():
        for rat, identity in site.cells:
            if identity != "-":
                confirmed_cell_keys.add((site.plmn, rat, identity))

    kept_unconfirmed: list[_MergedSite] = []
    seen_unconfirmed_keys: set[tuple[str, str, str]] = set()
    for site in unconfirmed_sites:
        new_cells: dict[tuple[str, str], str] = {}
        for (rat, identity), line in site.cells.items():
            full_key = (site.plmn, rat, identity)
            if identity != "-" and (
                full_key in confirmed_cell_keys or full_key in seen_unconfirmed_keys
            ):
                duplicate_cells_dropped += 1
                continue
            if identity != "-":
                seen_unconfirmed_keys.add(full_key)
            new_cells[(rat, identity)] = line
        if new_cells:
            site.cells = new_cells
            kept_unconfirmed.append(site)

    all_sites = list(confirmed_sites.values()) + kept_unconfirmed
    if not all_sites and not allow_empty:
        raise ValueError("No matching sites found to merge")

    def _site_sort_key(site: _MergedSite) -> tuple[str, int, float, float, str]:
        first_cell = min(site.cells.keys())[1] if site.cells else ""
        return (
            site.plmn,
            0 if (site.lat is not None and site.lon is not None) else 1,
            site.lat if site.lat is not None else 0.0,
            site.lon if site.lon is not None else 0.0,
            first_cell,
        )

    all_sites.sort(key=_site_sort_key)

    out_lines: list[str] = ["celldex 1"]
    for plmn in sorted(net_lines):
        out_lines.append(net_lines[plmn])
    for site in all_sites:
        lat_s = format_coordinate(site.lat) if site.lat is not None else "-"
        lon_s = format_coordinate(site.lon) if site.lon is not None else "-"
        header = f"site {site.plmn} {lat_s} {lon_s}"
        if site.label:
            header += f" {quote_celldex_string(site.label)}"
        out_lines.append(header)
        for ckey in sorted(site.cells):
            out_lines.append(site.cells[ckey])

    rendered = "\n".join(out_lines) + "\n"
    stats = validate_celldex(rendered)
    if stats.skipped_lines > 0:
        raise RuntimeError(
            f"Merged output failed strict validation: {stats.skipped_lines} skipped line(s)"
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(rendered, encoding="utf-8")

    return MergeStats(
        input_files=tuple(str(f) for f in files),
        output_path=str(output_path),
        net_count=stats.net_count,
        site_count=stats.site_count,
        cell_count=stats.cell_count,
        duplicate_cells_dropped=duplicate_cells_dropped,
        skipped_lines=stats.skipped_lines,
    )


def _parse_area_list(raw: str | None) -> set[str] | None:
    """Parse a comma-separated list of UK postcode area prefixes."""
    if not raw or not raw.strip():
        return None
    areas = {part.strip().upper() for part in raw.split(",") if part.strip()}
    return areas or None


@dataclass(frozen=True)
class _RawSiteRecord:
    """Raw parsed site record retained verbatim during splitting."""

    plmn: str
    lat: float | None
    lon: float | None
    header_line: str
    cell_lines: tuple[str, ...]


def split_cdx_files(
    inputs: Sequence[Path],
    output_dir: Path,
    plmn_filter: str | None = None,
    confirmed_only: bool = False,
    uk_only: bool = False,
    include_areas: set[str] | None = None,
    exclude_areas: set[str] | None = None,
    by_plmn_only: bool = False,
    dry_run: bool = False,
    area_client: PostcodesIoBulkAreaClient | None = None,
) -> SplitStats:
    """Split combined `.cdx` files into `<output_dir>/<plmn>/<AREA>.cdx` files."""
    files = collect_cdx_files(inputs)
    if not files:
        raise ValueError("No .cdx input files found")

    allowed_plmns = _parse_plmn_filter(plmn_filter)
    inc_upper = {a.upper() for a in include_areas} if include_areas else None
    exc_upper = {a.upper() for a in exclude_areas} if exclude_areas else None

    net_lines: dict[str, str] = {}
    net_gnb: dict[str, str] = {}
    raw_sites: list[_RawSiteRecord] = []
    skipped_unconfirmed = 0
    skipped_non_uk = 0

    for path in files:
        lines = path.read_text(encoding="utf-8").splitlines()
        validate_celldex("\n".join(lines))

        idx = 0
        total = len(lines)
        while idx < total:
            raw_line = lines[idx]
            tokens = _split_line(raw_line)
            if not tokens:
                idx += 1
                continue
            kw = tokens[0].lower()

            if kw == "celldex":
                idx += 1
                continue

            if kw == "net":
                args, options = _split_kv(tokens)
                if len(args) >= 2:
                    plmn = args[1]
                    gnb = options.get("gnb")
                    if gnb is not None and gnb != "-":
                        existing_gnb = net_gnb.get(plmn)
                        if existing_gnb is not None and existing_gnb != gnb:
                            raise ValueError(
                                f"Conflicting gnb={existing_gnb} vs gnb={gnb} for PLMN {plmn} in {path}"
                            )
                        net_gnb[plmn] = gnb
                    existing_net = net_lines.get(plmn)
                    candidate_net = raw_line.strip()
                    if existing_net is None or len(candidate_net) > len(existing_net):
                        net_lines[plmn] = candidate_net
                idx += 1
                continue

            if kw != "site":
                idx += 1
                continue

            idx += 1
            child_lines: list[str] = []
            while idx < total and lines[idx].startswith("  ") and lines[idx].strip():
                child_lines.append(lines[idx])
                idx += 1

            args, _ = _split_kv(tokens)
            if len(args) < 4:
                continue
            plmn = args[1]
            if plmn == "-" or (allowed_plmns is not None and plmn not in allowed_plmns):
                continue

            lat_raw, lon_raw = args[2], args[3]
            lat: float | None = None
            lon: float | None = None
            if lat_raw != "-" and lon_raw != "-":
                try:
                    lat = float(lat_raw)
                    lon = float(lon_raw)
                except ValueError:
                    lat = None
                    lon = None

            active_cells: list[str] = []
            for cl in child_lines:
                norm = _normalize_cell_line(cl)
                if norm is not None:
                    active_cells.append(norm[2])
            if not active_cells:
                continue

            if lat is None or lon is None:
                if confirmed_only:
                    skipped_unconfirmed += 1
                    continue
                if uk_only and plmn not in UK_PLMNS:
                    skipped_non_uk += 1
                    continue
            elif uk_only:
                in_uk = (
                    plmn in UK_PLMNS
                    and UK_LAT_BOUNDS[0] <= lat <= UK_LAT_BOUNDS[1]
                    and UK_LON_BOUNDS[0] <= lon <= UK_LON_BOUNDS[1]
                )
                if not in_uk:
                    skipped_non_uk += 1
                    continue

            raw_sites.append(
                _RawSiteRecord(
                    plmn=plmn,
                    lat=lat,
                    lon=lon,
                    header_line=raw_line.strip(),
                    cell_lines=tuple(active_cells),
                )
            )

    area_map: dict[tuple[float, float], str] = {}
    if not by_plmn_only:
        confirmed_coords = [
            (s.lat, s.lon)
            for s in raw_sites
            if s.lat is not None and s.lon is not None
        ]
        if confirmed_coords:
            client = area_client or PostcodesIoBulkAreaClient()
            area_map = client.lookup_areas(confirmed_coords)

    buckets: dict[tuple[str, str], list[_RawSiteRecord]] = {}
    skipped_area_filter = 0
    for site in raw_sites:
        if site.lat is None or site.lon is None:
            area = "unconfirmed"
        elif by_plmn_only:
            area = "all"
        else:
            coord_key = (round(site.lat, 4), round(site.lon, 4))
            area = area_map.get(coord_key, "UNKNOWN")

        area_up = area.upper()
        if inc_upper is not None and area_up not in inc_upper:
            skipped_area_filter += 1
            continue
        if exc_upper is not None and area_up in exc_upper:
            skipped_area_filter += 1
            continue

        plmn_folder = "23430" if site.plmn == "23433" else site.plmn
        buckets.setdefault((plmn_folder, area), []).append(site)

    summaries: list[SplitBucketSummary] = []
    total_sites_written = 0

    for plmn_folder, area in sorted(buckets):
        site_list = buckets[(plmn_folder, area)]
        target = output_dir / plmn_folder / f"{area}.cdx"
        incoming_sites = len(site_list)
        incoming_cells = sum(len(s.cell_lines) for s in site_list)
        existed = target.exists()

        if dry_run:
            summaries.append(
                SplitBucketSummary(
                    output_path=str(target),
                    plmn_folder=plmn_folder,
                    area=area,
                    incoming_sites=incoming_sites,
                    incoming_cells=incoming_cells,
                    merged_with_existing=existed,
                    final_site_count=None,
                    final_cell_count=None,
                )
            )
            continue

        bucket_plmns = sorted({s.plmn for s in site_list})
        chunk_lines = ["celldex 1"]
        for p in bucket_plmns:
            if p in net_lines:
                chunk_lines.append(net_lines[p])
        for s in site_list:
            chunk_lines.append(s.header_line)
            chunk_lines.extend(s.cell_lines)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir) / "bucket.cdx"
            tmp_path.write_text("\n".join(chunk_lines) + "\n", encoding="utf-8")
            merge_inputs = [target, tmp_path] if existed else [tmp_path]
            mstats = merge_cdx_files(merge_inputs, target)

        total_sites_written += mstats.site_count
        summaries.append(
            SplitBucketSummary(
                output_path=str(target),
                plmn_folder=plmn_folder,
                area=area,
                incoming_sites=incoming_sites,
                incoming_cells=incoming_cells,
                merged_with_existing=existed,
                final_site_count=mstats.site_count,
                final_cell_count=mstats.cell_count,
            )
        )

    return SplitStats(
        input_files=tuple(str(f) for f in files),
        output_dir=str(output_dir),
        dry_run=dry_run,
        buckets=tuple(summaries),
        total_sites_written=total_sites_written,
        skipped_unconfirmed=skipped_unconfirmed,
        skipped_non_uk=skipped_non_uk,
        skipped_area_filter=skipped_area_filter,
    )


def configure_validate_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach `validate` subcommand arguments to an existing ArgumentParser."""
    parser.add_argument(
        "paths",
        nargs="+",
        type=Path,
        help="One or more .cdx files or directories to scan recursively.",
    )
    parser.add_argument(
        "--no-strict",
        action="store_true",
        help="Allow skipped/malformed lines without failing validation.",
    )
    parser.add_argument(
        "--no-uk-checks",
        action="store_true",
        help="Skip UK coordinate-bound and commercial band sanity checks.",
    )
    parser.add_argument(
        "--strict-uk",
        action="store_true",
        help="Treat UK sanity warnings (non-UK coords, unexpected bands, non-UK PLMNs) as errors.",
    )
    parser.add_argument(
        "--uk-only",
        action="store_true",
        help="Warn (or fail with --strict-uk) on non-UK PLMNs.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output validation reports as JSON.",
    )
    return parser


def run_validate(args: argparse.Namespace) -> int:
    """Execute the `validate` subcommand."""
    try:
        reports = validate_cdx_paths(
            args.paths,
            strict=not bool(args.no_strict),
            uk_checks=not bool(args.no_uk_checks),
            strict_uk=bool(args.strict_uk),
            uk_only=bool(args.uk_only),
        )
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not reports:
        print("No .cdx files found.", file=sys.stderr)
        return 1

    all_ok = all(r.ok for r in reports)
    if args.json:
        print(json.dumps([asdict(r) for r in reports], indent=2))
        return 0 if all_ok else 1

    for r in reports:
        status = "OK" if r.ok else "FAIL"
        print(
            f"[{status}] {r.path} | sites={r.site_count} cells={r.cell_count} "
            f"(LTE={r.lte_count}, NR={r.nr_count}, skipped={r.skipped_lines})"
        )
        for err in r.errors:
            print(f"  ERROR: {err}")
        for warn in r.warnings:
            print(f"  WARN:  {warn}")

    failed = sum(1 for r in reports if not r.ok)
    print(f"\nValidated {len(reports)} file(s): {len(reports) - failed} passed, {failed} failed.")
    return 0 if all_ok else 1


def configure_merge_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach `merge` subcommand arguments to an existing ArgumentParser."""
    parser.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        help="One or more .cdx files or directories to merge recursively.",
    )
    parser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="Output .cdx path.",
    )
    parser.add_argument(
        "--plmn",
        default=None,
        help="Optional operator filter (e.g. o2/23410, vodafone/23415, three/23420, ee/23430).",
    )
    parser.add_argument(
        "--allow-empty",
        action="store_true",
        help="Write a valid header-only .cdx file if no sites match the filter.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output merge summary as JSON.",
    )
    return parser


def run_merge(args: argparse.Namespace) -> int:
    """Execute the `merge` subcommand."""
    try:
        stats = merge_cdx_files(
            inputs=args.inputs,
            output_path=args.output,
            plmn_filter=args.plmn,
            allow_empty=bool(args.allow_empty),
        )
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(asdict(stats), indent=2))
        return 0

    print(
        f"Merged {len(stats.input_files)} file(s) -> {stats.output_path} | "
        f"nets={stats.net_count} sites={stats.site_count} cells={stats.cell_count} "
        f"(dropped {stats.duplicate_cells_dropped} duplicate cell(s), "
        f"skipped={stats.skipped_lines})"
    )
    return 0


def configure_split_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach `split` subcommand arguments to an existing ArgumentParser."""
    parser.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        help="One or more combined .cdx files or directories to split.",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help="Root output directory for <plmn>/<AREA>.cdx files (e.g. uk-celldex/data).",
    )
    parser.add_argument(
        "--plmn",
        default=None,
        help="Optional operator filter (e.g. o2/23410, vodafone/23415, three/23420, ee/23430).",
    )
    parser.add_argument(
        "--confirmed-only",
        action="store_true",
        help="Skip unconfirmed coordinate-less (- -) sites.",
    )
    parser.add_argument(
        "--uk-only",
        action="store_true",
        help="Skip non-UK PLMNs and coordinates outside UK bounds.",
    )
    parser.add_argument(
        "--include-areas",
        default=None,
        help="Comma-separated UK postcode areas to keep (e.g. SW,EC,WC).",
    )
    parser.add_argument(
        "--exclude-areas",
        default=None,
        help="Comma-separated UK postcode areas to omit for privacy.",
    )
    parser.add_argument(
        "--by-plmn-only",
        action="store_true",
        help="Offline mode: split by operator only (<plmn>/all.cdx) without Postcodes.io.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview buckets and counts without writing any files.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output split summary as JSON.",
    )
    return parser


def run_split(args: argparse.Namespace) -> int:
    """Execute the `split` subcommand."""
    try:
        stats = split_cdx_files(
            inputs=args.inputs,
            output_dir=args.output_dir,
            plmn_filter=args.plmn,
            confirmed_only=bool(args.confirmed_only),
            uk_only=bool(args.uk_only),
            include_areas=_parse_area_list(args.include_areas),
            exclude_areas=_parse_area_list(args.exclude_areas),
            by_plmn_only=bool(args.by_plmn_only),
            dry_run=bool(args.dry_run),
        )
    except (FileNotFoundError, ValueError, RuntimeError, urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(asdict(stats), indent=2))
        return 0

    mode = "DRY RUN — would write" if stats.dry_run else "Wrote"
    print(f"{mode} {len(stats.buckets)} bucket(s) under {stats.output_dir}:")
    for b in stats.buckets:
        action = "merge" if b.merged_with_existing else "create"
        if stats.dry_run:
            print(
                f"  [{action:<6}] {b.output_path} | "
                f"incoming={b.incoming_sites} sites ({b.incoming_cells} cells)"
            )
        else:
            print(
                f"  [{action:<6}] {b.output_path} | "
                f"incoming={b.incoming_sites} -> final={b.final_site_count} sites "
                f"({b.final_cell_count} cells)"
            )
    print(
        f"\nSkipped: unconfirmed={stats.skipped_unconfirmed}, "
        f"non_uk={stats.skipped_non_uk}, area_filter={stats.skipped_area_filter}"
    )
    return 0
