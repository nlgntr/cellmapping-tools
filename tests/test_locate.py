"""Unit tests for clean-room RF/TA mast localization (`cellmapping_tools.locate`).

All fixtures use generic Westminster coordinates (`51.50686, -0.126709`).
"""

from __future__ import annotations

import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from cellmapping_tools import cli
from cellmapping_tools.azimuths import MeasurementSample, haversine_m
from cellmapping_tools.locate import (
    estimate_node_location,
    locate_nodes_from_logs,
)
from cellmapping_tools.masts import OverpassMastClient, VoaMastClient

MAST_LAT = 51.50686
MAST_LON = -0.126709


def _offset_point(lat: float, lon: float, bearing_deg: float, distance_m: float) -> tuple[float, float]:
    """Project a WGS84 point `distance_m` along `bearing_deg` from `(lat, lon)`."""
    r = 6_371_000.0
    ang = distance_m / r
    brg = math.radians(bearing_deg)
    phi1 = math.radians(lat)
    lam1 = math.radians(lon)
    phi2 = math.asin(math.sin(phi1) * math.cos(ang) + math.cos(phi1) * math.sin(ang) * math.cos(brg))
    lam2 = lam1 + math.atan2(
        math.sin(brg) * math.sin(ang) * math.cos(phi1),
        math.cos(ang) - math.sin(phi1) * math.sin(phi2),
    )
    return (math.degrees(phi2), math.degrees(lam2))


class TestLocateEstimators(unittest.TestCase):
    def test_ta_plus_rsrp_converges_near_true_mast(self) -> None:
        samples: list[tuple[MeasurementSample, str]] = []
        # 12 points around a ring with realistic +150 m LTE TA bias.
        for idx in range(12):
            brg = idx * 30.0
            dist_m = 250.0 + (idx % 3) * 120.0
            lat, lon = _offset_point(MAST_LAT, MAST_LON, brg, dist_m)
            ta = int(round((dist_m + 150.0) / 78.12 - 0.5))
            rsrp = -72.0 - dist_m / 25.0
            sec = str(110 + (idx % 3) * 10)
            samples.append(
                (
                    MeasurementSample(
                        plmn="23430",
                        rat="lte",
                        node_id=10001,
                        cell_id=int(sec),
                        full_id=None,
                        lat=lat,
                        lon=lon,
                        rsrp_dbm=rsrp,
                        accuracy_m=6.0,
                        ta=ta,
                    ),
                    sec,
                )
            )

        est = estimate_node_location("23430", "lte", "10001", samples, ta_bias_m=150.0)
        self.assertIsNotNone(est)
        assert est is not None
        self.assertEqual(est.method, "ta+rsrp")
        self.assertEqual(est.confidence, "very_high")
        self.assertEqual(est.active_sectors, 3)
        self.assertGreater(est.track_aspect, 0.8)
        self.assertEqual(est.ta_points, 12)
        err_m = haversine_m(MAST_LAT, MAST_LON, est.est_lat, est.est_lon)
        self.assertLess(err_m, 40.0)

    def test_nr_multi_sector_rsrp_estimator_and_confidence(self) -> None:
        samples: list[tuple[MeasurementSample, str]] = []
        for idx in range(16):
            brg = 20.0 + idx * 12.0
            dist_m = 80.0 + (idx % 4) * 50.0
            lat, lon = _offset_point(MAST_LAT, MAST_LON, brg, dist_m)
            sec = "10" if idx < 8 else "11"
            samples.append(
                (
                    MeasurementSample(
                        plmn="23430",
                        rat="nr",
                        node_id=500001,
                        cell_id=int(sec),
                        full_id=None,
                        lat=lat,
                        lon=lon,
                        rsrp_dbm=-75.0 - (idx % 4) * 4.0,
                        accuracy_m=5.0,
                    ),
                    sec,
                )
            )

        est = estimate_node_location("23430", "nr", "500001", samples, min_points=10, min_sectors=2)
        self.assertIsNotNone(est)
        assert est is not None
        self.assertEqual(est.method, "rsrp")
        # RSRP-only without TA or a corroborated physical candidate honestly caps at "medium".
        self.assertEqual(est.confidence, "medium")
        self.assertEqual(len(est.sectors), 2)
        self.assertEqual(est.active_sectors, 2)

        # Rejected when min_sectors exceeds available sectors
        self.assertIsNone(
            estimate_node_location("23430", "nr", "500001", samples, min_sectors=3)
        )

    def test_candidate_corroboration_boost_and_min_confidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # NR node (RSRP-only, medium base) with 2 active sectors & 16 pts -> boosted to high by VOA match.
            nr_csv = root / "craxiom-nr-20270101.csv"
            nr_rows = [
                "deviceTime,latitude,longitude,accuracy,mcc,mnc,tac,nci,narfcn,pci,ssRsrp,servingCell,plmn,connectionStatus"
            ]
            for idx in range(16):
                lat, lon = _offset_point(MAST_LAT, MAST_LON, 10.0 + idx * 12.0, 120.0 + (idx % 4) * 50.0)
                sec = 10 if idx < 8 else 11
                nci = (555555 << 14) | sec
                nr_rows.append(
                    f"2027-01-01T12:00:{idx:02d}Z,{lat:.6f},{lon:.6f},5,234,30,146011,{nci},646080,100,-78,true,234-30,PRIMARY_SERVING"
                )
            nr_csv.write_text("\n".join(nr_rows) + "\n", encoding="utf-8")

            # Uncorroborated LTE node (1 sector, TA>=8 -> high base, no candidates -> stays high).
            lte_csv = root / "craxiom-lte-20270101.csv"
            lte_rows = [
                "deviceTime,latitude,longitude,accuracy,mcc,mnc,tac,eci,earfcn,pci,rsrp,ta,servingCell,plmn,connectionStatus"
            ]
            for idx in range(10):
                lat, lon = _offset_point(MAST_LAT + 0.02, MAST_LON, 45.0, 200.0 + idx * 30.0)
                eci = (33333 << 8) | 110
                lte_rows.append(
                    f"2027-01-01T12:01:{idx:02d}Z,{lat:.6f},{lon:.6f},5,234,30,11471,{eci},1617,1,-85,5,true,234-30,PRIMARY_SERVING"
                )
            lte_csv.write_text("\n".join(lte_rows) + "\n", encoding="utf-8")

            # Weak 1-sector straight-road LTE TA pass (-114 dBm) with nearby VOA must stay "low".
            weak_csv = root / "craxiom-lte-weak-20270101.csv"
            weak_rows = [
                "deviceTime,latitude,longitude,accuracy,mcc,mnc,tac,eci,earfcn,pci,rsrp,ta,servingCell,plmn,connectionStatus"
            ]
            for idx in range(8):
                lat, lon = _offset_point(MAST_LAT, MAST_LON, 45.0, 200.0 + idx * 30.0)
                eci = (44444 << 8) | 2
                weak_rows.append(
                    f"2027-01-01T12:02:{idx:02d}Z,{lat:.6f},{lon:.6f},5,234,30,11471,{eci},1617,1,-114,5,true,234-30,PRIMARY_SERVING"
                )
            weak_csv.write_text("\n".join(weak_rows) + "\n", encoding="utf-8")

            def fake_voa(url: str) -> dict[str, Any]:
                if "51.50" in url and "ne_lat=51.51" in url:
                    return {
                        "data": [
                            {
                                "lat": MAST_LAT,
                                "lng": MAST_LON,
                                "property identifier": "MAST (EE)",
                                "business name": "EE LIMITED",
                                "postcode": "WC2N 5DN",
                            }
                        ]
                    }
                return {"data": []}

            voa = VoaMastClient(fetch_fn=fake_voa, sleep_fn=lambda _s: None)
            rep_all = locate_nodes_from_logs(
                [root],
                plmn_filter="ee",
                include_osm=False,
                voa_client=voa,
                min_confidence="low",
            )
            by_node = {e.node_id: e for e in rep_all.estimates}
            self.assertEqual(by_node["555555"].confidence, "high")  # medium -> high via VOA match
            self.assertEqual(by_node["33333"].confidence, "medium")  # 1-sector straight-line TA
            self.assertEqual(by_node["44444"].confidence, "low")  # weak -114 dBm never promoted

            rep_high = locate_nodes_from_logs(
                [root],
                plmn_filter="ee",
                include_osm=False,
                voa_client=voa,
                min_confidence="high",
            )
            self.assertEqual([e.node_id for e in rep_high.estimates], ["555555"])

            rep_vh = locate_nodes_from_logs(
                [root],
                plmn_filter="ee",
                include_osm=False,
                voa_client=voa,
                min_confidence="very_high",
            )
            self.assertEqual(rep_vh.shown_nodes, 0)


class TestCandidateSnappingAndCli(unittest.TestCase):
    def test_candidate_snapping_ranks_jv_osm_and_voa(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cdx_path = root / "o2.cdx"
            cdx_path.write_text(
                "celldex 1\n"
                "net 23410 gnb=22\n"
                f'site 23410 {MAST_LAT} {MAST_LON} "Trafalgar Square"\n'
                "  lte 542131/110 ch=6400 band=20\n",
                encoding="utf-8",
            )

            log_path = root / "craxiom-lte-20270101.csv"
            rows = [
                "deviceTime,latitude,longitude,accuracy,mcc,mnc,tac,eci,earfcn,pci,rsrp,ta,servingCell,plmn,connectionStatus"
            ]
            # Vodafone node (23415) centered near the confirmed O2 Cornerstone site
            vf_eci_base = 12345 << 8
            for idx in range(10):
                brg = idx * 36.0
                dist_m = 200.0
                lat, lon = _offset_point(MAST_LAT, MAST_LON, brg, dist_m)
                ta = int(round((dist_m + 150.0) / 78.12 - 0.5))
                rows.append(
                    f"2027-01-01T12:00:0{idx}Z,{lat:.6f},{lon:.6f},6,234,15,1000,{vf_eci_base + 110},6300,10,-84,{ta},true,234-15,PRIMARY_SERVING"
                )
            # Already-mapped O2 node to test --include-mapped error reporting
            o2_eci = (542131 << 8) | 110
            for idx in range(8):
                brg = idx * 45.0
                lat, lon = _offset_point(MAST_LAT, MAST_LON, brg, 220.0)
                ta = int(round((220.0 + 150.0) / 78.12 - 0.5))
                rows.append(
                    f"2027-01-01T12:01:0{idx}Z,{lat:.6f},{lon:.6f},6,234,10,14481,{o2_eci},6400,20,-82,{ta},true,234-10,PRIMARY_SERVING"
                )
            log_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

            osm_queries: list[str] = []
            untagged_lat, untagged_lon = _offset_point(MAST_LAT, MAST_LON, 90.0, 20.0)
            vf_osm_lat, vf_osm_lon = _offset_point(MAST_LAT, MAST_LON, 270.0, 40.0)
            voa_lat, voa_lon = _offset_point(MAST_LAT, MAST_LON, 180.0, 15.0)

            def fake_overpass(query: str) -> dict[str, Any]:
                osm_queries.append(query)
                return {
                    "elements": [
                        {"type": "node", "id": 1, "lat": untagged_lat, "lon": untagged_lon, "tags": {"man_made": "mast"}},
                        {"type": "node", "id": 2, "lat": vf_osm_lat, "lon": vf_osm_lon, "tags": {"man_made": "mast", "operator": "Vodafone"}},
                    ]
                }

            def fake_voa(_url: str) -> dict[str, Any]:
                return {
                    "data": [
                        {
                            "lat": voa_lat,
                            "lng": voa_lon,
                            "property identifier": "COMMUNICATION STATION (VF1234), STRAND",
                            "business name": "VODAFONE LTD",
                            "postcode": "WC2N 5DN",
                        }
                    ]
                }

            overpass = OverpassMastClient(fetch_fn=fake_overpass, sleep_fn=lambda _s: None)
            voa = VoaMastClient(fetch_fn=fake_voa, sleep_fn=lambda _s: None)

            report = locate_nodes_from_logs(
                [log_path],
                cdx_paths=[cdx_path],
                plmn_filter="vodafone",
                overpass_client=overpass,
                voa_client=voa,
            )
            self.assertEqual(len(osm_queries), 1)  # Single batched Overpass bbox query
            self.assertEqual(report.shown_nodes, 1)
            est = report.estimates[0]
            self.assertEqual(est.node_id, "12345")
            self.assertEqual(est.confidence, "very_high")
            self.assertEqual(len(est.candidates), 3)
            # Cornerstone O2 JV match (exact) and Vodafone OSM mast (exact) rank ahead of ~approx VOA.
            self.assertEqual(est.candidates[0].source, "cdx_jv")
            self.assertEqual(est.candidates[0].jv_partner, "Cornerstone / Beacon")
            self.assertEqual(est.candidates[1].source, "osm")
            self.assertTrue(est.candidates[1].operator_match)
            self.assertEqual(est.candidates[2].source, "voa")

            # Verify --include-mapped reports calibration error for mapped O2 node
            mapped_report = locate_nodes_from_logs(
                [log_path],
                cdx_paths=[cdx_path],
                plmn_filter="o2",
                include_mapped=True,
                include_osm=False,
                include_voa=False,
            )
            self.assertEqual(mapped_report.shown_nodes, 1)
            err = mapped_report.estimates[0].already_mapped_error_m
            self.assertIsNotNone(err)
            assert err is not None
            self.assertLess(err, 50.0)

    def test_cli_locate_text_and_json_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "craxiom-lte-20270101.csv"
            rows = [
                "deviceTime,latitude,longitude,accuracy,mcc,mnc,tac,eci,earfcn,pci,rsrp,ta,servingCell,plmn,connectionStatus"
            ]
            base_eci = 22222 << 8
            for idx in range(10):
                lat, lon = _offset_point(MAST_LAT, MAST_LON, idx * 36.0, 220.0)
                rows.append(
                    f"2027-01-01T12:00:0{idx}Z,{lat:.6f},{lon:.6f},6,234,30,1000,{base_eci + 10},1617,5,-83,5,true,234-30,PRIMARY_SERVING"
                )
            log_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

            text_buf = io.StringIO()
            with redirect_stdout(text_buf):
                rc = cli.main(["locate", "--logs", str(log_path), "--plmn", "ee", "--no-osm", "--no-voa"])
            self.assertEqual(rc, 0)
            self.assertIn("node 22222", text_buf.getvalue())
            self.assertIn("ta+rsrp", text_buf.getvalue())

            json_buf = io.StringIO()
            with redirect_stdout(json_buf):
                rc = cli.main(["locate", "--logs", str(log_path), "--plmn", "ee", "--no-osm", "--no-voa", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(json_buf.getvalue())
            self.assertEqual(payload["shown_nodes"], 1)
            self.assertEqual(payload["estimates"][0]["node_id"], "22222")


if __name__ == "__main__":
    unittest.main()
