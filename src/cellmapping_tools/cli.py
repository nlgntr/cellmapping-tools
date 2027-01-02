"""Unified `cellmapping-tools` subcommand CLI entry point."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from cellmapping_tools import __version__, azimuths, cdx_ops, coverage, locate, masts, o2_lookup


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level `cellmapping-tools` argument parser."""
    parser = argparse.ArgumentParser(
        prog="cellmapping-tools",
        description="CLI utilities for UK mobile cell mapping and CellDex (.cdx) files.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    o2_parser = subparsers.add_parser(
        "o2-lookup",
        help="Look up O₂ UK cell GPS coordinates and update CellDex (.cdx) files.",
        description=(
            "Convert O₂ UK cell IDs to hex and look up GPS coordinates via "
            "O₂'s coverage checker."
        ),
    )
    o2_lookup.configure_parser(o2_parser)
    o2_parser.set_defaults(handler=o2_lookup.run)

    masts_parser = subparsers.add_parser(
        "masts",
        help="Find UK physical telecom masts, CellDex JV co-locations, and verification links.",
        description=(
            "Discover UK physical mobile masts via OpenStreetMap Overpass, match nearby "
            "confirmed CellDex (.cdx) JV co-locations, and generate manual verification links."
        ),
    )
    masts.configure_parser(masts_parser)
    masts_parser.set_defaults(handler=masts.run)

    coverage_parser = subparsers.add_parser(
        "coverage",
        help="Compare Ofcom coverage predictions with local CellDex (.cdx) masts.",
        description=(
            "Compare EE, O2, Three, and Vodafone coverage at a UK postcode or coordinate "
            "using Ofcom predictions, local CellDex (.cdx) mapped masts, and OSM structures."
        ),
    )
    coverage.configure_parser(coverage_parser)
    coverage_parser.set_defaults(handler=coverage.run)

    validate_parser = subparsers.add_parser(
        "validate",
        help="Validate CellDex (.cdx) files against celldex 1 and UK sanity checks.",
        description=(
            "Validate one or more CellDex (.cdx) files or directories for structural "
            "correctness, UK coordinate bounds, commercial bands, and PLMNs."
        ),
    )
    cdx_ops.configure_validate_parser(validate_parser)
    validate_parser.set_defaults(handler=cdx_ops.run_validate)

    merge_parser = subparsers.add_parser(
        "merge",
        help="Merge and deduplicate CellDex (.cdx) files into a sorted output file.",
        description=(
            "Merge multiple CellDex (.cdx) files or directories into a deduplicated, "
            "deterministically sorted, validated celldex 1 output file."
        ),
    )
    cdx_ops.configure_merge_parser(merge_parser)
    merge_parser.set_defaults(handler=cdx_ops.run_merge)

    split_parser = subparsers.add_parser(
        "split",
        help="Split combined CellDex (.cdx) files by operator PLMN and UK postcode area.",
        description=(
            "Partition combined multi-network CellDex (.cdx) files into "
            "<output-dir>/<plmn>/<POSTCODE_AREA>.cdx files using bulk Postcodes.io "
            "reverse geocoding, idempotently merging with existing files."
        ),
    )
    cdx_ops.configure_split_parser(split_parser)
    split_parser.set_defaults(handler=cdx_ops.run_split)

    azimuths_parser = subparsers.add_parser(
        "azimuths",
        help="Estimate sector azimuths (az=) for confirmed .cdx sites from your own GPS logs.",
        description=(
            "Clean-room sector azimuth estimator using RSRP-weighted circular statistics "
            "and spatial grid deduplication over self-recorded GPS + serving-cell logs "
            "(CSV/TSV/NTM/gz, JSON/GeoJSON, SQLite)."
        ),
    )
    azimuths.configure_parser(azimuths_parser)
    azimuths_parser.set_defaults(handler=azimuths.run)

    locate_parser = subparsers.add_parser(
        "locate",
        help="Estimate unmapped mast positions from drive logs and snap to OSM/VOA/JV candidates.",
        description=(
            "Clean-room mast locator combining RSRP-weighted peak estimation, calibrated LTE "
            "Timing Advance rings, and open physical mast snapping (confirmed CellDex JV "
            "pins, OpenStreetMap Overpass, and VOA rated telecom sites)."
        ),
    )
    locate.configure_parser(locate_parser)
    locate_parser.set_defaults(handler=locate.run)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for `cellmapping-tools`."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
