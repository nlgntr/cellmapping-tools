"""Unit tests for clean-room sector azimuth estimation (`cellmapping_tools.azimuths`).

All fixtures use generic Westminster coordinates (`51.50686, -0.126709`).
"""

from __future__ import annotations

import gzip
import io
import json
import math
import sqlite3
import struct
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from cellmapping_tools import cli
from cellmapping_tools.azimuths import (
    MeasurementSample,
    estimate_azimuth,
    initial_bearing_deg,
    load_log_samples,
    sample_cell_identity,
)
from cellmapping_tools.celldex import validate_celldex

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


def _make_sample(
    bearing_deg: float,
    distance_m: float = 400.0,
    *,
    plmn: str | None = "23410",
    rat: str = "lte",
    node_id: int | None = 542131,
    cell_id: int | None = 110,
    rsrp_dbm: float | None = -85.0,
    accuracy_m: float | None = 5.0,
) -> MeasurementSample:
    lat, lon = _offset_point(MAST_LAT, MAST_LON, bearing_deg, distance_m)
    return MeasurementSample(
        plmn=plmn,
        rat=rat,
        node_id=node_id,
        cell_id=cell_id,
        full_id=None,
        lat=lat,
        lon=lon,
        rsrp_dbm=rsrp_dbm,
        accuracy_m=accuracy_m,
    )


class TestGeometryAndStatistics(unittest.TestCase):
    def test_initial_bearing_cardinals_and_wraparound(self) -> None:
        for expected in (0.0, 90.0, 180.0, 270.0):
            lat, lon = _offset_point(MAST_LAT, MAST_LON, expected, 500.0)
            actual = initial_bearing_deg(MAST_LAT, MAST_LON, lat, lon)
            diff = abs(((actual - expected + 180.0) % 360.0) - 180.0)
            self.assertLess(diff, 0.05)

        samples = [
            _make_sample(355.0, 300.0),
            _make_sample(356.0, 450.0),
            _make_sample(359.7, 600.0),
            _make_sample(4.0, 350.0),
            _make_sample(5.0, 500.0),
        ]
        est, reason = estimate_azimuth(
            MAST_LAT,
            MAST_LON,
            samples,
            plmn="23410",
            rat="lte",
            identity="542131/110",
        )
        self.assertIsNone(reason)
        assert est is not None
        self.assertEqual(est.azimuth_deg, 0)
        self.assertGreater(est.concentration_r, 0.99)

    def test_spatial_dedup_prevents_stationary_dwell_bias(self) -> None:
        # 50 stationary points at 180° (one grid cell) vs 6 spread points at 90°.
        stationary = [_make_sample(180.0, 400.0, rsrp_dbm=-85.0) for _ in range(50)]
        spread = [_make_sample(90.0, 200.0 + i * 80.0, rsrp_dbm=-85.0) for i in range(6)]
        all_samples = stationary + spread

        est_dedup, reason = estimate_azimuth(
            MAST_LAT,
            MAST_LON,
            all_samples,
            plmn="23410",
            rat="lte",
            identity="542131/110",
            spatial_dedup=True,
        )
        self.assertIsNone(reason)
        assert est_dedup is not None
        self.assertEqual(est_dedup.spatial_point_count, 7)
        self.assertEqual(est_dedup.raw_sample_count, 56)
        self.assertTrue(95 <= est_dedup.azimuth_deg <= 115)

        est_raw, reason_raw = estimate_azimuth(
            MAST_LAT,
            MAST_LON,
            all_samples,
            plmn="23410",
            rat="lte",
            identity="542131/110",
            spatial_dedup=False,
        )
        self.assertIsNone(reason_raw)
        assert est_raw is not None
        self.assertTrue(165 <= est_raw.azimuth_deg <= 180)

    def test_rsrp_weighting_prefers_main_lobe_and_rejects_omni(self) -> None:
        weighted_samples = [
            _make_sample(60.0, 300.0, rsrp_dbm=-65.0),
            _make_sample(62.0, 420.0, rsrp_dbm=-68.0),
            _make_sample(58.0, 520.0, rsrp_dbm=-66.0),
            _make_sample(120.0, 400.0, rsrp_dbm=-125.0),
            _make_sample(125.0, 500.0, rsrp_dbm=-128.0),
        ]
        est, reason = estimate_azimuth(
            MAST_LAT,
            MAST_LON,
            weighted_samples,
            plmn="23410",
            rat="lte",
            identity="542131/110",
        )
        self.assertIsNone(reason)
        assert est is not None
        self.assertLess(abs(est.azimuth_deg - 60), 10)

        omni_samples = [_make_sample(float(b), 400.0, rsrp_dbm=-85.0) for b in range(0, 360, 45)]
        est_omni, reason_omni = estimate_azimuth(
            MAST_LAT,
            MAST_LON,
            omni_samples,
            plmn="23410",
            rat="lte",
            identity="542131/110",
        )
        self.assertIsNone(est_omni)
        self.assertEqual(reason_omni, "low_concentration")

    def test_distance_and_accuracy_filtering(self) -> None:
        samples = [
            _make_sample(90.0, 20.0),  # too close (<50 m)
            _make_sample(90.0, 15_000.0),  # too far (>10 km)
            _make_sample(90.0, 400.0, accuracy_m=120.0),  # poor GPS accuracy
            _make_sample(90.0, 300.0, accuracy_m=8.0),
            _make_sample(90.0, 400.0, accuracy_m=8.0),
            _make_sample(90.0, 500.0, accuracy_m=8.0),
            _make_sample(90.0, 600.0, accuracy_m=8.0),
        ]
        est, reason = estimate_azimuth(
            MAST_LAT,
            MAST_LON,
            samples,
            plmn="23410",
            rat="lte",
            identity="542131/110",
            min_samples=5,
        )
        self.assertIsNone(est)
        self.assertEqual(reason, "low_samples")


class TestLogParsersAndCdxUpdater(unittest.TestCase):
    def test_log_parsers_csv_semicolon_gz_json_geojson_and_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lat1, lon1 = _offset_point(MAST_LAT, MAST_LON, 90.0, 400.0)
            lte_eci = (542131 << 8) | 110
            nr_nci = (9903 << 14) | 10702  # gnb=22 bits

            # 1. CSV with neighboring=1 row (skipped by default)
            csv_path = root / "drive.csv"
            csv_path.write_text(
                "mcc,mnc,rat,eci,latitude,longitude,rsrp,accuracy,neighboring\n"
                f"234,10,4G,{lte_eci},{lat1:.6f},{lon1:.6f},-80,6,0\n"
                f"234,10,4G,{lte_eci},{lat1:.6f},{lon1:.6f},-105,6,1\n",
                encoding="utf-8",
            )

            # 2. Semicolon-delimited .ntm
            ntm_path = root / "netmonster.ntm"
            ntm_path.write_text(
                "plmn;tech;identity;lat;lon;ss_rsrp\n"
                f"23410;5G SA;9903/10702;{lat1:.6f};{lon1:.6f};-82\n",
                encoding="utf-8",
            )

            # 3. Gzipped CSV
            gz_path = root / "compressed.csv.gz"
            with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
                fh.write(
                    "plmn,rat,nci,lat,lon,rsrp\n"
                    f"23410,nr,{nr_nci},{lat1:.6f},{lon1:.6f},-84\n"
                )

            # 4. GeoJSON FeatureCollection
            geojson_path = root / "points.geojson"
            geojson_path.write_text(
                json.dumps(
                    {
                        "type": "FeatureCollection",
                        "features": [
                            {
                                "type": "Feature",
                                "geometry": {"type": "Point", "coordinates": [lon1, lat1]},
                                "properties": {
                                    "plmn": "23410",
                                    "rat": "lte",
                                    "enb": 542131,
                                    "clid": 110,
                                    "rsrp": -79,
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            # 5. NDJSON
            ndjson_path = root / "stream.ndjson"
            ndjson_path.write_text(
                json.dumps({"mcc": 234, "mnc": 2, "rat": "lte", "eci": lte_eci, "lat": lat1, "lon": lon1, "rsrp": 2147483647}) + "\n",
                encoding="utf-8",
            )

            # 6. Single-table SQLite
            single_db = root / "single.sqlite"
            conn = sqlite3.connect(single_db)
            conn.execute("CREATE TABLE logs (mcc INT, mnc INT, rat TEXT, cid INT, lat REAL, lon REAL, dbm REAL)")
            conn.execute("INSERT INTO logs VALUES (234, 10, 'LTE', ?, ?, ?, -88)", (lte_eci, lat1, lon1))
            conn.commit()
            conn.close()

            # 7. Tower Collector 3-table SQLite
            tc_db = root / "tower_collector.db"
            conn = sqlite3.connect(tc_db)
            conn.execute("CREATE TABLE cells (row_id INTEGER PRIMARY KEY, mcc INT, mnc INT, cid INT, net_type TEXT, neighboring INT)")
            conn.execute("CREATE TABLE locations (row_id INTEGER PRIMARY KEY, lat REAL, lon REAL, accuracy REAL)")
            conn.execute("CREATE TABLE measurements (row_id INTEGER PRIMARY KEY, cell_id INT, location_id INT, rsrp REAL)")
            conn.execute("INSERT INTO cells VALUES (1, 234, 10, ?, 'LTE', 0)", (lte_eci,))
            conn.execute("INSERT INTO locations VALUES (1, ?, ?, 5.0)", (lat1, lon1))
            conn.execute("INSERT INTO measurements VALUES (1, 1, 1, -83.0)")
            conn.commit()
            conn.close()

            files, samples, skipped = load_log_samples([root], include_neighbors=False)
            self.assertEqual(len(files), 7)
            self.assertEqual(skipped, 1)  # neighboring=1 row skipped
            self.assertEqual(len(samples), 7)

            # Verify MNC padding for single-digit MNC (234 + 2 -> 23402) and sentinel RSRP -> None
            padded = [s for s in samples if s.plmn == "23402"]
            self.assertEqual(len(padded), 1)
            self.assertIsNone(padded[0].rsrp_dbm)

            # Verify full ECI & NR 36-bit NCI decoding
            nr_full = [s for s in samples if s.rat == "nr" and s.full_id == nr_nci]
            self.assertEqual(len(nr_full), 1)
            self.assertEqual(sample_cell_identity(nr_full[0], gnb_bits=22), "9903/10702")

            lte_full = [s for s in samples if s.rat == "lte" and s.full_id == lte_eci]
            self.assertGreaterEqual(len(lte_full), 3)
            self.assertEqual(sample_cell_identity(lte_full[0], gnb_bits=22), "542131/110")

            # Including neighbors recovers the 8th sample
            _, samples_with_nb, skipped_with_nb = load_log_samples([root], include_neighbors=True)
            self.assertEqual(len(samples_with_nb), 8)
            self.assertEqual(skipped_with_nb, 0)

    def test_headerless_ntm_parser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ntm_path = Path(tmp) / "export.ntm"
            lat1, lon1 = _offset_point(MAST_LAT, MAST_LON, 135.0, 350.0)
            nr_nci = (9903 << 14) | 10702  # gnb=22 bits
            ntm_path.write_text(
                f"4G;234;10;110;14448;542131;218;0;0;;6400\n"
                f"4G;234;10;110;14448;542131;218;{lat1:.6f};{lon1:.6f};Trafalgar Square;6400\n"
                f"5G;234;10;{nr_nci};114608;;518;{lat1:.6f};{lon1:.6f};Westminster;648768\n",
                encoding="utf-8",
            )
            files, samples, skipped = load_log_samples([ntm_path])
            self.assertEqual(len(files), 1)
            self.assertEqual(skipped, 1)  # 0;0 row skipped
            self.assertEqual(len(samples), 2)
            self.assertEqual(samples[0].plmn, "23410")
            self.assertEqual(sample_cell_identity(samples[0], gnb_bits=22), "542131/110")
            self.assertEqual(samples[1].rat, "nr")
            self.assertEqual(sample_cell_identity(samples[1], gnb_bits=22), "9903/10702")

    def test_network_survey_csv_lte_nr_gsm_and_sentinels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lat1, lon1 = _offset_point(MAST_LAT, MAST_LON, 80.0, 420.0)
            lte_eci = (542131 << 8) | 110
            nr_nci = (9903 << 14) | 10702  # gnb=22 bits

            lte_csv = root / "craxiom-lte-20261229-120000.csv"
            lte_csv.write_text(
                "# Created by Network Survey version=2.2-cdr\n"
                "# CSV Version=0.6.0\n"
                "deviceTime,latitude,longitude,accuracy,mcc,mnc,tac,eci,earfcn,pci,rsrp,servingCell,plmn,connectionStatus\n"
                f"2026-12-29T12:00:00Z,{lat1:.6f},{lon1:.6f},7,234,10,14481,{lte_eci},3725,292,-102.0,true,234-10,PRIMARY_SERVING\n"
                f"2026-12-29T12:00:02Z,{lat1:.6f},{lon1:.6f},8,,,65535,268435455,347,470,-123.0,false,,NEIGHBOR\n",
                encoding="utf-8",
            )

            nr_csv = root / "craxiom-nr-20261229-120000.csv"
            nr_csv.write_text(
                "# Created by Network Survey version=2.2-cdr\n"
                "# CSV Version=0.5.0\n"
                "deviceTime,latitude,longitude,accuracy,mcc,mnc,tac,nci,narfcn,pci,ssRsrp,csiRsrp,servingCell,plmn,connectionStatus\n"
                f"2026-12-29T12:00:01Z,{lat1:.6f},{lon1:.6f},9,234,10,114481,{nr_nci},648768,280,-97.0,,true,234-10,PRIMARY_SERVING\n"
                f"2026-12-29T12:00:01Z,{lat1:.6f},{lon1:.6f},9,,,,268435455,648768,719,-115.0,,false,,NEIGHBOR\n",
                encoding="utf-8",
            )

            gsm_csv = root / "craxiom-gsm-20261229-120000.csv"
            gsm_csv.write_text(
                "# Created by Network Survey version=2.2-cdr\n"
                "# CSV Version=0.4.0\n"
                "deviceTime,latitude,longitude,accuracy,mcc,mnc,lac,ci,arfcn,bsic,signalStrength,servingCell,plmn\n"
                f"2026-12-29T12:00:03Z,{lat1:.6f},{lon1:.6f},20,234,30,,0,0,0,-113.0,false,234-30\n",
                encoding="utf-8",
            )

            files, samples, skipped = load_log_samples([root], include_neighbors=False)
            self.assertEqual(len(files), 3)
            self.assertEqual(len(samples), 2)
            self.assertEqual(skipped, 3)

            lte_s = next(s for s in samples if s.rat == "lte")
            self.assertEqual(lte_s.plmn, "23410")
            self.assertEqual(lte_s.rsrp_dbm, -102.0)
            self.assertEqual(sample_cell_identity(lte_s, gnb_bits=22), "542131/110")

            nr_s = next(s for s in samples if s.rat == "nr")
            self.assertEqual(nr_s.plmn, "23410")
            self.assertEqual(nr_s.rsrp_dbm, -97.0)
            self.assertEqual(sample_cell_identity(nr_s, gnb_bits=22), "9903/10702")

            # Even with --include-neighbors, unavailable sentinel IDs (268435455, 0) stay rejected.
            _, samples_nb, skipped_nb = load_log_samples([root], include_neighbors=True)
            self.assertEqual(len(samples_nb), 2)
            self.assertEqual(skipped_nb, 3)

    def test_network_survey_gpkg_point_decoding(self) -> None:
        def make_gpkg_point(lat: float, lon: float, *, with_envelope: bool = False) -> bytes:
            if with_envelope:
                header = b"GP\x00\x03" + struct.pack("<I", 4326) + struct.pack("<4d", lon, lon, lat, lat)
            else:
                header = b"GP\x00\x01" + struct.pack("<I", 4326)
            wkb = struct.pack("<BI2d", 1, 1, lon, lat)
            return header + wkb

        with tempfile.TemporaryDirectory() as tmp:
            gpkg_path = Path(tmp) / "survey.gpkg"
            lat1, lon1 = _offset_point(MAST_LAT, MAST_LON, 215.0, 500.0)
            lte_eci = (542131 << 8) | 110
            nr_nci = (9903 << 14) | 10702

            conn = sqlite3.connect(gpkg_path)
            conn.execute(
                "CREATE TABLE LTE_MESSAGE (geom BLOB, mcc INT, mnc INT, eci INT, earfcn INT, rsrp REAL, accuracy REAL, servingCell INT)"
            )
            conn.execute(
                "INSERT INTO LTE_MESSAGE VALUES (?, 234, 10, ?, 3725, -91.0, 6.0, 1)",
                (make_gpkg_point(lat1, lon1, with_envelope=True), lte_eci),
            )
            conn.execute(
                "CREATE TABLE NR_MESSAGE (geom BLOB, mcc INT, mnc INT, nci INT, narfcn INT, ssRsrp REAL, accuracy REAL, servingCell INT)"
            )
            conn.execute(
                "INSERT INTO NR_MESSAGE VALUES (?, 234, 10, ?, 648768, -94.0, 8.0, 1)",
                (make_gpkg_point(lat1, lon1, with_envelope=False), nr_nci),
            )
            conn.commit()
            conn.close()

            files, samples, skipped = load_log_samples([gpkg_path])
            self.assertEqual(len(files), 1)
            self.assertEqual(skipped, 0)
            self.assertEqual(len(samples), 2)
            by_rat = {s.rat: s for s in samples}
            self.assertEqual(sample_cell_identity(by_rat["lte"], gnb_bits=22), "542131/110")
            self.assertEqual(sample_cell_identity(by_rat["nr"], gnb_bits=22), "9903/10702")
            self.assertAlmostEqual(by_rat["lte"].lat, lat1, places=6)
            self.assertAlmostEqual(by_rat["lte"].lon, lon1, places=6)

    def test_cdx_dry_run_output_inplace_and_overwrite_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cdx_path = root / "westminster.cdx"
            original_cdx = (
                "celldex 1\n"
                "net 23410 gnb=22\n"
                f'site 23410 {MAST_LAT} {MAST_LON} "Trafalgar Square"\n'
                "  lte 542131/110 ch=6400 band=20\n"
                "  lte 542131/120 ch=6400 band=20 az=240\n"
                "  nr 9903/10702 ch=648768 band=78 nsa\n"
                "site 23410 - -\n"
                "  lte 542999/110 ch=6400 band=20\n"
            )
            cdx_path.write_text(original_cdx, encoding="utf-8")

            log_path = root / "logs.csv"
            rows = ["plmn,rat,identity,lat,lon,rsrp,accuracy"]
            for i in range(6):
                lat_e, lon_e = _offset_point(MAST_LAT, MAST_LON, 120.0, 200.0 + i * 70.0)
                rows.append(f"23410,lte,542131/110,{lat_e:.6f},{lon_e:.6f},-82,5")
                rows.append(f"23410,lte,542131/120,{lat_e:.6f},{lon_e:.6f},-82,5")
                lat_n, lon_n = _offset_point(MAST_LAT, MAST_LON, 300.0, 250.0 + i * 60.0)
                rows.append(f"23410,nr,9903/10702,{lat_n:.6f},{lon_n:.6f},-80,5")
                rows.append(f"23410,lte,542999/110,{lat_e:.6f},{lon_e:.6f},-82,5")
            log_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

            # 1. Dry run leaves file untouched
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["azimuths", str(cdx_path), "--logs", str(log_path)])
            self.assertEqual(rc, 0)
            self.assertIn("[DRY RUN]", buf.getvalue())
            self.assertEqual(cdx_path.read_text(encoding="utf-8"), original_cdx)

            # 2. --output writes valid celldex 1, keeps existing az=240, skips unconfirmed site
            out_path = root / "updated.cdx"
            with redirect_stdout(io.StringIO()):
                rc = cli.main(["azimuths", str(cdx_path), "--logs", str(log_path), "--output", str(out_path)])
            self.assertEqual(rc, 0)
            out_text = out_path.read_text(encoding="utf-8")
            stats = validate_celldex(out_text)
            self.assertEqual(stats.skipped_lines, 0)
            self.assertIn("lte 542131/110 ch=6400 band=20 az=120", out_text)
            self.assertIn("lte 542131/120 ch=6400 band=20 az=240", out_text)
            self.assertIn("nr 9903/10702 ch=648768 band=78 az=300 nsa", out_text)
            self.assertIn("lte 542999/110 ch=6400 band=20\n", out_text)

            # 3. --in-place --overwrite-existing replaces az=240 with az=120
            with redirect_stdout(io.StringIO()):
                rc = cli.main(
                    ["azimuths", str(cdx_path), "--logs", str(log_path), "--in-place", "--overwrite-existing"]
                )
            self.assertEqual(rc, 0)
            inplace_text = cdx_path.read_text(encoding="utf-8")
            self.assertEqual(validate_celldex(inplace_text).skipped_lines, 0)
            self.assertIn("lte 542131/120 ch=6400 band=20 az=120", inplace_text)

    def test_cli_azimuths_text_and_json_and_multi_output_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cdx1 = root / "a.cdx"
            cdx2 = root / "b.cdx"
            cdx_body = (
                "celldex 1\n"
                "net 23410 gnb=22\n"
                f'site 23410 {MAST_LAT} {MAST_LON} "Trafalgar Square"\n'
                "  lte 542131/110 ch=6400 band=20\n"
            )
            cdx1.write_text(cdx_body, encoding="utf-8")
            cdx2.write_text(cdx_body, encoding="utf-8")

            log_path = root / "samples.csv"
            lines = ["plmn,rat,identity,lat,lon,rsrp"]
            for i in range(6):
                lat_p, lon_p = _offset_point(MAST_LAT, MAST_LON, 45.0, 200.0 + i * 50.0)
                lines.append(f"23410,lte,542131/110,{lat_p:.6f},{lon_p:.6f},-81")
            log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            # JSON output mode
            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                rc = cli.main(["azimuths", str(cdx1), "--logs", str(log_path), "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(out_buf.getvalue())
            self.assertTrue(payload["dry_run"])
            self.assertEqual(len(payload["estimates"]), 1)
            self.assertEqual(payload["estimates"][0]["azimuth_deg"], 45)

            # --output rejected with multiple input .cdx files
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = cli.main(
                    ["azimuths", str(cdx1), str(cdx2), "--logs", str(log_path), "--output", str(root / "out.cdx")]
                )
            self.assertEqual(rc, 2)
            self.assertIn("--output can only be used with a single input", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
