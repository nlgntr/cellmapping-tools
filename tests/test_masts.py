"""Unit tests for UK physical mast discovery, JV matching, and verification links."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from cellmapping_tools import cli
from cellmapping_tools.masts import (
    OverpassMastClient,
    PostcodesIoClient,
    VoaMastCandidate,
    VoaMastClient,
    _print_single_location_report,
    bearing_deg,
    build_verification_links,
    cardinal_direction,
    extract_voa_o2_csr,
    find_nearby_cdx_sites,
    haversine_m,
    infer_plmns_from_osm_tags,
    infer_uk_lte_band,
    jv_relationship,
    normalize_uk_plmn,
    normalize_uk_postcode,
    parse_cdx_sites,
    parse_lat_lon,
    refine_voa_candidates_with_o2_csr,
    resolve_location,
)
from cellmapping_tools.o2_lookup import LookupResult, ParsedCell


class TestGeoAndIdentifiers(unittest.TestCase):
    """Tests for geometry, postcode, operator, JV, and EARFCN helpers."""

    def test_distance_bearing_and_cardinal(self) -> None:
        self.assertAlmostEqual(haversine_m(51.5, -0.1, 51.5, -0.1), 0.0, places=3)
        north_m = haversine_m(51.500, -0.100, 51.501, -0.100)
        self.assertGreater(north_m, 100.0)
        self.assertLess(north_m, 120.0)

        self.assertAlmostEqual(bearing_deg(51.5, -0.1, 51.6, -0.1), 0.0, delta=0.5)
        self.assertAlmostEqual(bearing_deg(51.5, -0.1, 51.5, 0.0), 90.0, delta=0.5)
        self.assertEqual(cardinal_direction(0.0), "N")
        self.assertEqual(cardinal_direction(46.0), "NE")
        self.assertEqual(cardinal_direction(90.0), "E")
        self.assertEqual(cardinal_direction(225.0), "SW")
        self.assertEqual(cardinal_direction(359.0), "N")

    def test_parse_lat_lon_and_postcode(self) -> None:
        self.assertEqual(parse_lat_lon("51.50686, -0.126709"), (51.50686, -0.126709))
        self.assertIsNone(parse_lat_lon("SW1A 1AA"))
        with self.assertRaises(ValueError):
            parse_lat_lon("95.0, -0.1")
        with self.assertRaises(ValueError):
            parse_lat_lon("51.5, 190.0")

        self.assertEqual(normalize_uk_postcode("sw1a  1aa"), "SW1A1AA")
        with self.assertRaises(ValueError):
            normalize_uk_postcode("NOT-A-PC")

    def test_plmn_jv_and_lte_band_inference(self) -> None:
        self.assertEqual(normalize_uk_plmn("o2"), "23410")
        self.assertEqual(normalize_uk_plmn("vf"), "23415")
        self.assertEqual(normalize_uk_plmn("3"), "23420")
        self.assertEqual(normalize_uk_plmn("EE"), "23430")
        with self.assertRaises(ValueError):
            normalize_uk_plmn("99999")

        self.assertEqual(jv_relationship("23410", "23415"), "Cornerstone / Beacon")
        self.assertEqual(jv_relationship("23415", "23410"), "Cornerstone / Beacon")
        self.assertEqual(jv_relationship("23420", "23430"), "MBNL")
        self.assertEqual(jv_relationship("23420", "23433"), "MBNL")
        self.assertEqual(jv_relationship("23415", "23420"), "VodafoneThree MOCN")
        self.assertIsNone(jv_relationship("23410", "23430"))
        self.assertIsNone(jv_relationship("23415", "23415"))

        self.assertEqual(infer_uk_lte_band(100), 1)
        self.assertEqual(infer_uk_lte_band(1617), 3)
        self.assertEqual(infer_uk_lte_band(3100), 7)
        self.assertEqual(infer_uk_lte_band(3600), 8)
        self.assertEqual(infer_uk_lte_band(6400), 20)
        self.assertEqual(infer_uk_lte_band(9400), 28)
        self.assertEqual(infer_uk_lte_band(10000), 32)
        self.assertEqual(infer_uk_lte_band(37900), 38)
        self.assertEqual(infer_uk_lte_band(39000), 40)
        self.assertIsNone(infer_uk_lte_band(999999))


class TestLocationResolution(unittest.TestCase):
    """Tests for Postcodes.io lookup and coordinate resolution."""

    def test_resolve_postcode_and_coords(self) -> None:
        seen_urls: list[str] = []

        def fake_fetch(url: str) -> dict[str, Any]:
            seen_urls.append(url)
            return {
                "status": 200,
                "result": {
                    "postcode": "SW1A 1AA",
                    "latitude": 51.501009,
                    "longitude": -0.141588,
                    "admin_district": "Westminster",
                    "country": "England",
                },
            }

        client = PostcodesIoClient(fetch_fn=fake_fetch)
        resolved = resolve_location("sw1a 1aa", postcodes_client=client)
        self.assertEqual(resolved.postcode, "SW1A 1AA")
        self.assertAlmostEqual(resolved.lat, 51.501009, places=6)
        self.assertEqual(resolved.admin_district, "Westminster")
        self.assertTrue(seen_urls[0].endswith("/SW1A1AA"))

        direct = resolve_location("51.50686,-0.126709", postcodes_client=client)
        self.assertAlmostEqual(direct.lat, 51.50686, places=6)
        self.assertIsNone(direct.postcode)
        self.assertEqual(len(seen_urls), 1)


class TestCdxParsingAndMatching(unittest.TestCase):
    """Tests for parsing multi-network `.cdx` files and JV co-location matching."""

    def test_parse_and_find_nearby_with_jv_annotations(self) -> None:
        sample = "\n".join(
            [
                "celldex 1",
                "net 23410 gnb=22",
                "net 23415 gnb=22",
                "net 23420 gnb=22",
                "net 23430 gnb=22",
                'site 23410 51.50686 -0.126709 "Trafalgar O2"',
                "  lte 542131/110 tac=100 ch=6400 az=120",
                "  lte 542131/111 deleted tac=100 ch=6400",
                'site 23415 51.50690 -0.12675 "Cornerstone VF"',
                "  lte 12345/1 tac=200 band=3,20 ch=1617",
                'site 23420 51.50710 -0.12700 "Three Site"',
                "  lte 22222/1 tac=300 ch=1617",
                'site 23430 51.50720 -0.12710 "EE Site"',
                "  lte 33333/1 tac=400 ch=1617",
                "site 23410 - -",
                "  lte 99999/1 tac=100 ch=6400",
            ]
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "sample.cdx"
            path.write_text(sample, encoding="utf-8")
            sites = parse_cdx_sites(path)

        self.assertEqual(len(sites), 5)
        self.assertEqual(len(sites[0].cells), 1)
        self.assertEqual(sites[0].cells[0].bands, (20,))

        matches = find_nearby_cdx_sites(
            sites,
            lat=51.50686,
            lon=-0.126709,
            radius_m=200.0,
            target_plmn="23415",
            exclude_line_no=sites[1].line_no,
        )
        self.assertEqual(len(matches), 3)
        by_plmn = {m.site.plmn: m for m in matches}
        self.assertEqual(by_plmn["23410"].jv_partner, "Cornerstone / Beacon")
        self.assertEqual(by_plmn["23420"].jv_partner, "VodafoneThree MOCN")
        self.assertIsNone(by_plmn["23430"].jv_partner)
        self.assertLessEqual(matches[0].distance_m, matches[1].distance_m)


class TestOverpassClientAndTags(unittest.TestCase):
    """Tests for OSM tag inference, Overpass parsing, deduplication, and filtering."""

    def test_infer_plmns_respects_word_boundaries(self) -> None:
        self.assertEqual(infer_plmns_from_osm_tags({"name": "Green Street Mast"}), ())
        self.assertEqual(infer_plmns_from_osm_tags({"operator": "Cornerstone"}), ("23410", "23415"))
        self.assertEqual(infer_plmns_from_osm_tags({"operator": "MBNL"}), ("23420", "23430"))
        self.assertEqual(infer_plmns_from_osm_tags({"operator": "Vodafone Ltd"}), ("23415",))
        self.assertEqual(infer_plmns_from_osm_tags({"operator": "EE"}), ("23430",))
        self.assertEqual(infer_plmns_from_osm_tags({"name": "MM02 (SITE9086)"}), ("23410",))
        self.assertEqual(infer_plmns_from_osm_tags({"name": "CELLNET SITE"}), ("23410",))

    def test_voa_client_filters_distance_and_operator(self) -> None:
        def fake_fetch(url: str) -> dict[str, Any]:
            self.assertIn("ne_lat=", url)
            return {
                "data": [
                    {
                        "id": 1,
                        "uarn": "100",
                        "property identifier": "O2 SITE (21238), BUCKINGHAM GATE, LONDON",
                        "business name": "O2",
                        "postcode": "SW1E 6BS",
                        "lat": "51.500176",
                        "lng": "-0.140991",
                    },
                    {
                        "id": 2,
                        "uarn": "200",
                        "property identifier": "ORANGE SITE (GLN7466), PALACE STREET, LONDON",
                        "business name": "EVERYTHING EVERYWHERE",
                        "postcode": "SW1E 5HN",
                        "lat": "51.498263",
                        "lng": "-0.140062",
                    },
                    {
                        "id": 3,
                        "uarn": "300",
                        "property identifier": "FAR MAST",
                        "business name": "O2",
                        "postcode": "SW1A 9ZZ",
                        "lat": "51.550000",
                        "lng": "-0.141000",
                    },
                ]
            }

        client = VoaMastClient(fetch_fn=fake_fetch)
        all_hits = client.search_around(51.501009, -0.141588, radius_m=1000.0)
        self.assertEqual([c.voa_id for c in all_hits], [1, 2])
        self.assertEqual(all_hits[0].inferred_plmns, ("23410",))

        o2_only = client.search_around(
            51.501009, -0.141588, radius_m=1000.0, plmn="23410", include_untagged=False
        )
        self.assertEqual([c.voa_id for c in o2_only], [1])

    def test_extract_voa_o2_csr(self) -> None:
        self.assertEqual(extract_voa_o2_csr("O2 SITE (21238), BUCKINGHAM GATE"), "021238")
        self.assertEqual(extract_voa_o2_csr("MM02 (SITE9086) ROOF"), "009086")
        self.assertEqual(extract_voa_o2_csr("CORNERSTONE (CSR 4870)"), "004870")
        self.assertEqual(extract_voa_o2_csr("O2 (5929), LONDON"), "005929")
        self.assertIsNone(extract_voa_o2_csr("ORANGE SITE (GLN7466)"))
        self.assertIsNone(extract_voa_o2_csr("SITE AT 41-54 ROAD"))
        self.assertIsNone(extract_voa_o2_csr("O2 SITE (0000)"))

    def test_refine_voa_candidates_with_o2_csr_and_guards(self) -> None:
        queried: list[str] = []

        class FakeO2Client:
            def lookup_cell(self, parsed: ParsedCell) -> LookupResult:
                queried.append(parsed.hex_query)
                if parsed.hex_query == "021238":
                    return LookupResult(
                        spec=parsed.spec,
                        rat=parsed.rat,
                        full_id=parsed.full_id,
                        hex_query=parsed.hex_query,
                        found=True,
                        lat=51.500500,
                        lon=-0.141200,
                        csr_id="021238",
                    )
                if parsed.hex_query == "005929":
                    # Far-away false positive (>1500 m) must be rejected.
                    return LookupResult(
                        spec=parsed.spec,
                        rat=parsed.rat,
                        full_id=parsed.full_id,
                        hex_query=parsed.hex_query,
                        found=True,
                        lat=52.000000,
                        lon=-1.000000,
                        csr_id="005929",
                    )
                raise TimeoutError("simulated timeout")

        cands = [
            VoaMastCandidate(
                voa_id=1,
                uarn="1",
                property_identifier="O2 SITE (21238), BUCKINGHAM GATE",
                business_name="O2",
                postcode="SW1E 6BS",
                lat=51.500176,
                lon=-0.140991,
                distance_m=101.0,
                bearing_deg=140.0,
                cardinal="SE",
                inferred_plmns=("23410",),
                google_maps_url="https://maps.example/1",
                street_view_url="https://sv.example/1",
            ),
            VoaMastCandidate(
                voa_id=2,
                uarn="2",
                property_identifier="O2 (5929), FAR FALSE POSITIVE",
                business_name="O2",
                postcode="SW1E 6JP",
                lat=51.499741,
                lon=-0.142095,
                distance_m=146.0,
                bearing_deg=190.0,
                cardinal="S",
                inferred_plmns=("23410",),
                google_maps_url="https://maps.example/2",
                street_view_url="https://sv.example/2",
            ),
            VoaMastCandidate(
                voa_id=3,
                uarn="3",
                property_identifier="VODAFONE SITE (12345), PALACE ST",
                business_name="VODAFONE",
                postcode="SW1E 5HN",
                lat=51.498263,
                lon=-0.140062,
                distance_m=320.0,
                bearing_deg=170.0,
                cardinal="S",
                inferred_plmns=("23415",),
                google_maps_url="https://maps.example/3",
                street_view_url="https://sv.example/3",
            ),
            VoaMastCandidate(
                voa_id=4,
                uarn="4",
                property_identifier="O2 SITE (9999), TIMEOUT TEST",
                business_name="O2",
                postcode="SW1E 6PR",
                lat=51.498840,
                lon=-0.139295,
                distance_m=288.0,
                bearing_deg=150.0,
                cardinal="SE",
                inferred_plmns=("23410",),
                google_maps_url="https://maps.example/4",
                street_view_url="https://sv.example/4",
            ),
        ]

        refined = refine_voa_candidates_with_o2_csr(
            cands,
            origin_lat=51.501009,
            origin_lon=-0.141588,
            o2_client=FakeO2Client(),
            max_shift_m=1500.0,
            delay_s=0.0,
        )
        # Non-O2 Vodafone site must never be queried on O2 SpatialBuzz.
        self.assertEqual(queried, ["021238", "005929", "009999"])
        by_id = {c.voa_id: c for c in refined}
        self.assertEqual(by_id[1].coord_precision, "exact_o2_csr")
        self.assertEqual(by_id[1].refined_csr_id, "021238")
        self.assertAlmostEqual(by_id[1].lat, 51.500500, places=6)
        self.assertIn("51.5005", by_id[1].street_view_url)
        self.assertEqual(by_id[2].coord_precision, "approx_voa")
        self.assertEqual(by_id[3].coord_precision, "approx_voa")
        self.assertEqual(by_id[4].coord_precision, "approx_voa")

        # Verify honest precision labels and Street View URLs appear in text report.
        resolved = resolve_location("51.501009,-0.141588")
        buf = io.StringIO()
        with redirect_stdout(buf):
            _print_single_location_report(
                resolved=resolved,
                radius_m=1000.0,
                plmn=None,
                cdx_provided=False,
                cdx_matches=[],
                voa_candidates=refined,
                voa_skipped=False,
                osm_candidates=[],
                osm_skipped=True,
                links=build_verification_links(resolved.lat, resolved.lon),
            )
        text = buf.getvalue()
        self.assertIn("exact (O2 CSR 021238)", text)
        self.assertIn("~approx (VOA postcode/road)", text)
        self.assertIn("Street View:", text)

    def test_overpass_dedup_way_center_and_filtering(self) -> None:
        def fake_fetch(query: str) -> dict[str, Any]:
            self.assertIn("out center tags;", query)
            return {
                "elements": [
                    {
                        "type": "node",
                        "id": 101,
                        "lat": 51.50690,
                        "lon": -0.12670,
                        "tags": {"operator": "Vodafone", "ref": "VF123", "man_made": "mast"},
                    },
                    {
                        "type": "node",
                        "id": 101,
                        "lat": 51.50690,
                        "lon": -0.12670,
                        "tags": {"operator": "Vodafone", "ref": "VF123", "man_made": "mast"},
                    },
                    {
                        "type": "way",
                        "id": 202,
                        "center": {"lat": 51.50700, "lon": -0.12680},
                        "tags": {"operator": "EE", "tower:type": "communication"},
                    },
                    {
                        "type": "node",
                        "id": 303,
                        "lat": 51.50710,
                        "lon": -0.12690,
                        "tags": {"man_made": "mast", "tower:type": "communication"},
                    },
                ]
            }

        client = OverpassMastClient(fetch_fn=fake_fetch)
        all_hits = client.search_around(51.50686, -0.126709, radius_m=500.0)
        self.assertEqual([c.osm_id for c in all_hits], [101, 202, 303])

        vf_with_untagged = client.search_around(
            51.50686, -0.126709, radius_m=500.0, plmn="23415", include_untagged=True
        )
        self.assertEqual([c.osm_id for c in vf_with_untagged], [101, 303])

        vf_strict = client.search_around(
            51.50686, -0.126709, radius_m=500.0, plmn="23415", include_untagged=False
        )
        self.assertEqual([c.osm_id for c in vf_strict], [101])


class TestVerificationLinksAndCli(unittest.TestCase):
    """Tests for deep-link generation and `cellmapping-tools masts` CLI."""

    def test_build_verification_links(self) -> None:
        links = build_verification_links(51.50686, -0.126709, plmn="23415", rat="NR")
        self.assertIn("MCC=234", links["cellmapper"])
        self.assertIn("MNC=15", links["cellmapper"])
        self.assertIn("type=NR", links["cellmapper"])
        self.assertIn("openstreetmap.org", links["openstreetmap"])
        self.assertIn("google.com/maps", links["google_maps"])
        self.assertIn("map_action=pano", links["street_view"])
        self.assertEqual(links["bidb"], "https://bidb.uk/")
        self.assertIn("ofcom.org.uk", links["ofcom_map"])

        # Without a PLMN, emits all four per-operator CellMapper deep links.
        multi = build_verification_links(51.50686, -0.126709)
        self.assertNotIn("cellmapper", multi)
        self.assertIn("MNC=30", multi["cellmapper_ee"])
        self.assertIn("MNC=10", multi["cellmapper_o2"])
        self.assertIn("MNC=20", multi["cellmapper_three"])
        self.assertIn("MNC=15", multi["cellmapper_vodafone"])

    def test_cli_masts_coords_no_osm_text_and_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["masts", "51.50686,-0.126709", "--plmn", "vf", "--no-osm", "--no-voa"])
        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertIn("Vodafone (23415)", out)
        self.assertIn("cellmapper", out)
        self.assertNotIn("Nearby confirmed CellDex sites", out)

        jbuf = io.StringIO()
        with redirect_stdout(jbuf):
            code = cli.main(
                ["masts", "51.50686,-0.126709", "--plmn", "vf", "--no-osm", "--no-voa", "--json"]
            )
        self.assertEqual(code, 0)
        payload = json.loads(jbuf.getvalue())
        self.assertEqual(payload["plmn"], "23415")
        self.assertEqual(payload["osm_candidates"], [])
        self.assertEqual(payload["voa_candidates"], [])

    def test_cli_masts_requires_location_or_batch_flags(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            code = cli.main(["masts"])
        self.assertEqual(code, 2)

    def test_cli_masts_batch_jv_suggestions(self) -> None:
        sample = "\n".join(
            [
                "celldex 1",
                "net 23410 gnb=22",
                "net 23415 gnb=22",
                'site 23410 51.50686 -0.126709 "O2 Mast"',
                "  lte 542131/110 tac=100 ch=6400",
                'site 23415 51.50690 -0.12675 "VF Mast"',
                "  lte 12345/1 tac=200 ch=1617",
            ]
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            cdx = Path(tmpdir) / "sites.cdx"
            cdx.write_text(sample, encoding="utf-8")
            jbuf = io.StringIO()
            with redirect_stdout(jbuf):
                code = cli.main(
                    [
                        "masts",
                        "--cdx",
                        str(cdx),
                        "--suggest-for-plmn",
                        "23415",
                        "--radius-m",
                        "200",
                        "--json",
                    ]
                )
        self.assertEqual(code, 0)
        rows = json.loads(jbuf.getvalue())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["jv_matches"][0]["jv_partner"], "Cornerstone / Beacon")


if __name__ == "__main__":
    unittest.main()
