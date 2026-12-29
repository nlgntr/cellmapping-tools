"""Unit tests for the Ofcom + CellDex coverage accuracy companion."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from cellmapping_tools import cli
from cellmapping_tools.coverage import (
    CoverageReport,
    OfcomCoverageClient,
    OfcomOperatorCoverage,
    ProviderCoverageAssessment,
    _print_coverage_report,
    analyze_cdx_coverage,
    build_neighbourhood_summary,
    evaluate_provider_flags,
    parse_ofcom_response,
    rank_providers,
)
from cellmapping_tools.masts import VoaMastCandidate, parse_cdx_sites, resolve_location
from cellmapping_tools.uk_live_coverage import LiveOperatorCoverage


class TestParseOfcomResponse(unittest.TestCase):
    """Tests for parsing all three supported Ofcom JSON response schemas."""

    def test_parses_mym_schema_and_filters_uprn(self) -> None:
        payload = {
            "availability": [
                {"uprn": "1001", "mc_EE": 4, "mc_O2": 3, "mc_TH": 1, "mc_VO": 4},
                {"uprn": "1002", "mc_EE": 2, "mc_O2": 3, "mc_TH": 1, "mc_VO": 2},
            ]
        }
        agg = parse_ofcom_response(payload)
        self.assertEqual(agg["EE"].schema, "mym")
        self.assertEqual(agg["EE"].score_min, 2)
        self.assertEqual(agg["EE"].score_max, 4)
        self.assertEqual(agg["EE"].score_median, 3.0)
        self.assertEqual(agg["Three"].label, "Variable outdoor")
        self.assertEqual(agg["O2"].uprn_count, 2)

        single = parse_ofcom_response(payload, uprn="1001")
        self.assertEqual(single["EE"].score_median, 4.0)
        self.assertEqual(single["EE"].uprn_count, 1)
        self.assertEqual(single["Vodafone"].score_median, 4.0)

    def test_parses_structured_operator_schema(self) -> None:
        payload = {
            "postcode": "SW1A 1AA",
            "availability": [
                {
                    "operator": "EE",
                    "voice": {"indoor": 4, "outdoor": 4},
                    "data": {"indoor": 4, "outdoor": 4, "data4g": 4, "data5g": 3},
                },
                {
                    "operator": "Three",
                    "voice": {"indoor": 3, "outdoor": 4},
                    "data": {"indoor": 0, "outdoor": 3, "data4g": 3, "data5g": 0},
                },
            ],
        }
        parsed = parse_ofcom_response(payload)
        self.assertEqual(parsed["EE"].schema, "structured")
        self.assertEqual(parsed["EE"].data_5g, 3)
        self.assertEqual(parsed["EE"].label, "Likely")
        self.assertEqual(parsed["Three"].data_indoor, 0)
        self.assertEqual(parsed["Three"].data_outdoor, 3)

    def test_parses_flat_legacy_keys(self) -> None:
        payload = {
            "availability": [
                {
                    "uprn": "1001",
                    "eeVoiceIndoor": 4,
                    "eeDataOutdoor": 4,
                    "o2DataIndoor": 3,
                    "h3DataOutdoor": 3,
                    "vfDataOutdoor": 0,
                }
            ]
        }
        parsed = parse_ofcom_response(payload)
        self.assertEqual(parsed["EE"].schema, "legacy_flat")
        self.assertEqual(parsed["EE"].voice_indoor, 4)
        self.assertEqual(parsed["EE"].data_outdoor, 4)
        self.assertEqual(parsed["O2"].data_indoor, 3)
        self.assertEqual(parsed["Three"].data_outdoor, 3)
        self.assertEqual(parsed["Vodafone"].data_outdoor, 0)


class TestOfcomClient(unittest.TestCase):
    """Tests for header injection and helpful HTTP 401/404 errors."""

    def test_sends_subscription_key_header(self) -> None:
        seen: dict[str, Any] = {}

        def fake_fetch(url: str, headers: dict[str, str]) -> dict[str, Any]:
            seen["url"] = url
            seen["headers"] = headers
            return {"availability": []}

        client = OfcomCoverageClient(api_key="SECRET123", fetch_fn=fake_fetch)
        client.lookup_postcode("sw1a 1aa")
        self.assertTrue(seen["url"].endswith("/SW1A1AA"))
        self.assertEqual(seen["headers"]["Ocp-Apim-Subscription-Key"], "SECRET123")

    def test_http_401_and_404_messages(self) -> None:
        def raise_401(url: str, headers: dict[str, str]) -> dict[str, Any]:
            raise urllib.error.HTTPError(url, 401, "Unauthorized", None, None)  # type: ignore[arg-type]

        def raise_404(url: str, headers: dict[str, str]) -> dict[str, Any]:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)  # type: ignore[arg-type]

        with self.assertRaises(RuntimeError) as ctx_401:
            OfcomCoverageClient(api_key="BAD", fetch_fn=raise_401).lookup_postcode("SW1A 1AA")
        self.assertIn("401", str(ctx_401.exception))

        with self.assertRaises(RuntimeError) as ctx_404:
            OfcomCoverageClient(api_key="KEY", fetch_fn=raise_404).lookup_postcode("SW1A 1AA")
        self.assertIn("30 November 2026", str(ctx_404.exception))
        self.assertIn("--ofcom-url", str(ctx_404.exception))


class TestInfraAnalysisAndFlags(unittest.TestCase):
    """Tests for local CellDex band aggregation and discrepancy flagging."""

    def test_analyze_cdx_groups_ee_and_detects_bands(self) -> None:
        sample = "\n".join(
            [
                "celldex 1",
                "net 23430 gnb=22",
                "net 23433 gnb=22",
                "net 23410 gnb=22",
                "net 23415 gnb=22",
                "net 23420 gnb=22",
                'site 23430 51.5070 -0.1270 "EE Main"',
                "  lte 1001/1 ch=1617",
                'site 23433 51.5080 -0.1280 "EE Legacy"',
                "  nr 500/1 band=78",
                'site 23410 51.5075 -0.1275 "O2 Low"',
                "  lte 542131/110 ch=6400",
                'site 23415 51.5500 -0.1270 "VF Far"',
                "  lte 2002/1 band=3,20",
            ]
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "cov.cdx"
            path.write_text(sample, encoding="utf-8")
            sites = parse_cdx_sites(path)

        infra = analyze_cdx_coverage(sites, lat=51.50686, lon=-0.126709, radius_m=1000.0)
        self.assertEqual(infra["EE"].sites_within_radius, 2)
        self.assertTrue(infra["EE"].has_5g)
        self.assertTrue(infra["EE"].has_mid_high_band)
        self.assertEqual(infra["EE"].lte_bands, (3,))
        self.assertEqual(infra["EE"].nr_bands, (78,))

        self.assertEqual(infra["O2"].sites_within_radius, 1)
        self.assertFalse(infra["O2"].has_5g)
        self.assertFalse(infra["O2"].has_mid_high_band)
        self.assertEqual(infra["O2"].lte_bands, (20,))

        self.assertEqual(infra["Vodafone"].sites_within_radius, 0)
        self.assertGreater(infra["Vodafone"].nearest_distance_m or 0.0, 4000.0)
        self.assertEqual(infra["Three"].sites_within_radius, 0)
        self.assertIsNone(infra["Three"].nearest_distance_m)

        vf_flags = evaluate_provider_flags(
            OfcomOperatorCoverage(operator="Vodafone", schema="mym", score_median=4.0),
            infra["Vodafone"],
        )
        self.assertTrue(any(">2.5 km" in f for f in vf_flags))
        self.assertTrue(any("No mapped masts" in f for f in vf_flags))

        o2_flags = evaluate_provider_flags(
            OfcomOperatorCoverage(operator="O2", schema="mym", score_median=3.0),
            infra["O2"],
        )
        self.assertTrue(any("Only low-band LTE" in f for f in o2_flags))

        three_flags = evaluate_provider_flags(
            OfcomOperatorCoverage(operator="Three", schema="mym", score_median=1.0),
            infra["Three"],
        )
        self.assertTrue(any("not-spot" in f for f in three_flags))


class TestCoverageCli(unittest.TestCase):
    """Smoke tests for `cellmapping-tools coverage` CLI and ranking/summary logic."""

    def test_ranking_and_neighbourhood_summary(self) -> None:
        raw = [
            ProviderCoverageAssessment(
                operator="EE",
                ofcom=None,
                infra=None,
                flags=(),
                live=LiveOperatorCoverage(
                    operator="EE",
                    cov_4g="Good outdoors",
                    cov_5g="Good outdoors",
                    score_4g=2,
                    score_5g=2,
                    band_details=("5G: no n78 (3.4 GHz), n1 (2100 MHz) outdoors",),
                ),
            ),
            ProviderCoverageAssessment(
                operator="O2",
                ofcom=None,
                infra=None,
                flags=(),
                live=LiveOperatorCoverage(
                    operator="O2",
                    cov_4g="Good indoors & outdoors",
                    cov_5g="Good outdoors",
                    score_4g=3,
                    score_5g=2,
                ),
            ),
            ProviderCoverageAssessment(
                operator="Vodafone",
                ofcom=None,
                infra=None,
                flags=(),
                live=LiveOperatorCoverage(
                    operator="Vodafone",
                    cov_4g="Good indoors & outdoors",
                    cov_5g="Good outdoors",
                    score_4g=3,
                    score_5g=2,
                    live_status="Active outage footprint",
                ),
            ),
        ]
        ranked = rank_providers(raw)
        self.assertEqual([p.operator for p in ranked], ["O2", "Vodafone", "EE"])
        self.assertEqual([p.rank for p in ranked], [1, 2, 3])
        summary = build_neighbourhood_summary(ranked)
        self.assertIn("O2", summary)
        self.assertIn("4G outdoors only: EE", summary)
        self.assertIn("No 5G n78 (3.4 GHz): EE", summary)
        self.assertIn("Active alerts: Vodafone", summary)

    def test_print_coverage_report_labels_voa_precision_and_street_view(self) -> None:
        resolved = resolve_location("51.501009,-0.141588")
        report = CoverageReport(
            location=resolved,
            radius_m=3000.0,
            ofcom_source=None,
            providers=(),
            osm_masts=(),
            voa_masts=(
                VoaMastCandidate(
                    voa_id=1,
                    uarn="1",
                    property_identifier="O2 SITE (21238), BUCKINGHAM GATE",
                    business_name="O2",
                    postcode="SW1E 6BS",
                    lat=51.500500,
                    lon=-0.141200,
                    distance_m=63.0,
                    bearing_deg=155.0,
                    cardinal="SSE",
                    inferred_plmns=("23410",),
                    google_maps_url="https://www.google.com/maps/search/?api=1&query=51.5005,-0.1412",
                    street_view_url="https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=51.5005,-0.1412",
                    coord_precision="exact_o2_csr",
                    refined_csr_id="021238",
                ),
                VoaMastCandidate(
                    voa_id=2,
                    uarn="2",
                    property_identifier="ORANGE SITE (GLN7466), PALACE STREET",
                    business_name="EVERYTHING EVERYWHERE",
                    postcode="SW1E 5HN",
                    lat=51.498263,
                    lon=-0.140062,
                    distance_m=323.0,
                    bearing_deg=160.0,
                    cardinal="S",
                    inferred_plmns=("23430",),
                    google_maps_url="https://www.google.com/maps/search/?api=1&query=51.498263,-0.140062",
                    street_view_url="https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=51.498263,-0.140062",
                ),
            ),
            links={},
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            _print_coverage_report(
                report,
                show_live=False,
                show_ofcom=False,
                show_cdx=False,
                show_masts=True,
            )
        text = buf.getvalue()
        self.assertIn("exact (O2 CSR 021238)", text)
        self.assertIn("~approx (VOA postcode/road)", text)
        self.assertIn("~323 m S", text)
        self.assertIn("Street View:", text)

    def test_cli_coverage_offline_ofcom_json_and_cdx(self) -> None:
        cdx_text = "\n".join(
            [
                "celldex 1",
                "net 23410 gnb=22",
                'site 23410 51.5069 -0.1268 "O2 Local"',
                "  lte 542131/110 ch=6400",
            ]
        )
        ofcom_payload = {
            "availability": [
                {"uprn": "1001", "mc_EE": 4, "mc_O2": 3, "mc_TH": 1, "mc_VO": 4}
            ]
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            cdx_path = Path(tmpdir) / "test.cdx"
            ofcom_path = Path(tmpdir) / "ofcom.json"
            cdx_path.write_text(cdx_text, encoding="utf-8")
            ofcom_path.write_text(json.dumps(ofcom_payload), encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli.main(
                    [
                        "coverage",
                        "51.50686,-0.126709",
                        "--cdx",
                        str(cdx_path),
                        "--ofcom-json",
                        str(ofcom_path),
                        "--no-live",
                        "--no-masts",
                    ]
                )
            self.assertEqual(code, 0)
            text = buf.getvalue()
            self.assertIn("EE", text)
            self.assertIn("O2", text)
            self.assertIn("Only low-band LTE", text)
            self.assertIn("cellmapper_ee", text)

            jbuf = io.StringIO()
            with redirect_stdout(jbuf):
                code = cli.main(
                    [
                        "coverage",
                        "51.50686,-0.126709",
                        "--cdx",
                        str(cdx_path),
                        "--ofcom-json",
                        str(ofcom_path),
                        "--no-live",
                        "--no-masts",
                        "--json",
                    ]
                )
            self.assertEqual(code, 0)
            report = json.loads(jbuf.getvalue())
            self.assertEqual(len(report["providers"]), 4)
            self.assertTrue(report["ofcom_source"].startswith("file:"))


if __name__ == "__main__":
    unittest.main()
