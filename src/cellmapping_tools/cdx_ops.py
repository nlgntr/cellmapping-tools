"""Batch validation and merging helpers for CellDex (`.cdx`) dataset repositories.

Provides two CLI subcommands (zero runtime dependencies, stdlib only):
  - `validate`: checks structural `celldex 1` validity plus optional UK sanity checks
    (UK bounding box, commercial LTE/NR band whitelists, and UK PLMNs).
  - `merge`: merges multiple `.cdx` files into a deduplicated, deterministically sorted
    `celldex 1` file (optionally filtered to a single operator PLMN), validating the
    rendered output before writing.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from cellmapping_tools.celldex import (
    _split_kv,
    _split_line,
    format_coordinate,
    quote_celldex_string,
    validate_celldex,
)
from cellmapping_tools.masts import (
    infer_uk_lte_band,
    normalize_uk_plmn,
    parse_cdx_sites,
)

UK_PLMNS: frozenset[str] = frozenset({"23410", "23415", "23420", "23430", "23433"})
UK_COMMERCIAL_LTE_BANDS: frozenset[int] = frozenset({1, 3, 7, 8, 20, 28, 32, 38, 40, 42, 43})
UK_COMMERCIAL_NR_BANDS: frozenset[int] = frozenset({1, 3, 7, 8, 20, 28, 38, 40, 77, 78})
UK_LAT_BOUNDS: tuple[float, float] = (49.0, 61.5)
UK_LON_BOUNDS: tuple[float, float] = (-9.0, 2.5)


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
