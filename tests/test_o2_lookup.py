"""Unit tests for O₂ cell lookup, CellDex updates, and CLI entry points."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from cellmapping_tools import cli, o2_lookup
from cellmapping_tools.celldex import validate_celldex
from cellmapping_tools.o2_lookup import (
    LookupResult,
    ParsedCell,
    build_signed_geocode_url,
    custom_encode_uri_component,
    extract_unconfirmed_o2_cells_from_cdx,
    parse_cell_spec,
    parse_geocode_response,
    update_o2_sites_in_cdx,
)


class TestParseCellSpec(unittest.TestCase):
    """Tests for parsing LTE/NR/decimal/hex O₂ cell specs."""

    def test_parses_explicit_and_inferred_specs(self) -> None:
        lte = parse_cell_spec("lte:542131/110")
        self.assertEqual(lte.rat, "LTE")
        self.assertEqual(lte.full_id, 138_785_646)
        self.assertEqual(lte.hex_query, "cell:845B36E")

        nr = parse_cell_spec("nr:9903/10702")
        self.assertEqual(nr.rat, "NR")
        self.assertEqual(nr.full_id, (9903 << 14) | 10702)
        self.assertEqual(nr.hex_query, "cell:9ABE9CE")

        inferred_lte = parse_cell_spec("542131/110")
        self.assertEqual(inferred_lte.rat, "LTE")
        self.assertEqual(inferred_lte.hex_query, "cell:845B36E")

        inferred_nr = parse_cell_spec("9903/10702")
        self.assertEqual(inferred_nr.rat, "NR")
        self.assertEqual(inferred_nr.hex_query, "cell:9ABE9CE")

    def test_strips_leading_zeros_and_normalizes_hex(self) -> None:
        self.assertEqual(parse_cell_spec("0x0845b36e").hex_query, "cell:845B36E")
        self.assertEqual(parse_cell_spec("cell:00845b36e").hex_query, "cell:845B36E")
        self.assertEqual(parse_cell_spec("138785646").hex_query, "cell:845B36E")

    def test_parses_o2_csr_specs(self) -> None:
        short = parse_cell_spec("csr:4870")
        self.assertEqual(short.rat, "CSR")
        self.assertEqual(short.full_id, 4870)
        self.assertEqual(short.hex_query, "004870")

        padded = parse_cell_spec("csr:004870")
        self.assertEqual(padded.rat, "CSR")
        self.assertEqual(padded.full_id, 4870)
        self.assertEqual(padded.hex_query, "004870")

        prefixed = parse_cell_spec("CSR:CSR037115")
        self.assertEqual(prefixed.rat, "CSR")
        self.assertEqual(prefixed.full_id, 37115)
        self.assertEqual(prefixed.hex_query, "037115")

    def test_rejects_invalid_specs(self) -> None:
        for bad in (
            "",
            "0",
            "0xZZZ",
            "lte:542131/256",
            "gsm:1/2",
            "not-a-cell",
            "csr:",
            "csr:0",
            "csr:000000",
            "csr:1234567",
            "csr:abc",
        ):
            with self.assertRaises(ValueError):
                parse_cell_spec(bad)


class TestSpatialBuzzSigningAndParsing(unittest.TestCase):
    """Tests for SpatialBuzz URL signing and response parsing."""

    def test_custom_encode_and_crc32_signing(self) -> None:
        self.assertEqual(custom_encode_uri_component("cell:845B36E"), "cell%3A845B36E")
        url = build_signed_geocode_url(
            "cell:845B36E",
            token="TESTTOKEN",
            session_id="00000000-0000-0000-0000-000000000000",
        )
        self.assertIn("/auth/TESTTOKEN:::", url)
        self.assertTrue(url.endswith("?id=00000000-0000-0000-0000-000000000000"))
        sig_part = url.split(":::", 1)[1].split("?", 1)[0]
        self.assertRegex(sig_part, r"^[0-9A-F]{8}$")

    def test_csr_url_signing_and_response_parsing(self) -> None:
        csr = parse_cell_spec("csr:4870")
        url = build_signed_geocode_url(
            csr.hex_query,
            token="TESTTOKEN",
            session_id="00000000-0000-0000-0000-000000000000",
        )
        self.assertIn("/address/004870/customer/", url)
        parsed = parse_geocode_response(
            csr,
            {
                "not_found": "False",
                "lon": -0.126709,
                "lat": 51.50686,
                "result_count": 1,
                "search_results": [
                    {
                        "counter": 1,
                        "id": "004870",
                        "point": {"lon": -0.126709, "lat": 51.50686},
                    }
                ],
            },
        )
        self.assertTrue(parsed.found)
        self.assertEqual(parsed.rat, "CSR")
        self.assertEqual(parsed.csr_id, "004870")
        self.assertAlmostEqual(parsed.lat, 51.50686, places=6)

    def test_parse_found_and_not_found_responses(self) -> None:
        cell = parse_cell_spec("lte:542131/110")
        found = parse_geocode_response(
            cell,
            {
                "not_found": "False",
                "lon": -0.126709,
                "lat": 51.50686,
                "result_count": 1,
                "search_results": [
                    {
                        "counter": 1,
                        "id": "004870",
                        "point": {"lon": -0.126709, "lat": 51.50686},
                    }
                ],
            },
        )
        self.assertTrue(found.found)
        self.assertAlmostEqual(found.lat, 51.50686, places=6)
        self.assertAlmostEqual(found.lon, -0.126709, places=6)
        self.assertEqual(found.csr_id, "004870")

        missing = parse_geocode_response(
            cell,
            {
                "not_found": "True",
                "lon": -999999,
                "lat": -999999,
                "result_count": 0,
                "search_results": [],
            },
        )
        self.assertFalse(missing.found)
        self.assertIsNone(missing.lat)
        self.assertIsNone(missing.csr_id)


class TestCdxExtraction(unittest.TestCase):
    """Tests for extracting unconfirmed O₂ cells from a .cdx file."""

    def test_extracts_only_unconfirmed_o2_cells(self) -> None:
        content = "\n".join(
            [
                "celldex 1",
                "site 23410 51.50686 -0.126709",
                "  lte 542131/110 tac=10001 pci=251 ch=6400",
                "",
                "site 23410",
                "  lte 500001/110 tac=10002 pci=303 ch=3725",
                "  nr - pci=2 ch=152690 band=28 nsa",
                "",
                "site 23410 - -",
                "  nr 9903/10702 tac=20001 pci=515 ch=152690 band=28",
                "",
                "site 23430",
                "  nr 90001/1 tac=30001 pci=627 ch=636768 band=78",
            ]
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "sample.cdx"
            path.write_text(content, encoding="utf-8")
            extracted = extract_unconfirmed_o2_cells_from_cdx(path)
            self.assertEqual(
                [(c.rat, c.hex_query) for c in extracted],
                [("LTE", "cell:7A1216E"), ("NR", "cell:9ABE9CE")],
            )


class _FakeO2Client:
    """In-memory stub for O2CoverageClient in unit tests."""

    def __init__(self, responses: dict[str, tuple[float, float, str | None, str | None]]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def lookup_cell(self, parsed: ParsedCell) -> LookupResult:
        self.calls.append(parsed.hex_query)
        hit = self.responses.get(parsed.hex_query)
        if hit is None:
            return LookupResult(
                spec=parsed.spec,
                rat=parsed.rat,
                full_id=parsed.full_id,
                hex_query=parsed.hex_query,
                found=False,
            )
        lat, lon, csr_id, label = hit
        return LookupResult(
            spec=parsed.spec,
            rat=parsed.rat,
            full_id=parsed.full_id,
            hex_query=parsed.hex_query,
            found=True,
            lat=lat,
            lon=lon,
            csr_id=csr_id,
            label=label,
        )


class TestUpdateO2SitesInCdx(unittest.TestCase):
    """Tests for updating all O₂ sites in a .cdx file."""

    def test_updates_existing_and_unconfirmed_o2_preserves_labels_and_other_nets(self) -> None:
        sample_cdx = "\n".join(
            [
                "celldex 1",
                'net 23410 "O₂" color=0050FF gnb=22',
                'net 23430 "EE" color=007B85 gnb=22',
                "",
                'site 23410 51.5068000 -0.1267000 "Trafalgar Square"',
                "  lte 542131/110 tac=10001 pci=251 ch=6400",
                "  lte 542131/120 tac=10001 pci=252 ch=6400",
                "",
                'site 23410 51.5070000 -0.1270000 "Whitehall"',
                "  nr 10001/10001 tac=20001 pci=1 ch=636000 band=78",
                "  nr 10001/10002 tac=20001 pci=2 ch=648768 band=78",
                "",
                'site 23410 51.5080000 -0.1280000 "The Mall"',
                "  nr 10002/10001 tac=20002 pci=375 ch=152690 band=28",
                "",
                "site 23410 - -",
                "  lte 500001/110 tac=10002 pci=303 ch=3725",
                "",
                "site 23410 - -",
                "  nr 9903/10702 tac=20001 pci=515 ch=152690 band=28",
                "",
                "site 23410 - -",
                "  nr - pci=2 ch=152690 band=28 nsa",
                "",
                'site 23430 51.5100000 -0.1300000 "The Strand"',
                "  lte 12345/2 tac=30001 pci=10 ch=1617",
            ]
        ) + "\n"

        # 542131/110 -> cell:845B36E
        # 10001/10001 -> miss (cell:9C46711), fallback 10001/10002 -> cell:9C46712
        # 500001/110 -> cell:7A1216E
        # 9903/10702 -> cell:9ABE9CE
        client = _FakeO2Client(
            {
                "cell:845B36E": (51.50686, -0.126709, "004870", "Wrong New Label"),
                "cell:9C46712": (51.50705, -0.12702, "000102", None),
                "cell:7A1216E": (51.51000, -0.13000, "000103", "Leicester Square"),
                "cell:9ABE9CE": (51.50686, -0.126709, "004870", None),
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "in.cdx"
            dst = Path(tmpdir) / "out.cdx"
            src.write_text(sample_cdx, encoding="utf-8")

            stats = update_o2_sites_in_cdx(src, client=client, output_path=dst, delay_s=0.0)
            out_text = dst.read_text(encoding="utf-8")

        self.assertEqual(stats.total_o2_sites, 6)
        self.assertEqual(stats.updated_existing, 2)
        self.assertEqual(stats.newly_located, 2)
        self.assertEqual(stats.not_found_kept, 1)
        self.assertEqual(stats.skipped_no_cell_id, 1)
        self.assertEqual(
            client.calls,
            [
                "cell:845B36E",
                "cell:9C46711",
                "cell:9C46712",
                "cell:9C4A711",
                "cell:7A1216E",
                "cell:9ABE9CE",
            ],
        )

        out_lines = out_text.splitlines()
        self.assertIn('net 23430 "EE" color=007B85 gnb=22', out_lines)
        self.assertIn('site 23410 51.50686 -0.126709 "Trafalgar Square"', out_lines)
        self.assertIn('site 23410 51.50705 -0.12702 "Whitehall"', out_lines)
        self.assertIn('site 23410 51.5080000 -0.1280000 "The Mall"', out_lines)
        self.assertIn('site 23410 51.51 -0.13 "Leicester Square"', out_lines)
        self.assertIn("site 23410 51.50686 -0.126709", out_lines)
        self.assertIn("site 23410 - -", out_lines)
        self.assertIn('site 23430 51.5100000 -0.1300000 "The Strand"', out_lines)

        vstats = validate_celldex(out_text)
        self.assertEqual(vstats.skipped_lines, 0)
        self.assertEqual(vstats.site_count, 7)

    def test_relabels_existing_sites_only_when_shift_exceeds_threshold(self) -> None:
        sample_cdx = "\n".join(
            [
                "celldex 1",
                'net 23410 "O₂" color=0050FF gnb=22',
                "",
                'site 23410 51.5068000 -0.1267000 "Trafalgar Square"',
                "  lte 542131/110 tac=10001 pci=251 ch=6400",
                "",
                'site 23410 51.5080000 -0.1280000 "Old Square"',
                "  lte 500002/110 tac=10002 pci=300 ch=6400",
            ]
        ) + "\n"

        # 542131/110 shifts ~6.7 m (< 50 m) -> keeps "Trafalgar Square"
        # 500002/110 shifts ~611 m (>= 50 m) -> relabels to "National Gallery"
        client = _FakeO2Client(
            {
                "cell:845B36E": (51.50686, -0.126709, "004870", "Different Road"),
                "cell:7A1226E": (51.51350, -0.12800, "000200", "National Gallery"),
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "in.cdx"
            dst_default = Path(tmpdir) / "out_default.cdx"
            dst_disabled = Path(tmpdir) / "out_disabled.cdx"
            src.write_text(sample_cdx, encoding="utf-8")

            stats_default = update_o2_sites_in_cdx(
                src, client=client, output_path=dst_default, delay_s=0.0, relabel_threshold_m=50.0
            )
            lines_default = dst_default.read_text(encoding="utf-8").splitlines()
            self.assertEqual(stats_default.relabeled_existing, 1)
            self.assertIn('site 23410 51.50686 -0.126709 "Trafalgar Square"', lines_default)
            self.assertIn('site 23410 51.5135 -0.128 "National Gallery"', lines_default)

            stats_disabled = update_o2_sites_in_cdx(
                src, client=client, output_path=dst_disabled, delay_s=0.0, relabel_threshold_m=None
            )
            lines_disabled = dst_disabled.read_text(encoding="utf-8").splitlines()
            self.assertEqual(stats_disabled.relabeled_existing, 0)
            self.assertIn('site 23410 51.5135 -0.128 "Old Square"', lines_disabled)

    def test_reverse_geocoder_called_lazily_only_when_needed(self) -> None:
        sample_cdx = "\n".join(
            [
                "celldex 1",
                'net 23410 "O₂" color=0050FF gnb=22',
                "",
                # Minor shift (<50m) with existing label -> MUST NOT geocode.
                'site 23410 51.5068000 -0.1267000 "Keep Me"',
                "  lte 542131/110 tac=10001 pci=251 ch=6400",
                "",
                # Large shift (>=50m) with existing label -> MUST geocode.
                'site 23410 51.5080000 -0.1280000 "Old Road"',
                "  lte 500002/110 tac=10002 pci=300 ch=6400",
                "",
                # Existing coords without a label -> MUST geocode.
                "site 23410 51.5070000 -0.1270000",
                "  nr 10001/10002 tac=20001 pci=2 ch=648768 band=78",
                "",
                # Newly located without a label -> MUST geocode.
                "site 23410 - -",
                "  lte 500001/110 tac=10002 pci=303 ch=3725",
            ]
        ) + "\n"

        client = _FakeO2Client(
            {
                "cell:845B36E": (51.50686, -0.126709, "004870", None),
                "cell:7A1226E": (51.51350, -0.12800, "000200", None),
                "cell:9C46712": (51.50705, -0.12702, "000102", None),
                "cell:7A1216E": (51.51000, -0.13000, "000103", None),
            }
        )
        geocoder_calls: list[tuple[float, float]] = []
        labels = {
            (51.51350, -0.12800): "National Gallery",
            (51.50705, -0.12702): "Whitehall",
            (51.51000, -0.13000): "Leicester Square",
        }

        def fake_geocoder(lat: float, lon: float) -> str | None:
            geocoder_calls.append((lat, lon))
            return labels.get((lat, lon))

        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "in.cdx"
            dst = Path(tmpdir) / "out.cdx"
            src.write_text(sample_cdx, encoding="utf-8")

            stats = update_o2_sites_in_cdx(
                src,
                client=client,
                output_path=dst,
                delay_s=0.0,
                relabel_threshold_m=50.0,
                reverse_geocoder=fake_geocoder,
            )
            out_lines = dst.read_text(encoding="utf-8").splitlines()

        self.assertEqual(
            geocoder_calls,
            [
                (51.51350, -0.12800),
                (51.50705, -0.12702),
                (51.51000, -0.13000),
            ],
        )
        self.assertEqual(stats.relabeled_existing, 1)
        self.assertIn('site 23410 51.50686 -0.126709 "Keep Me"', out_lines)
        self.assertIn('site 23410 51.5135 -0.128 "National Gallery"', out_lines)
        self.assertIn('site 23410 51.50705 -0.12702 "Whitehall"', out_lines)
        self.assertIn('site 23410 51.51 -0.13 "Leicester Square"', out_lines)

        # When reverse_geocoder is None, no labels are invented.
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "in.cdx"
            dst = Path(tmpdir) / "out_none.cdx"
            src.write_text(sample_cdx, encoding="utf-8")
            update_o2_sites_in_cdx(
                src,
                client=client,
                output_path=dst,
                delay_s=0.0,
                relabel_threshold_m=50.0,
                reverse_geocoder=None,
            )
            out_lines = dst.read_text(encoding="utf-8").splitlines()
        self.assertIn('site 23410 51.5135 -0.128 "Old Road"', out_lines)
        self.assertIn("site 23410 51.51 -0.13", out_lines)


class TestCliEntryPoints(unittest.TestCase):
    """Smoke tests for both `o2-cell-lookup` and `cellmapping-tools o2-lookup` CLIs."""

    def test_o2_lookup_no_query_text(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = o2_lookup.main(["--no-query", "lte:542131/110"])
        self.assertEqual(code, 0)
        self.assertIn("cell:845B36E", buf.getvalue())

    def test_o2_lookup_no_query_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = o2_lookup.main(["--no-query", "--json", "9903/10702"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload[0]["hex_query"], "cell:9ABE9CE")
        self.assertEqual(payload[0]["rat"], "NR")

    def test_unified_cli_o2_lookup_subcommand(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["o2-lookup", "--no-query", "542131/110"])
        self.assertEqual(code, 0)
        self.assertIn("cell:845B36E", buf.getvalue())

    def test_o2_lookup_csr_no_query_text_and_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = o2_lookup.main(["--no-query", "csr:4870"])
        self.assertEqual(code, 0)
        self.assertIn("004870", buf.getvalue())
        self.assertIn("rat=CSR", buf.getvalue())

        jbuf = io.StringIO()
        with redirect_stdout(jbuf):
            code = o2_lookup.main(["--no-query", "--json", "csr:4870"])
        self.assertEqual(code, 0)
        payload = json.loads(jbuf.getvalue())
        self.assertEqual(payload[0]["rat"], "CSR")
        self.assertEqual(payload[0]["full_id"], 4870)
        self.assertEqual(payload[0]["hex_query"], "004870")

    def test_invalid_cell_spec_returns_exit_code_2(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            code = o2_lookup.main(["--no-query", "bad-cell"])
        self.assertEqual(code, 2)
        self.assertIn("Error:", err.getvalue())


if __name__ == "__main__":
    unittest.main()
