"""Unified `cellmapping-tools` subcommand CLI entry point."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from cellmapping_tools import __version__, o2_lookup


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

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for `cellmapping-tools`."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
