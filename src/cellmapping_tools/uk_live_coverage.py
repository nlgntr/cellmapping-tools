"""Live UK mobile coverage sampling using public carrier tiles and status APIs.

Pure Python 3.10+ stdlib implementation with zero runtime dependencies:
  - EE (`23430`): `234-30.coveragetiles.com` (2G, 4G all + B20/B3/B7, 5G all + n78/n1)
  - O₂ (`23410`): `234-10.coveragetiles.com` (2G, 4G, 5G)
  - Three (`23420`): `234-20.coveragetiles.com` (4G, 5G) + live `rigview` status/grade API
  - Vodafone (`23415`): `234-15.coveragetiles.com` (2G, 4G, 5G) + ArcGIS outage footprint check

Includes a minimal single-pixel PNG decoder (color types 0, 2, 3, 4, 6; all five
scanline filters) so coverage tiles can be inspected without Pillow or external libs.
"""

from __future__ import annotations

import json
import math
import struct
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from cellmapping_tools import __version__

USER_AGENT = f"cellmapping-tools/{__version__} (https://github.com/nlgntr/cellmapping-tools)"
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

DEFAULT_TILE_ZOOM = 14
EE_TILE_BASE = "https://234-30.coveragetiles.com/2025-03-12"
O2_TILE_BASE = "https://234-10.coveragetiles.com/v208"
THREE_TILE_BASE = "https://234-20.coveragetiles.com/2024-12-06"
VF_TILE_BASE = "https://234-15.coveragetiles.com/2025-02-10"
THREE_RIGVIEW_URL = "https://www.three.co.uk/bin/threedigital/rigview"
VF_IMPACT_IDENTIFY_URL = (
    "https://mapserver.vodafone.co.uk/arcgis/rest/services/"
    "VF_IMPACT_FOOTPRINT/MapServer/identify"
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_THREE_4G_LABELS: dict[str, str] = {
    "0": "Unavailable",
    "1": "Good",
    "2": "Very good",
    "3": "Excellent",
}
_THREE_5G_LABELS: dict[str, str] = {
    "0": "Unavailable",
    "1": "Available",
    "2": "Available",
    "3": "live",
}


@dataclass(frozen=True)
class LiveOperatorCoverage:
    """Live predicted coverage, band details, and network status for one UK MNO."""

    operator: str
    cov_2g: str | None = None
    cov_4g: str | None = None
    cov_5g: str | None = None
    score_4g: int = 0
    score_5g: int = 0
    band_details: tuple[str, ...] = ()
    live_status: str | None = None
    sources: tuple[str, ...] = ()


def latlon_to_slippy_tile(
    lat: float,
    lon: float,
    zoom: int = DEFAULT_TILE_ZOOM,
) -> tuple[int, int, int, int]:
    """Convert WGS84 `(lat, lon)` to Web Mercator `(tile_x, tile_y, pixel_x, pixel_y)`."""
    if not (-85.0511 <= lat <= 85.0511):
        raise ValueError(f"Latitude {lat} out of Web Mercator range")
    if not (-180.0 <= lon <= 180.0):
        raise ValueError(f"Longitude {lon} out of range")
    n = 1 << zoom
    x_float = (lon + 180.0) / 360.0 * n
    lat_rad = math.radians(lat)
    y_float = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n
    tx = min(n - 1, max(0, int(x_float)))
    ty = min(n - 1, max(0, int(y_float)))
    px = min(255, max(0, int((x_float - tx) * 256)))
    py = min(255, max(0, int((y_float - ty) * 256)))
    return tx, ty, px, py


def _paeth_predictor(a: int, b: int, c: int) -> int:
    """Return the PNG Paeth predictor value for neighbouring bytes."""
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png_pixel(raw: bytes, px: int, py: int) -> tuple[int, int, int, int]:
    """Decode a single `(r, g, b, a)` pixel from a non-interlaced PNG byte string.

    Supports color types 0 (Gray), 2 (RGB), 3 (Indexed PLTE + tRNS, 1/2/4/8-bit),
    4 (Gray+Alpha), and 6 (RGBA), and all five PNG scanline filters.
    """
    if len(raw) < 8 or raw[:8] != _PNG_SIGNATURE:
        raise ValueError("Invalid PNG signature")

    pos = 8
    width = 0
    height = 0
    bit_depth = 0
    color_type = 0
    interlace = 0
    plte = b""
    trns = b""
    idat = bytearray()

    while pos + 8 <= len(raw):
        chunk_len = struct.unpack(">I", raw[pos : pos + 4])[0]
        chunk_type = raw[pos + 4 : pos + 8]
        data_start = pos + 8
        data_end = data_start + chunk_len
        if data_end + 4 > len(raw):
            raise ValueError("Truncated PNG chunk")
        data = raw[data_start:data_end]
        pos = data_end + 4

        if chunk_type == b"IHDR":
            if len(data) < 13:
                raise ValueError("Invalid PNG IHDR chunk")
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(
                ">IIBBBBB", data[:13]
            )
        elif chunk_type == b"PLTE":
            plte = data
        elif chunk_type == b"tRNS":
            trns = data
        elif chunk_type == b"IDAT":
            idat.extend(data)
        elif chunk_type == b"IEND":
            break

    if width <= 0 or height <= 0:
        raise ValueError("PNG missing valid IHDR dimensions")
    if interlace != 0:
        raise ValueError("Interlaced PNG images are not supported")
    if not (0 <= px < width and 0 <= py < height):
        raise ValueError(f"Pixel ({px}, {py}) out of bounds for {width}x{height} PNG")

    channels_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    if color_type not in channels_map:
        raise ValueError(f"Unsupported PNG color type: {color_type}")
    if color_type == 3:
        if bit_depth not in (1, 2, 4, 8):
            raise ValueError(f"Unsupported indexed PNG bit depth: {bit_depth}")
        filter_bpp = 1
        stride = (width * bit_depth + 7) // 8
    else:
        if bit_depth != 8:
            raise ValueError(f"Unsupported PNG bit depth {bit_depth} for color type {color_type}")
        filter_bpp = channels_map[color_type]
        stride = width * filter_bpp

    decompressed = zlib.decompress(bytes(idat))
    expected_min = (py + 1) * (1 + stride)
    if len(decompressed) < expected_min:
        raise ValueError("Truncated PNG scanline data")

    prev = bytearray(stride)
    row = bytearray(stride)
    offset = 0
    for _ in range(py + 1):
        filter_type = decompressed[offset]
        offset += 1
        cur = bytearray(decompressed[offset : offset + stride])
        offset += stride

        if filter_type == 0:
            pass
        elif filter_type == 1:  # Sub
            for i in range(filter_bpp, stride):
                cur[i] = (cur[i] + cur[i - filter_bpp]) & 0xFF
        elif filter_type == 2:  # Up
            for i in range(stride):
                cur[i] = (cur[i] + prev[i]) & 0xFF
        elif filter_type == 3:  # Average
            for i in range(stride):
                a = cur[i - filter_bpp] if i >= filter_bpp else 0
                cur[i] = (cur[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif filter_type == 4:  # Paeth
            for i in range(stride):
                a = cur[i - filter_bpp] if i >= filter_bpp else 0
                b = prev[i]
                c = prev[i - filter_bpp] if i >= filter_bpp else 0
                cur[i] = (cur[i] + _paeth_predictor(a, b, c)) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG filter type: {filter_type}")

        prev = cur
        row = cur

    if color_type == 3:
        if bit_depth == 8:
            idx = row[px]
        elif bit_depth == 4:
            idx = (row[px // 2] >> (4 if px % 2 == 0 else 0)) & 0x0F
        elif bit_depth == 2:
            idx = (row[px // 4] >> (6 - 2 * (px % 4))) & 0x03
        else:
            idx = (row[px // 8] >> (7 - (px % 8))) & 0x01
        if idx * 3 + 2 >= len(plte):
            raise ValueError(f"PNG palette index {idx} out of range")
        r, g, b = plte[idx * 3], plte[idx * 3 + 1], plte[idx * 3 + 2]
        a = trns[idx] if idx < len(trns) else 255
        return (r, g, b, a)
    if color_type == 6:
        o = px * 4
        return (row[o], row[o + 1], row[o + 2], row[o + 3])
    if color_type == 2:
        o = px * 3
        return (row[o], row[o + 1], row[o + 2], 255)
    if color_type == 4:
        o = px * 2
        return (row[o], row[o], row[o], row[o + 1])
    g_val = row[px]
    return (g_val, g_val, g_val, 255)


def classify_ee_2g4g_pixel(rgba: tuple[int, int, int, int] | None) -> tuple[str, int]:
    """Classify an EE 2G/4G coverage tile pixel into `(label, score)`."""
    if rgba is None or rgba[3] == 0:
        return ("None", 0)
    r, _, _, _ = rgba
    if r < 50:  # Dark teal #009c9c
        return ("Good indoors & outdoors", 3)
    return ("Good outdoors", 2)  # Light teal #66c4c4


def classify_ee_5g_pixel(rgba: tuple[int, int, int, int] | None) -> tuple[str, int]:
    """Classify an EE 5G coverage tile pixel into `(label, score)`."""
    if rgba is None or rgba[3] == 0:
        return ("None", 0)
    _, _, b, _ = rgba
    if b < 100:  # Bright yellow #ffe600
        return ("Good indoors & outdoors", 3)
    return ("Good outdoors", 2)  # Pale yellow #fef7ba


def classify_o2_pixel(rgba: tuple[int, int, int, int] | None) -> tuple[str, int]:
    """Classify an O₂ coverage tile pixel into `(label, score)`."""
    if rgba is None or rgba[3] == 0:
        return ("None", 0)
    r, _, b, _ = rgba
    if b > r:  # Blue #0099d8
        return ("Good indoors & outdoors", 3)
    return ("Good outdoors", 2)  # Orange #faa94a


def classify_three_pixel(rgba: tuple[int, int, int, int] | None) -> tuple[str, int]:
    """Classify a Three UK coverage tile pixel into `(label, score)`."""
    if rgba is None or rgba[3] == 0:
        return ("None", 0)
    _, _, _, a = rgba
    if a >= 200:  # Opaque #dc350e
        return ("Good indoors & outdoors", 3)
    return ("Good outdoors", 2)  # Semi-transparent #be5d45


def classify_vodafone_pixel(rgba: tuple[int, int, int, int] | None) -> tuple[str, int]:
    """Classify a Vodafone UK coverage tile pixel into `(label, score)`."""
    if rgba is None or rgba[3] == 0:
        return ("None", 0)
    _, g, _, _ = rgba
    if g < 60:  # #ff0000 / #e60000
        return ("Good indoors & outdoors", 3)
    if g < 150:  # #f57676
        return ("Good outdoors", 2)
    return ("Limited", 1)  # #f3afaf


def _short_grade(score: int) -> str:
    """Return a concise band grade word for EE per-band detail lines."""
    if score >= 3:
        return "in/out"
    if score == 2:
        return "outdoors"
    if score == 1:
        return "limited"
    return "none"


def _default_fetch_bytes(url: str, timeout_s: float) -> bytes | None:
    """GET binary tile bytes, returning None on HTTP 404 (no coverage tile)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return resp.read()
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise


def _default_fetch_json(
    url: str,
    payload: dict[str, Any] | None,
    headers: dict[str, str],
    timeout_s: float,
) -> dict[str, Any]:
    """Send a GET or POST JSON request and decode the JSON object response."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method="POST" if data is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


class LiveUkCoverageClient:
    """Concurrent live coverage fetcher across EE, O₂, Three, and Vodafone."""

    def __init__(
        self,
        zoom: int = DEFAULT_TILE_ZOOM,
        timeout_s: float = 10.0,
        fetch_bytes_fn: Callable[[str], bytes | None] | None = None,
        fetch_json_fn: Callable[[str, dict[str, Any] | None, dict[str, str]], dict[str, Any]]
        | None = None,
    ) -> None:
        self.zoom = zoom
        self.timeout_s = timeout_s
        self._fetch_bytes = fetch_bytes_fn or (
            lambda url: _default_fetch_bytes(url, timeout_s=self.timeout_s)
        )
        self._fetch_json = fetch_json_fn or (
            lambda url, payload, headers: _default_fetch_json(
                url, payload, headers, timeout_s=self.timeout_s
            )
        )

    def _sample_tile_pixel(self, url: str, px: int, py: int) -> tuple[int, int, int, int] | None:
        """Fetch a PNG tile and decode `(px, py)`, returning None on 404."""
        raw = self._fetch_bytes(url)
        if raw is None:
            return None
        return decode_png_pixel(raw, px, py)

    def _fetch_ee(self, tx: int, ty: int, px: int, py: int) -> LiveOperatorCoverage:
        """Sample EE 2G, 4G (all + per-band), and 5G (all + n78/n1) coverage tiles."""
        sources: list[str] = []
        layer_urls = {
            "2g": f"{EE_TILE_BASE}/2g/{self.zoom}/{tx}/{ty}.png",
            "4g_volte": f"{EE_TILE_BASE}/4g_volte/{self.zoom}/{tx}/{ty}.png",
            "4g_800": f"{EE_TILE_BASE}/4g_800/{self.zoom}/{tx}/{ty}.png",
            "4g_1800": f"{EE_TILE_BASE}/4g_1800/{self.zoom}/{tx}/{ty}.png",
            "4g_2600": f"{EE_TILE_BASE}/4g_2600/{self.zoom}/{tx}/{ty}.png",
            "5g": f"{EE_TILE_BASE}/5g/{self.zoom}/{tx}/{ty}.png",
            "5g_3400": f"{EE_TILE_BASE}/5g_3400/{self.zoom}/{tx}/{ty}.png",
            "5g_2100": f"{EE_TILE_BASE}/5g_2100/{self.zoom}/{tx}/{ty}.png",
        }
        pixels: dict[str, tuple[int, int, int, int] | None] = {}
        ok_count = 0
        for name, url in layer_urls.items():
            try:
                pixels[name] = self._sample_tile_pixel(url, px, py)
                ok_count += 1
            except (urllib.error.URLError, TimeoutError, ValueError, OSError):
                pixels[name] = None

        if ok_count == 0:
            return LiveOperatorCoverage(operator="EE")

        sources.append("ee-tiles")
        cov_2g, _ = classify_ee_2g4g_pixel(pixels.get("2g"))
        cov_4g, score_4g = classify_ee_2g4g_pixel(pixels.get("4g_volte"))
        cov_5g, score_5g = classify_ee_5g_pixel(pixels.get("5g"))

        details: list[str] = []
        lte_grades: list[str] = []
        for layer, label in (("4g_800", "B20"), ("4g_1800", "B3"), ("4g_2600", "B7")):
            _, sc = classify_ee_2g4g_pixel(pixels.get(layer))
            if sc > 0:
                lte_grades.append(f"{label} {_short_grade(sc)}")
        if lte_grades:
            details.append("4G: " + ", ".join(lte_grades))

        _, sc_n78 = classify_ee_5g_pixel(pixels.get("5g_3400"))
        _, sc_n1 = classify_ee_5g_pixel(pixels.get("5g_2100"))
        nr_parts: list[str] = []
        if sc_n78 > 0:
            nr_parts.append(f"n78 (3.4 GHz) {_short_grade(sc_n78)}")
        else:
            nr_parts.append("no n78 (3.4 GHz)")
        if sc_n1 > 0:
            nr_parts.append(f"n1 (2100 MHz) {_short_grade(sc_n1)}")
        details.append("5G: " + ", ".join(nr_parts))

        return LiveOperatorCoverage(
            operator="EE",
            cov_2g=cov_2g,
            cov_4g=cov_4g,
            cov_5g=cov_5g,
            score_4g=score_4g,
            score_5g=score_5g,
            band_details=tuple(details),
            sources=tuple(sources),
        )

    def _fetch_o2(self, tx: int, ty: int, px: int, py: int) -> LiveOperatorCoverage:
        """Sample O₂ 2G, 4G, and 5G coverage tiles."""
        layer_urls = {
            "2g": f"{O2_TILE_BASE}/2g/{self.zoom}/{tx}/{ty}.png",
            "4g": f"{O2_TILE_BASE}/4g/{self.zoom}/{tx}/{ty}.png",
            "5g": f"{O2_TILE_BASE}/5g/{self.zoom}/{tx}/{ty}.png",
        }
        pixels: dict[str, tuple[int, int, int, int] | None] = {}
        ok_count = 0
        for name, url in layer_urls.items():
            try:
                pixels[name] = self._sample_tile_pixel(url, px, py)
                ok_count += 1
            except (urllib.error.URLError, TimeoutError, ValueError, OSError):
                pixels[name] = None

        if ok_count == 0:
            return LiveOperatorCoverage(operator="O2")

        cov_2g, _ = classify_o2_pixel(pixels.get("2g"))
        cov_4g, score_4g = classify_o2_pixel(pixels.get("4g"))
        cov_5g, score_5g = classify_o2_pixel(pixels.get("5g"))
        return LiveOperatorCoverage(
            operator="O2",
            cov_2g=cov_2g,
            cov_4g=cov_4g,
            cov_5g=cov_5g,
            score_4g=score_4g,
            score_5g=score_5g,
            sources=("o2-tiles",),
        )

    def _fetch_three(
        self,
        lat: float,
        lon: float,
        postcode: str | None,
        tx: int,
        ty: int,
        px: int,
        py: int,
    ) -> LiveOperatorCoverage:
        """Sample Three UK 4G/5G tiles and query Three's live `rigview` API."""
        sources: list[str] = []
        details: list[str] = []
        live_status: str | None = None

        cov_4g: str | None = None
        cov_5g: str | None = None
        score_4g = 0
        score_5g = 0

        try:
            px_4g = self._sample_tile_pixel(
                f"{THREE_TILE_BASE}/4g/{self.zoom}/{tx}/{ty}.png", px, py
            )
            px_5g = self._sample_tile_pixel(
                f"{THREE_TILE_BASE}/5g/{self.zoom}/{tx}/{ty}.png", px, py
            )
            cov_4g, score_4g = classify_three_pixel(px_4g)
            cov_5g, score_5g = classify_three_pixel(px_5g)
            sources.append("three-tiles")
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            pass

        if postcode:
            try:
                body = {
                    "location": {
                        "postcode": postcode,
                        "latitude": lat,
                        "longitude": lon,
                        "precisionLocation": "APPROXIMATE",
                    },
                    "ClientID": "COVERAGECHECKER",
                }
                headers = {
                    "Accept": "*/*",
                    "Content-Type": "application/json",
                    "Referer": "https://www.three.co.uk/support/network-and-coverage/coverage",
                    "User-Agent": BROWSER_UA,
                }
                data = self._fetch_json(THREE_RIGVIEW_URL, body, headers)
                sources.append("three-rigview")

                cov_info = data.get("coverage") if isinstance(data.get("coverage"), dict) else {}
                g4_code = str(cov_info.get("fourGVolte", ""))
                g5_code = str(cov_info.get("fiveG", ""))
                checker_parts: list[str] = []
                if g4_code in _THREE_4G_LABELS:
                    checker_parts.append(f"4G {_THREE_4G_LABELS[g4_code]}")
                    if cov_4g is None:
                        cov_4g = _THREE_4G_LABELS[g4_code]
                        score_4g = 3 if g4_code == "3" else (2 if g4_code in ("1", "2") else 0)
                if g5_code in _THREE_5G_LABELS:
                    checker_parts.append(f"5G {_THREE_5G_LABELS[g5_code]}")
                    if cov_5g is None:
                        cov_5g = _THREE_5G_LABELS[g5_code]
                        score_5g = 3 if g5_code == "3" else (2 if g5_code in ("1", "2") else 0)
                if checker_parts:
                    details.append("Three checker: " + ", ".join(checker_parts))

                nsc = data.get("nsc") if isinstance(data.get("nsc"), dict) else {}
                issue = nsc.get("issue") if isinstance(nsc.get("issue"), dict) else {}
                cat = str(issue.get("category") or "").strip()
                if cat == "NOISSUEFOUND":
                    live_status = "No RAN issues"
                elif cat:
                    live_status = f"RAN issue: {cat}"
            except (urllib.error.URLError, TimeoutError, ValueError, OSError):
                pass

        return LiveOperatorCoverage(
            operator="Three",
            cov_4g=cov_4g,
            cov_5g=cov_5g,
            score_4g=score_4g,
            score_5g=score_5g,
            band_details=tuple(details),
            live_status=live_status,
            sources=tuple(sources),
        )

    def _fetch_vodafone(
        self,
        lat: float,
        lon: float,
        tx: int,
        ty: int,
        px: int,
        py: int,
    ) -> LiveOperatorCoverage:
        """Sample Vodafone 2G/4G/5G tiles and check ArcGIS outage footprint."""
        sources: list[str] = []
        live_status: str | None = None

        cov_2g: str | None = None
        cov_4g: str | None = None
        cov_5g: str | None = None
        score_4g = 0
        score_5g = 0

        layer_urls = {
            "2g": f"{VF_TILE_BASE}/2g/{self.zoom}/{tx}/{ty}.png",
            "4g": f"{VF_TILE_BASE}/4g/{self.zoom}/{tx}/{ty}.png",
            "5g": f"{VF_TILE_BASE}/5g/{self.zoom}/{tx}/{ty}.png",
        }
        pixels: dict[str, tuple[int, int, int, int] | None] = {}
        ok_count = 0
        for name, url in layer_urls.items():
            try:
                pixels[name] = self._sample_tile_pixel(url, px, py)
                ok_count += 1
            except (urllib.error.URLError, TimeoutError, ValueError, OSError):
                pixels[name] = None

        if ok_count > 0:
            sources.append("vf-tiles")
            cov_2g, _ = classify_vodafone_pixel(pixels.get("2g"))
            cov_4g, score_4g = classify_vodafone_pixel(pixels.get("4g"))
            cov_5g, score_5g = classify_vodafone_pixel(pixels.get("5g"))

        try:
            params = urllib.parse.urlencode(
                {
                    "f": "json",
                    "geometry": f"{lon},{lat}",
                    "geometryType": "esriGeometryPoint",
                    "sr": "4326",
                    "layers": "all",
                    "tolerance": "1",
                    "mapExtent": f"{lon - 0.01},{lat - 0.01},{lon + 0.01},{lat + 0.01}",
                    "imageDisplay": "400,400,96",
                    "returnGeometry": "false",
                }
            )
            url = f"{VF_IMPACT_IDENTIFY_URL}?{params}"
            data = self._fetch_json(url, None, {"Accept": "application/json", "User-Agent": USER_AGENT})
            sources.append("vf-outage")
            results = data.get("results") or []
            if not results:
                live_status = "No outage"
            else:
                attrs = results[0].get("attributes") if isinstance(results[0], dict) else {}
                pval = str((attrs or {}).get("Classify.Pixel Value", "")).strip()
                if not pval or pval.lower() == "nodata":
                    live_status = "No outage"
                else:
                    live_status = "Active outage footprint"
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            pass

        return LiveOperatorCoverage(
            operator="Vodafone",
            cov_2g=cov_2g,
            cov_4g=cov_4g,
            cov_5g=cov_5g,
            score_4g=score_4g,
            score_5g=score_5g,
            live_status=live_status,
            sources=tuple(sources),
        )

    def fetch_all(
        self,
        lat: float,
        lon: float,
        postcode: str | None = None,
    ) -> dict[str, LiveOperatorCoverage]:
        """Fetch live coverage concurrently for EE, O₂, Three, and Vodafone."""
        tx, ty, px, py = latlon_to_slippy_tile(lat, lon, zoom=self.zoom)
        with ThreadPoolExecutor(max_workers=8) as pool:
            f_ee = pool.submit(self._fetch_ee, tx, ty, px, py)
            f_o2 = pool.submit(self._fetch_o2, tx, ty, px, py)
            f_three = pool.submit(self._fetch_three, lat, lon, postcode, tx, ty, px, py)
            f_vf = pool.submit(self._fetch_vodafone, lat, lon, tx, ty, px, py)
            return {
                "EE": f_ee.result(),
                "O2": f_o2.result(),
                "Three": f_three.result(),
                "Vodafone": f_vf.result(),
            }
