# cellmapping-tools

[![PyPI version](https://img.shields.io/pypi/v/cellmapping-tools)](https://pypi.org/project/cellmapping-tools/)
[![Python versions](https://img.shields.io/pypi/pyversions/cellmapping-tools)](https://pypi.org/project/cellmapping-tools/)
[![License](https://img.shields.io/github/license/nlgntr/cellmapping-tools)](https://github.com/nlgntr/cellmapping-tools/blob/main/LICENSE)
[![CI](https://github.com/nlgntr/cellmapping-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/nlgntr/cellmapping-tools/actions/workflows/ci.yml)

CLI utilities for UK mobile cell mapping and [Towerbird](https://github.com/btsearch/android) (formerly btsearch) CellDex (`.cdx`) files.

- **Zero runtime dependencies** — Python standard library only (Python 3.10+).
- **Two convenient entry points** — use `cellmapping-tools <command>` or direct shorthand commands like `o2-cell-lookup`.

## Tools Included

- **`o2-cell-lookup`** (`cellmapping-tools o2-lookup`) — converts O₂ UK (`23410`) 4G LTE 28-bit ECI, 5G NR 36-bit NCI, and 6-digit O₂/TEF CSR ID (`csr:<id>`) identifiers into SpatialBuzz queries, looks up WGS84 GPS coordinates and CSR site IDs via O₂'s public SpatialBuzz coverage checker, and optionally updates and validates CellDex (`.cdx`) files.
- **`cellmapping-tools masts`** — finds UK physical telecom masts via the VOA Non-Domestic Rating List and OpenStreetMap Overpass, matches nearby confirmed CellDex (`.cdx`) JV co-locations (**Cornerstone / Beacon**, **MBNL**, and **VodafoneThree MOCN**), resolves UK postcodes via Postcodes.io, and generates direct per-operator verification links (CellMapper, OpenStreetMap, Google Maps, Street View, BIDB, and Ofcom Map Your Mobile).
- **`cellmapping-tools coverage`** — compares EE, O₂, Three, and Vodafone live at any UK postcode or coordinate (zero API keys or `.cdx` required!) using carrier coverage tiles (`coveragetiles.com`), Three's live `rigview` checker/RAN status, Vodafone's ArcGIS outage footprint check, and nearby VOA/OSM physical masts — with optional Ofcom API/JSON and local CellDex (`.cdx`) band analysis, provider rankings, and not-spot/discrepancy flags.
- **`cellmapping-tools validate`, `split` & `merge`** — batch-validates `.cdx` files/directories (strict `celldex 1` rules plus UK coordinate, PLMN, and commercial LTE/NR band checks), splits combined multi-network exports into `<plmn>/<POSTCODE_AREA>.cdx` files via bulk Postcodes.io lookups, and merges multiple `.cdx` files into deduplicated, deterministically sorted output files (ideal for community dataset CI).
- **`cellmapping-tools azimuths`** — clean-room sector azimuth (`az=0..359`) estimator for confirmed `.cdx` sites using RSRP-weighted circular statistics and ~11 m spatial grid deduplication over your own GPS-tagged serving-cell logs (CSV/TSV/NTM/gz, JSON/NDJSON/GeoJSON, and read-only SQLite including Tower Collector exports).
- **`cellmapping-tools locate`** — clean-room mast locator for unmapped EE/Vodafone/Three/O₂ nodes combining RSRP-weighted peak estimation, calibrated LTE Timing Advance (`ta`) optimization, and physical candidate snapping against confirmed CellDex JV pins, batched OpenStreetMap masts, and VOA rated telecom sites (with Google Maps & Street View links).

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

To run directly from a local checkout before a new PyPI release is published:

```bash
uv run cellmapping-tools --help
# or without syncing a project environment:
uvx --from . cellmapping-tools --help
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
| O₂/TEF CSR (`csr:`) | `csr:4870`, `csr:004870`, `csr:CSR004870` | Zero-padded to 6 digits (note: distinct from Vodafone `VF` site IDs) |

## Usage

Both `o2-cell-lookup <args>` and `cellmapping-tools o2-lookup <args>` accept the same arguments and flags.

### Look up individual cells

```bash
o2-cell-lookup lte:542131/110
o2-cell-lookup csr:4870
```

Example output (formatted with a ready-to-paste `celldex 1` site line):

```text
lte:542131/110     | cell:845B36E   | CSR=004870 | 51.50686, -0.126709 | site 23410 51.50686 -0.126709
csr:4870           | 004870         | CSR=004870 | 51.50686, -0.126709 | site 23410 51.50686 -0.126709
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

## Physical Mast Finder & JV Co-Locations (`masts`)

Use `cellmapping-tools masts` to locate physical telecom structures and cross-reference confirmed CellDex sites across UK sharing joint ventures (**Cornerstone / Beacon** for O₂↔Vodafone, **MBNL** for Three↔EE, and **VodafoneThree MOCN** for Vodafone↔Three):

```bash
# Find OSM physical masts and verification links near a UK postcode
cellmapping-tools masts "SW1A 1AA" --plmn vodafone

# Cross-reference nearby confirmed CellDex sites and JV co-locations offline
cellmapping-tools masts "51.50686,-0.126709" --plmn 23415 --cdx cells.cdx --no-osm

# Batch read-only JV co-location suggestions for confirmed Vodafone sites in a .cdx file
cellmapping-tools masts --cdx cells.cdx --suggest-for-plmn 23415 --radius-m 200
```

Add `--osm` in batch mode to query Overpass per site, `--strict-operator` to exclude untagged OSM masts when `--plmn` is set, and `--json` for structured output.

| Option | Default | Description |
| --- | --- | --- |
| `--radius-m <m>` | `500` | Search radius in metres |
| `--plmn <op>` | — | Filter by operator (`o2`/`23410`, `vodafone`/`23415`, `three`/`23420`, `ee`/`23430`) |
| `--cdx <path>` | — | Local CellDex (`.cdx`) file for nearby confirmed site & JV matching |
| `--suggest-for-plmn <op>` | — | Batch mode with `--cdx`: suggest JV/OSM matches for confirmed sites of this PLMN (read-only) |
| `--osm` | off | Enable Overpass queries during `--suggest-for-plmn` batch mode |
| `--no-osm` | off | Skip OpenStreetMap Overpass queries in single-location mode |
| `--no-voa` | off | Skip VOA rated UK telecom mast site queries in single-location mode |
| `--no-refine-o2` | off | Skip refining O₂/Cornerstone VOA mast pins via O₂ SpatialBuzz CSR lookup |
| `--strict-operator` | off | Exclude untagged OSM/VOA masts when `--plmn` is set |
| `--limit <n>` | `15` | Maximum number of OSM/VOA/JV candidates to return |
| `--json` | off | Output results as JSON |

## Coverage Accuracy Companion (`coverage`)

Use `cellmapping-tools coverage` to compare EE, O₂, Three, and Vodafone live at any UK postcode or coordinate (works out of the box with no API keys or `.cdx` file):

```bash
cellmapping-tools coverage "SW1A 1AA"
```

Example output:

```text
Coverage report: SW1A 1AA -> 51.50101, -0.141563
  Area: SW1A 1AA | Westminster | England
  Live sources: ee-tiles, o2-tiles, three-tiles, three-rigview, vf-tiles, vf-outage

  #  Provider  | 4G                       | 5G                       | Details / Status
  -------------------------------------------------------------------------------------
  1  EE        | Good indoors & outdoors  | Good indoors & outdoors  | 4G: B20 in/out, B3 in/out, B7 in/out | 5G: n78 (3.4 GHz) in/out, n1 (2100 MHz) outdoors
  2  Vodafone  | Good indoors & outdoors  | Good indoors & outdoors  | No outage
  3  O2        | Good indoors & outdoors  | Good outdoors            | -
  4  Three     | Good indoors & outdoors  | Good outdoors            | Three checker: 4G Good, 5G live | No RAN issues

Summary: Strongest predicted indoor 4G + 5G: EE, Vodafone, O2, Three.

Nearby physical masts (33):
     101 m SE | exact (O2 CSR 021238) | O2 SITE (21238) AT ST JAMES COURT HOTEL 41-54, BUCKINGHAM GATE, LONDON [SW1E 6BS] (O2)
             Maps: https://www.google.com/maps/search/?api=1&query=...
             Street View: https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=...
    ~323 m S  | ~approx (VOA postcode/road) | ORANGE SITE (GLN7466) AT THE CASK & GLASS 39-41, PALACE STREET, LONDON [SW1E 5HN] (EE)
             Maps: https://www.google.com/maps/search/?api=1&query=51.498263,-0.140062
             Street View: https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=51.498263,-0.140062
     ...
```

> **Coordinate accuracy note:** VOA business-rates records carry street addresses/postcodes rather than surveyed pole coordinates, so unrefined VOA pins are marked `~approx (VOA postcode/road)` (often 50–300 m up or down the road from the actual monopole). O₂/Cornerstone VOA sites with a parenthesized 4–6 digit CSR are automatically refined to `exact (O2 CSR <id>)` via O₂ SpatialBuzz (guarded to within `1.5 km` of the VOA centroid); pass `--no-refine-o2` to disable. Every mast also includes a Google **Street View** link to visually confirm the pole.

Additional modes:

```bash
# Add local CellDex infrastructure + band analysis
cellmapping-tools coverage "SW1A 1AA" --cdx cells.cdx

# Compare saved Ofcom JSON predictions against local CellDex mapped masts (offline)
cellmapping-tools coverage "SW1A 1AA" --cdx cells.cdx --ofcom-json ofcom-response.json --no-live --no-masts

# Query live Ofcom Mobile Coverage API (requires Developer Portal subscription key)
OFCOM_API_KEY=... OFCOM_MOBILE_URL="https://api-proxy.ofcom.org.uk/<your-path>/{postcode}" \
  cellmapping-tools coverage "SW1A 1AA" --cdx cells.cdx
```

| Option | Default | Description |
| --- | --- | --- |
| `--cdx <path>` | — | Local CellDex (`.cdx`) file for nearby mast and band analysis |
| `--radius-m <m>` | `3000` | CellDex infrastructure analysis radius in metres |
| `--mast-radius-m <m>` | `1000` | Search radius in metres for nearby VOA and OSM physical masts |
| `--no-live` | off | Skip live carrier coverage tile and status API lookups |
| `--no-masts` | off | Skip nearby VOA and OSM physical mast lookups |
| `--no-refine-o2` | off | Skip refining O₂/Cornerstone VOA mast pins via O₂ SpatialBuzz CSR lookup |
| `--ofcom-api-key <key>` | `$OFCOM_API_KEY` | Ofcom Developer Portal subscription key |
| `--ofcom-url <tpl>` | `$OFCOM_MOBILE_URL` | Ofcom mobile endpoint URL template with `{postcode}` |
| `--ofcom-json <path>` | — | Load a saved Ofcom Mobile Coverage API JSON response offline |
| `--uprn <id>` | — | Optional UPRN selector when the Ofcom response contains multiple premises |
| `--osm-radius-m <m>` | `--mast-radius-m` | Optional override for Overpass search radius in metres |
| `--json` | off | Output the coverage report as JSON |

> **Note:** Ofcom decommissioned its legacy mobile API endpoint on **30 November 2026** in favour of separate 2G and 4G/5G APIs at `https://api.ofcom.org.uk`. Pass `--ofcom-url` (or set `OFCOM_MOBILE_URL`) with the `{postcode}` URL template from your Ofcom Developer Portal subscription.

This tool intentionally does **not** query crowdsourced cell-location databases (OpenCelliD, BeaconDB) and does **not** scrape CellMapper; instead it provides direct verification links for manual pinning.

## Validate, Split & Merge CellDex Datasets (`validate`, `split`, `merge`)

Designed for maintaining community `.cdx` repositories (such as `uk-celldex`) via CI:

```bash
# Validate every .cdx file recursively with strict UK band/coord/PLMN checks
cellmapping-tools validate --strict-uk --uk-only data/

# Preview splitting a combined Towerbird .cdx export into data/<plmn>/<AREA>.cdx
cellmapping-tools split combined.cdx --output-dir data/ --confirmed-only --uk-only --dry-run

# Write/merge split files while omitting specific postcode areas for privacy
cellmapping-tools split combined.cdx --output-dir data/ --confirmed-only --uk-only --exclude-areas AB,IV

# Merge and deduplicate into one sorted file (or filter to one operator)
cellmapping-tools merge data/ --output dist/uk-all.cdx
cellmapping-tools merge data/ --plmn 23410 --output dist/uk-23410-o2.cdx --allow-empty
```

## Estimate Sector Azimuths from Own Logs (`azimuths`)

Compute clean-room sector bearings (`az=0..359`) for confirmed `.cdx` sites directly from your own GPS-tagged serving-cell logs (no CellMapper data required):

```bash
# Preview (dry-run — no files modified)
cellmapping-tools azimuths data/23410/SW.cdx --logs my-drive-logs/

# Apply in place after strict celldex 1 validation
cellmapping-tools azimuths data/23410/SW.cdx --logs my-drive-logs/ --in-place

# Tune sample / concentration thresholds or replace existing az= values
cellmapping-tools azimuths data/23410/SW.cdx --logs my-drive-logs/ \
  --min-samples 8 --min-concentration 0.55 --overwrite-existing --in-place
```

Supported self-recorded formats (plain or `.gz` for text/JSON):
- Delimited text: `.csv`, `.tsv`, `.ntm`, `.txt` (auto-detects `;`, `\t`, or `,`; includes Android Network Survey v2.2+ per-RAT CSVs and headerless NetMonster `.ntm`)
- Structured JSON: `.json`, `.jsonl`, `.ndjson`, `.geojson` (`FeatureCollection`)
- Read-only SQLite / GeoPackage: `.db`, `.sqlite`, `.sqlite3`, `.gpkg` (including Tower Collector's 3-table schema and older Android Network Survey GeoPackages)

Only confirmed sites (numeric `lat`/`lon`) are updated; neighbor-cell rows, very close/distant samples (`--min-distance-m 50`, `--max-distance-m 10000`), poor GPS fixes (`--max-gps-accuracy-m 50`), and scattered/omni cells (`--min-concentration 0.45`) are filtered out automatically, and ~11 m spatial grid deduplication prevents stationary dwell time from skewing bearings.

## Locate Unmapped Masts from Drive Logs (`locate`)

Estimate unmapped EE, Vodafone, Three, or O₂ eNB/gNB locations strictly from your own GPS + serving-cell logs and snap each estimate to open UK physical mast candidates for quick manual verification (no CellMapper/OpenCelliD/BeaconDB):

```bash
# Find unmapped multi-sector EE nodes and snap to OSM/VOA/MBNL candidates
cellmapping-tools locate --logs my-drive-logs/ --cdx data/23410/ --plmn ee --min-sectors 2

# Self-check calibration accuracy against already-confirmed O2 nodes (offline)
cellmapping-tools locate --logs my-drive-logs/ --cdx data/23410/ --plmn o2 --include-mapped --no-osm --no-voa
```

- Uses **RSRP-weighted peak estimation** plus robust **LTE Timing Advance (`ta`) ring fitting** (default `--ta-bias-m 150`, calibrated against confirmed UK O₂ masts).
- Scores 4 confidence tiers (`very_high`, `high`, `medium`, `low`) using TA availability, active sector count (`>= 3` points/sector), 2D track aspect ratio (distinguishing straight roads from loops), and operator-matched physical mast corroboration within `250 m`. Filter with `--min-confidence`.
- Matches nearby **confirmed CellDex JV co-locations** (Cornerstone / Beacon, MBNL, VodafoneThree MOCN), **exact OpenStreetMap masts** (via a single batched Overpass bbox query when area span ≤ 0.6°), and **VOA rated telecom sites** (`~approx`).
- Prints ranked candidates with direct **Google Maps** and **Street View** links for quick visual verification before adding confirmed pins to a `.cdx` dataset.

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

- The CellDex (`.cdx`) file format was designed and documented by **[Towerbird](https://github.com/btsearch/android)** (formerly btsearch; [`btsearch/btsearch`](https://github.com/btsearch/btsearch)). This package implements an independent Python validator for the format.
- Optional reverse-geocoded labels returned by `--reverse-geocode` and physical mast data from `masts` / `--include-osm-masts` use [OpenStreetMap](https://www.openstreetmap.org/copyright) data via Nominatim and Overpass (© OpenStreetMap contributors, licensed under the [Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/)).
- UK postcode resolution uses [Postcodes.io](https://postcodes.io/) (contains Royal Mail, ONS, and OS data © Crown copyright, Open Government Licence).
- Rated UK telecom mast sites come from the Valuation Office Agency Non-Domestic Rating List (Open Government Licence v3.0) via [mastdatabase.co.uk](https://mastdatabase.co.uk/), and live coverage tile sampling uses public carrier coverage tile archives hosted at `coveragetiles.com`.
- Optional coverage predictions in `coverage` use [Ofcom Connected Nations](https://api.ofcom.org.uk/) data (Open Government Licence v3.0).

## Disclaimer

This is an unofficial community tool with no affiliation to Telefónica UK / O₂, VMO2, Vodafone, Three, EE, Ofcom, Postcodes.io, CellMapper, or OpenStreetMap. It queries publicly accessible endpoints for cell lookup, mast discovery, coverage comparison, and CellDex maintenance — please keep request delays respectful.

## License

[Apache-2.0](https://github.com/nlgntr/cellmapping-tools/blob/main/LICENSE)
