# cellmapping-tools

[![PyPI version](https://img.shields.io/pypi/v/cellmapping-tools)](https://pypi.org/project/cellmapping-tools/)
[![Python versions](https://img.shields.io/pypi/pyversions/cellmapping-tools)](https://pypi.org/project/cellmapping-tools/)
[![License](https://img.shields.io/github/license/nlgntr/cellmapping-tools)](https://github.com/nlgntr/cellmapping-tools/blob/main/LICENSE)
[![CI](https://github.com/nlgntr/cellmapping-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/nlgntr/cellmapping-tools/actions/workflows/ci.yml)

CLI utilities for UK mobile cell mapping and [btsearch](https://github.com/btsearch/android) CellDex (`.cdx`) files.

- **Zero runtime dependencies** — Python standard library only (Python 3.10+).
- **Two convenient entry points** — use `cellmapping-tools <command>` or direct shorthand commands like `o2-cell-lookup`.

## Tools Included

- **`o2-cell-lookup`** (`cellmapping-tools o2-lookup`) — converts O₂ UK (`23410`) 4G LTE 28-bit ECI and 5G NR 36-bit NCI identifiers into `cell:<HEX>` queries, looks up WGS84 GPS coordinates and O₂/CTIL CSR site IDs via O₂'s public SpatialBuzz coverage checker, and optionally updates and validates CellDex (`.cdx`) files.

## Installation & Quick Start

Run instantly without installing via [`uv`](https://docs.astral.sh/uv/):

```bash
uvx cellmapping-tools o2-lookup lte:542131/110 nr:9903/10702
```

Or install permanently (puts both `cellmapping-tools` and `o2-cell-lookup` on your `PATH`):

```bash
# Recommended (uv)
uv tool install cellmapping-tools

# Alternatives
pipx install cellmapping-tools
pip install cellmapping-tools

# Latest development commit from GitHub
uv tool install git+https://github.com/nlgntr/cellmapping-tools
```

## Supported Cell Formats

`o2-cell-lookup` accepts one or more cell specifications in any mix of formats:

| Format | Example | Notes |
| --- | --- | --- |
| `lte:<eNB>/<CID>` | `lte:542131/110` | Explicit 28-bit LTE ECI (`eNB << 8 \| CID`) |
| `nr:<gNB>/<CID>` | `nr:9903/10702` | Explicit 36-bit NR NCI using `--gnb-bits` (default `22`) |
| `<node>/<CID>` | `542131/110` | Auto-infers NR when `CID > 255`, otherwise LTE (override with `--rat`) |
| Decimal full ID | `138785646` | Full decimal ECI or NCI |
| Hex (`0x` or `cell:`) | `0x845B36E`, `cell:00845b36e` | Leading zeros stripped and uppercased automatically |

## Usage

Both `o2-cell-lookup <args>` and `cellmapping-tools o2-lookup <args>` accept the same arguments and flags.

### Look up individual cells

```bash
o2-cell-lookup lte:542131/110
```

Example output (formatted with a ready-to-paste `celldex 1` site line):

```text
lte:542131/110     | cell:845B36E   | CSR=004870 | 51.50686, -0.126709 | site 23410 51.50686 -0.126709
```

### Offline hex conversion

Convert identifiers to `cell:<HEX>` without making any network requests:

```bash
o2-cell-lookup --no-query lte:542131/110 nr:9903/10702
```

```text
lte:542131/110     -> cell:845B36E    (dec=138785646, rat=LTE)
nr:9903/10702      -> cell:9ABE9CE    (dec=162261454, rat=NR)
```

### JSON output

Use `--json` for scripting or piping into `jq`:

```bash
o2-cell-lookup --json lte:542131/110
```

```json
[
  {
    "spec": "lte:542131/110",
    "rat": "LTE",
    "full_id": 138785646,
    "hex_query": "cell:845B36E",
    "found": true,
    "lat": 51.50686,
    "lon": -0.126709,
    "csr_id": "004870",
    "label": null
  }
]
```

### Work with CellDex (`.cdx`) files

```bash
# Extract and look up all unconfirmed (coordinate-less) O₂ sites
o2-cell-lookup --from-cdx cells.cdx

# Update all O₂ (23410) site coordinates into a new file
o2-cell-lookup --update-cdx cells.cdx --output cells-updated.cdx

# Also reverse-geocode newly located, unlabeled, or shifted (>=50 m) sites
o2-cell-lookup --update-cdx cells.cdx --output cells-updated.cdx --reverse-geocode

# Customize the relabel distance threshold in meters (use <=0 to disable relabeling)
o2-cell-lookup --update-cdx cells.cdx --reverse-geocode --relabel-threshold-m 75
```

During `--update-cdx`:

- Only `site 23410` (O₂ UK) blocks are updated; all other networks and cell records are preserved verbatim.
- Each site tries one sector per eNB/gNB first and falls back to remaining sectors only on a miss.
- Coordinate-less NSA-only (`nr -`) sites and unmatched sites are kept untouched.
- Output is validated against strict `celldex 1` rules before writing, aborting if sites/cells drop or `skipped_lines` increases.

## CLI Options Reference

| Option | Default | Description |
| --- | --- | --- |
| `--rat {auto,lte,nr}` | `auto` | RAT to assume for bare `<node>/<CID>` specs |
| `--gnb-bits <int>` | `22` | gNB ID bit length (`22..32`) for O₂ NR NCI encoding |
| `--from-cdx <path>` | — | Extract and look up all coordinate-less O₂ (`23410`) cells from a `.cdx` file |
| `--update-cdx <path>` | — | Update all O₂ (`23410`) site coordinates in a `.cdx` file |
| `--output <path>` | in-place | Output `.cdx` path for `--update-cdx` |
| `--delay <seconds>` | `0.2` | Delay between SpatialBuzz API calls |
| `--relabel-threshold-m <m>` | `50.0` | Refresh an existing site label when coordinates shift by at least `<m>` meters (`<=0` disables) |
| `--reverse-geocode` | off | Opt-in UK-wide street/landmark lookup via OpenStreetMap Nominatim |
| `--no-query` | off | Offline mode: print `cell:<HEX>` queries only |
| `--json` | off | Output results (or `--update-cdx` stats) as JSON |
| `--version` | — | Show the installed version and exit |

## Opt-In Reverse Geocoding

Passing `--reverse-geocode` queries the public OpenStreetMap Nominatim endpoint (`https://nominatim.openstreetmap.org/reverse`) for UK-wide street or landmark names:

- Requests are cached in memory (~1.1 m buckets) and spaced at least `1.1s` apart to respect Nominatim's 1 req/s usage policy.
- During `--update-cdx`, Nominatim is queried **lazily** — only for newly located sites, unlabeled sites, or existing sites whose coordinates shifted by at least `--relabel-threshold-m`.
- Lookup failures return no label instead of aborting batch updates.

## Development

```bash
uv sync --dev
uv run ruff check .
uv run pytest -v
uv build
```

You can also run the test suite offline with only the Python standard library:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## Attribution

- The CellDex (`.cdx`) file format was designed and documented by **[btsearch](https://github.com/btsearch/android)** ([`btsearch/btsearch`](https://github.com/btsearch/btsearch)). This package implements an independent Python validator for the format.
- Optional reverse-geocoded labels returned by `--reverse-geocode` use [OpenStreetMap](https://www.openstreetmap.org/copyright) data via Nominatim (© OpenStreetMap contributors, licensed under the [Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/)).

## Disclaimer

This is an unofficial community tool with no affiliation to Telefónica UK / O₂, VMO2, or OpenStreetMap. It queries publicly accessible endpoints for individual cell lookup and CellDex maintenance — please keep request delays respectful.

## License

[Apache-2.0](https://github.com/nlgntr/cellmapping-tools/blob/main/LICENSE)
