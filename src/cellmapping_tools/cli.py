"""Unified `cellmapping-tools` subcommand CLI entry point."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from cellmapping_tools import __version__, coverage, masts, o2_lookup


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

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for `cellmapping-tools`."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
