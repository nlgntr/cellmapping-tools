"""Unit tests for pure-stdlib PNG decoding and live UK coverage classifiers."""

from __future__ import annotations

import struct
import unittest
import urllib.error
import zlib
from typing import Any

from cellmapping_tools.uk_live_coverage import (
    LiveUkCoverageClient,
    classify_ee_2g4g_pixel,
    classify_ee_5g_pixel,
    classify_o2_pixel,
    classify_three_pixel,
    classify_vodafone_pixel,
    decode_png_pixel,
    latlon_to_slippy_tile,
)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    """Build a single PNG chunk with CRC32."""
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_png(
    width: int,
    height: int,
    color_type: int,
    rows: list[bytes],
    bit_depth: int = 8,
    plte: bytes = b"",
    trns: bytes = b"",
    filter_type: int = 0,
) -> bytes:
    """Construct a minimal valid PNG image for testing `decode_png_pixel`."""
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    raw_scanlines = b"".join(bytes([filter_type]) + row for row in rows)
    chunks = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", ihdr)]
    if plte:
        chunks.append(_png_chunk(b"PLTE", plte))
    if trns:
        chunks.append(_png_chunk(b"tRNS", trns))
    chunks.append(_png_chunk(b"IDAT", zlib.compress(raw_scanlines)))
    chunks.append(_png_chunk(b"IEND", b""))
    return b"".join(chunks)


class TestSlippyTileAndPngDecoder(unittest.TestCase):
    """Tests for Web Mercator tile math and pure-stdlib PNG decoding."""

    def test_latlon_to_slippy_tile_westminster(self) -> None:
        tx, ty, px, py = latlon_to_slippy_tile(51.501009, -0.141588, zoom=14)
        self.assertEqual((tx, ty, px, py), (8185, 5448, 142, 144))
        with self.assertRaises(ValueError):
            latlon_to_slippy_tile(89.0, 0.0)
        with self.assertRaises(ValueError):
            latlon_to_slippy_tile(51.4, 200.0)

    def test_decode_rgba_rgb_and_indexed_png(self) -> None:
        # RGBA (color type 6) with 2 pixels
        rgba_png = _make_png(2, 1, 6, [bytes([0, 156, 156, 255, 102, 196, 196, 102])])
        self.assertEqual(decode_png_pixel(rgba_png, 0, 0), (0, 156, 156, 255))
        self.assertEqual(decode_png_pixel(rgba_png, 1, 0), (102, 196, 196, 102))

        # RGB (color type 2)
        rgb_png = _make_png(1, 1, 2, [bytes([255, 230, 0])])
        self.assertEqual(decode_png_pixel(rgb_png, 0, 0), (255, 230, 0, 255))

        # Indexed 8-bit with PLTE + tRNS (color type 3)
        plte = bytes([0, 153, 216, 250, 169, 74])
        trns = bytes([255, 180])
        idx_png = _make_png(2, 1, 3, [bytes([0, 1])], plte=plte, trns=trns)
        self.assertEqual(decode_png_pixel(idx_png, 0, 0), (0, 153, 216, 255))
        self.assertEqual(decode_png_pixel(idx_png, 1, 0), (250, 169, 74, 180))

        # Indexed 4-bit
        idx4_png = _make_png(2, 1, 3, [bytes([0x01])], bit_depth=4, plte=plte, trns=trns)
        self.assertEqual(decode_png_pixel(idx4_png, 0, 0), (0, 153, 216, 255))
        self.assertEqual(decode_png_pixel(idx4_png, 1, 0), (250, 169, 74, 180))

    def test_decode_rejects_bad_signature_and_bounds(self) -> None:
        with self.assertRaises(ValueError):
            decode_png_pixel(b"not-a-png", 0, 0)
        rgba_png = _make_png(1, 1, 6, [bytes([1, 2, 3, 255])])
        with self.assertRaises(ValueError):
            decode_png_pixel(rgba_png, 2, 0)


class TestPixelClassifiers(unittest.TestCase):
    """Tests for EE, O₂, Three, and Vodafone tile pixel classifiers."""

    def test_all_operator_classifiers(self) -> None:
        self.assertEqual(classify_ee_2g4g_pixel((0, 156, 156, 255)), ("Good indoors & outdoors", 3))
        self.assertEqual(classify_ee_2g4g_pixel((102, 196, 196, 255)), ("Good outdoors", 2))
        self.assertEqual(classify_ee_2g4g_pixel(None), ("None", 0))

        self.assertEqual(classify_ee_5g_pixel((255, 230, 0, 255)), ("Good indoors & outdoors", 3))
        self.assertEqual(classify_ee_5g_pixel((254, 247, 186, 255)), ("Good outdoors", 2))
        self.assertEqual(classify_ee_5g_pixel((0, 0, 0, 0)), ("None", 0))

        self.assertEqual(classify_o2_pixel((0, 153, 216, 255)), ("Good indoors & outdoors", 3))
        self.assertEqual(classify_o2_pixel((250, 169, 74, 255)), ("Good outdoors", 2))

        self.assertEqual(classify_three_pixel((220, 53, 14, 255)), ("Good indoors & outdoors", 3))
        self.assertEqual(classify_three_pixel((190, 93, 69, 147)), ("Good outdoors", 2))

        self.assertEqual(classify_vodafone_pixel((255, 0, 0, 255)), ("Good indoors & outdoors", 3))
        self.assertEqual(classify_vodafone_pixel((245, 118, 118, 255)), ("Good outdoors", 2))
        self.assertEqual(classify_vodafone_pixel((243, 175, 175, 255)), ("Limited", 1))
        self.assertEqual(classify_vodafone_pixel((253, 253, 253, 0)), ("None", 0))


class TestLiveUkCoverageClient(unittest.TestCase):
    """Tests for concurrent multi-carrier fetching and graceful error degradation."""

    def test_fetch_all_with_band_details_and_status(self) -> None:
        def solid_256(r: int, g: int, b: int, a: int) -> bytes:
            row = bytes([r, g, b, a]) * 256
            return _make_png(256, 256, 6, [row] * 256)

        t_ee_out = solid_256(102, 196, 196, 255)
        t_ee_5g_out = solid_256(254, 247, 186, 255)
        t_o2_in = solid_256(0, 153, 216, 255)
        t_3_in = solid_256(220, 53, 14, 255)
        t_vf_out = solid_256(245, 118, 118, 255)
        t_clear = solid_256(0, 0, 0, 0)

        def fake_bytes_256(url: str) -> bytes | None:
            if "234-30" in url:
                if "/5g_3400/" in url:
                    return t_clear
                if "/5g" in url:
                    return t_ee_5g_out
                return t_ee_out
            if "234-10" in url:
                return t_o2_in
            if "234-20" in url:
                return t_3_in
            if "234-15" in url:
                return t_vf_out
            return None

        def fake_json(
            url: str,
            payload: dict[str, Any] | None,
            headers: dict[str, str],
        ) -> dict[str, Any]:
            if "rigview" in url:
                return {
                    "coverage": {"fourGVolte": "1", "fiveG": "3"},
                    "nsc": {"issue": {"category": "NOISSUEFOUND"}},
                }
            if "VF_IMPACT_FOOTPRINT" in url:
                return {"results": [{"attributes": {"Classify.Pixel Value": "1"}}]}
            return {}

        client = LiveUkCoverageClient(fetch_bytes_fn=fake_bytes_256, fetch_json_fn=fake_json)
        res = client.fetch_all(51.501009, -0.141588, postcode="SW1A 1AA")

        self.assertEqual(res["EE"].cov_4g, "Good outdoors")
        self.assertTrue(any("no n78 (3.4 GHz)" in d for d in res["EE"].band_details))
        self.assertTrue(any("n1 (2100 MHz)" in d for d in res["EE"].band_details))
        self.assertEqual(res["O2"].cov_4g, "Good indoors & outdoors")
        self.assertEqual(res["Three"].live_status, "No RAN issues")
        self.assertIn("5G live", res["Three"].band_details[0])
        self.assertEqual(res["Vodafone"].cov_4g, "Good outdoors")
        self.assertEqual(res["Vodafone"].live_status, "Active outage footprint")

    def test_degrades_gracefully_on_network_errors(self) -> None:
        def boom_bytes(url: str) -> bytes | None:
            raise urllib.error.URLError("offline")

        def boom_json(
            url: str,
            payload: dict[str, Any] | None,
            headers: dict[str, str],
        ) -> dict[str, Any]:
            raise urllib.error.URLError("offline")

        client = LiveUkCoverageClient(fetch_bytes_fn=boom_bytes, fetch_json_fn=boom_json)
        res = client.fetch_all(51.501009, -0.141588, postcode="SW1A 1AA")
        self.assertEqual(set(res.keys()), {"EE", "O2", "Three", "Vodafone"})
        self.assertEqual(res["EE"].sources, ())
        self.assertIsNone(res["O2"].cov_4g)


if __name__ == "__main__":
    unittest.main()
