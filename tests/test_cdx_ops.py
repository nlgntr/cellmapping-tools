"""Unit tests for CellDex batch validation (`validate`) and merging (`merge`)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from cellmapping_tools import cli
from cellmapping_tools.cdx_ops import (
    PostcodesIoBulkAreaClient,
    collect_cdx_files,
    extract_postcode_area,
    merge_cdx_files,
    split_cdx_files,
    validate_cdx_file,
)


class TestCollectAndValidate(unittest.TestCase):
    """Tests for recursive `.cdx` discovery and UK sanity validation."""

    def test_collect_cdx_files_ignores_hidden_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "data" / "23410").mkdir(parents=True)
            (root / ".git").mkdir()
            valid = root / "data" / "23410" / "SW.cdx"
            valid.write_text("celldex 1\n", encoding="utf-8")
            hidden = root / ".git" / "ignore.cdx"
            hidden.write_text("celldex 1\n", encoding="utf-8")

            found = collect_cdx_files([root])
            self.assertEqual(found, [valid.resolve()])

            with self.assertRaises(FileNotFoundError):
                collect_cdx_files([root / "missing.cdx"])

    def test_validate_seed_and_uk_sanity_warnings(self) -> None:
        seed = "\n".join(
            [
                "celldex 1",
                "net 23410 gnb=22",
                'site 23410 51.50686 -0.126709 "Trafalgar Square"',
                "  lte 542131/110 ch=6400 band=20",
            ]
        )
        bogus = "\n".join(
            [
                "celldex 1",
                "net 23430 gnb=22",
                "net 26001 gnb=22",
                'site 23430 48.8566 2.3522 "Outside UK"',
                "  nr 100/1 band=48",
                'site 26001 51.50686 -0.126709 "Non UK"',
                "  lte 100/1 band=3",
            ]
        )
        malformed = "celldex 1\nnot-a-valid-header\nsite 23410 bad coords\n"

        with tempfile.TemporaryDirectory() as tmpdir:
            p_seed = Path(tmpdir) / "SW.cdx"
            p_bogus = Path(tmpdir) / "bogus.cdx"
            p_bad = Path(tmpdir) / "bad.cdx"
            p_seed.write_text(seed, encoding="utf-8")
            p_bogus.write_text(bogus, encoding="utf-8")
            p_bad.write_text(malformed, encoding="utf-8")

            r_seed = validate_cdx_file(p_seed, strict=True, uk_checks=True, strict_uk=True, uk_only=True)
            self.assertTrue(r_seed.ok)
            self.assertEqual(r_seed.site_count, 1)
            self.assertEqual(r_seed.cell_count, 1)
            self.assertEqual(r_seed.warnings, ())

            r_warn = validate_cdx_file(p_bogus, strict=True, uk_checks=True, strict_uk=False, uk_only=True)
            self.assertTrue(r_warn.ok)
            self.assertTrue(any("n48" in w for w in r_warn.warnings))
            self.assertTrue(any("outside UK bounds" in w for w in r_warn.warnings))
            self.assertTrue(any("non-UK PLMN" in w for w in r_warn.warnings))

            r_strict = validate_cdx_file(p_bogus, strict=True, uk_checks=True, strict_uk=True, uk_only=True)
            self.assertFalse(r_strict.ok)

            r_bad = validate_cdx_file(p_bad, strict=True)
            self.assertFalse(r_bad.ok)
            self.assertGreater(r_bad.skipped_lines, 0)

    def test_validate_flags_uk_lte_anchor_eci_as_nr_only(self) -> None:
        doc = "\n".join(
            [
                "celldex 1",
                "net 23410 gnb=22",
                "net 23430 gnb=22",
                "net 26001 gnb=22",
                'site 23410 51.50686 -0.126709 "Trafalgar Square"',
                "  nr 9411/6013 tac=14481 pci=338 ch=648768 band=78",
                "  nr 7517/10701 tac=114481 pci=375 ch=152690 band=28",
                "  nr - pci=19 ch=648768 band=78 nsa",
                'site 23430 51.50686 -0.126709 "Westminster"',
                "  nr 481/768 tac=24521 pci=813 ch=648768 band=78",
                'site 26001 51.50686 -0.126709 "Non UK"',
                "  nr 100/1 tac=14481 pci=1 ch=648768 band=78",
            ]
        )
        clean_sa = "\n".join(
            [
                "celldex 1",
                "net 23410 gnb=22",
                'site 23410 51.50686 -0.126709 "Trafalgar Square"',
                "  nr 7517/10701 tac=114481 pci=375 ch=152690 band=28",
                "  nr - pci=19 ch=648768 band=78 nsa",
            ]
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            p_doc = Path(tmpdir) / "nr_tac.cdx"
            p_clean = Path(tmpdir) / "clean_sa.cdx"
            p_doc.write_text(doc, encoding="utf-8")
            p_clean.write_text(clean_sa, encoding="utf-8")

            r_warn = validate_cdx_file(p_doc, strict=True, uk_checks=True, strict_uk=False)
            self.assertTrue(r_warn.ok)
            self.assertEqual(len(r_warn.warnings), 2)
            self.assertTrue(any("9411/6013" in w and "602327/125" in w for w in r_warn.warnings))
            self.assertTrue(any("481/768" in w and "24521" in w for w in r_warn.warnings))

            r_strict = validate_cdx_file(p_doc, strict=True, uk_checks=True, strict_uk=True)
            self.assertFalse(r_strict.ok)

            r_clean = validate_cdx_file(p_clean, strict=True, uk_checks=True, strict_uk=True, uk_only=True)
            self.assertTrue(r_clean.ok)
            self.assertEqual(r_clean.warnings, ())


class TestMergeCdxFiles(unittest.TestCase):
    """Tests for deduplicating, filtering, and sorting merged `.cdx` outputs."""

    def test_merges_dedups_prefers_richer_and_drops_confirmed_unconfirmed_dups(self) -> None:
        a = "\n".join(
            [
                "celldex 1",
                "net 23410 gnb=22",
                "site 23410 51.50686 -0.126709",
                "  lte 542131/110 ch=6400",
                "  lte 542131/111 deleted ch=6400",
            ]
        )
        b = "\n".join(
            [
                "celldex 1",
                "net 23410 gnb=22",
                "net 23415 gnb=22",
                'site 23410 51.506861 -0.126708 "Trafalgar Square"',
                "  lte 542131/110 tac=100 pci=251 ch=6400 band=20",
                "site 23410 - -",
                "  lte 542131/110 ch=6400",
                "  lte 999999/1 ch=6400",
                'site 23415 51.50700 -0.12700 "VF Site"',
                "  lte 12345/1 ch=1617 band=3",
            ]
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pa = root / "a.cdx"
            pb = root / "b.cdx"
            out_all = root / "dist" / "uk-all.cdx"
            out_o2 = root / "dist" / "uk-23410-o2.cdx"
            out_ee = root / "dist" / "uk-23430-ee.cdx"
            pa.write_text(a, encoding="utf-8")
            pb.write_text(b, encoding="utf-8")

            stats = merge_cdx_files([pa, pb], out_all)
            self.assertEqual(stats.net_count, 2)
            self.assertEqual(stats.site_count, 3)  # merged O2 + unconfirmed 999999/1 + VF
            self.assertEqual(stats.cell_count, 3)
            self.assertEqual(stats.duplicate_cells_dropped, 2)
            self.assertEqual(stats.skipped_lines, 0)
            rendered = out_all.read_text(encoding="utf-8")
            self.assertIn('"Trafalgar Square"', rendered)
            self.assertIn("tac=100 pci=251 ch=6400 band=20", rendered)
            self.assertNotIn("deleted", rendered)

            o2_stats = merge_cdx_files([pa, pb], out_o2, plmn_filter="o2")
            self.assertEqual(o2_stats.net_count, 1)
            self.assertEqual(o2_stats.site_count, 2)

            ee_stats = merge_cdx_files([pa, pb], out_ee, plmn_filter="ee", allow_empty=True)
            self.assertEqual(ee_stats.site_count, 0)
            self.assertEqual(out_ee.read_text(encoding="utf-8"), "celldex 1\n")

    def test_conflicting_gnb_raises(self) -> None:
        a = "celldex 1\nnet 23410 gnb=22\n"
        b = "celldex 1\nnet 23410 gnb=24\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pa = root / "a.cdx"
            pb = root / "b.cdx"
            pa.write_text(a, encoding="utf-8")
            pb.write_text(b, encoding="utf-8")
            with self.assertRaises(ValueError):
                merge_cdx_files([pa, pb], root / "out.cdx", allow_empty=True)


class TestCliValidateAndMerge(unittest.TestCase):
    """CLI smoke tests for `cellmapping-tools validate` and `merge`."""

    def test_cli_validate_and_merge_json(self) -> None:
        seed = "\n".join(
            [
                "celldex 1",
                "net 23410 gnb=22",
                'site 23410 51.50686 -0.126709 "Trafalgar Square"',
                "  lte 542131/110 ch=6400 band=20",
            ]
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            src = root / "SW.cdx"
            dst = root / "merged.cdx"
            src.write_text(seed, encoding="utf-8")

            vbuf = io.StringIO()
            with redirect_stdout(vbuf):
                vcode = cli.main(["validate", "--strict-uk", "--uk-only", "--json", str(src)])
            self.assertEqual(vcode, 0)
            vdata = json.loads(vbuf.getvalue())
            self.assertTrue(vdata[0]["ok"])

            mbuf = io.StringIO()
            with redirect_stdout(mbuf):
                mcode = cli.main(["merge", str(src), "--output", str(dst), "--json"])
            self.assertEqual(mcode, 0)
            mdata = json.loads(mbuf.getvalue())
            self.assertEqual(mdata["site_count"], 1)
            self.assertTrue(dst.exists())


class TestSplitCdxFiles(unittest.TestCase):
    """Tests for postcode-area extraction, bulk Postcodes.io batching, and `split`."""

    def test_extract_postcode_area(self) -> None:
        self.assertEqual(extract_postcode_area("SW1A 2DX"), "SW")
        self.assertEqual(extract_postcode_area("E1 6AN"), "E")
        self.assertEqual(extract_postcode_area("m1 1ae"), "M")
        self.assertEqual(extract_postcode_area("BT1 5GS"), "BT")
        self.assertIsNone(extract_postcode_area(""))
        self.assertIsNone(extract_postcode_area(None))
        self.assertIsNone(extract_postcode_area("12345"))

    def test_bulk_client_dedups_and_batches_at_100(self) -> None:
        batch_sizes: list[int] = []

        def fake_post(url: str, body: dict[str, Any]) -> dict[str, Any]:
            geos = body["geolocations"]
            batch_sizes.append(len(geos))
            results = []
            for idx, _ in enumerate(geos):
                if idx == 0:
                    results.append({"result": [{"postcode": "SW1A 1AA"}]})
                else:
                    results.append({"result": None})
            return {"result": results}

        coords = [(51.5000 + i * 0.001, -0.1000) for i in range(105)]
        # Add duplicate coordinate that collapses into the same round(..., 4) bucket.
        coords.append((51.50001, -0.10001))

        client = PostcodesIoBulkAreaClient(fetch_fn=fake_post)
        mapped = client.lookup_areas(coords)
        self.assertEqual(batch_sizes, [100, 5])
        self.assertEqual(mapped[(51.5, -0.1)], "SW")
        self.assertEqual(mapped[(51.501, -0.1)], "UNKNOWN")

    def test_split_filters_dry_run_idempotent_merge_and_offline_mode(self) -> None:
        combined = "\n".join(
            [
                "celldex 1",
                "net 23410 gnb=22",
                "net 23415 gnb=22",
                "net 23430 gnb=22",
                "net 23433 gnb=22",
                "net 26001 gnb=22",
                'site 23410 51.50686 -0.126709 "Trafalgar Square"',
                "  lte 542131/110 ch=6400 band=20",
                'site 23415 51.5155 -0.0922 "City Site"',
                "  lte 12345/1 ch=1617 band=3",
                'site 23430 51.5010 -0.1416 "Westminster EE"',
                "  lte 22222/1 ch=1617 band=3",
                'site 23433 51.5020 -0.1420 "Westminster EE Legacy"',
                "  lte 33333/1 ch=1617 band=3",
                "site 23410 - -",
                "  lte 99999/1 ch=6400",
                'site 26001 48.8566 2.3522 "Outside UK"',
                "  lte 44444/1 ch=1617 band=3",
            ]
        )

        class FakeAreaClient:
            def __init__(self) -> None:
                self.called = False

            def lookup_areas(self, coords: Any) -> dict[tuple[float, float], str]:
                self.called = True
                return {
                    (51.5069, -0.1267): "SW",
                    (51.5155, -0.0922): "EC",
                    (51.501, -0.1416): "SW",
                    (51.502, -0.142): "SW",
                }

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            src = root / "combined.cdx"
            src.write_text(combined, encoding="utf-8")
            out_dir = root / "data"

            # Dry run creates no files while reporting accurate counts.
            fake = FakeAreaClient()
            dry = split_cdx_files(
                [src],
                out_dir,
                confirmed_only=True,
                uk_only=True,
                dry_run=True,
                area_client=fake,  # type: ignore[arg-type]
            )
            self.assertTrue(fake.called)
            self.assertFalse((out_dir / "23410" / "SW.cdx").exists())
            self.assertEqual(dry.skipped_unconfirmed, 1)
            self.assertEqual(dry.skipped_non_uk, 1)
            self.assertEqual(
                [(b.plmn_folder, b.area, b.incoming_sites) for b in dry.buckets],
                [("23410", "SW", 1), ("23415", "EC", 1), ("23430", "SW", 2)],
            )

            # Real write + exclude EC area.
            res = split_cdx_files(
                [src],
                out_dir,
                confirmed_only=True,
                uk_only=True,
                exclude_areas={"EC"},
                area_client=fake,  # type: ignore[arg-type]
            )
            self.assertEqual(res.skipped_area_filter, 1)
            self.assertTrue((out_dir / "23410" / "SW.cdx").exists())
            self.assertFalse((out_dir / "23415" / "EC.cdx").exists())
            self.assertTrue((out_dir / "23430" / "SW.cdx").exists())
            # 23430 and legacy 23433 are grouped into data/23430/SW.cdx.
            ee_text = (out_dir / "23430" / "SW.cdx").read_text(encoding="utf-8")
            self.assertIn("site 23430 ", ee_text)
            self.assertIn("site 23433 ", ee_text)

            # Idempotent re-run merges without duplicating cells.
            rerun = split_cdx_files(
                [src],
                out_dir,
                confirmed_only=True,
                uk_only=True,
                include_areas={"SW"},
                area_client=fake,  # type: ignore[arg-type]
            )
            o2_bucket = [b for b in rerun.buckets if b.plmn_folder == "23410"][0]
            self.assertTrue(o2_bucket.merged_with_existing)
            self.assertEqual(o2_bucket.final_site_count, 1)
            self.assertEqual(o2_bucket.final_cell_count, 1)

            # Offline --by-plmn-only mode never invokes area_client.
            never = FakeAreaClient()
            off_dir = root / "offline"
            jbuf = io.StringIO()
            with redirect_stdout(jbuf):
                code = cli.main(
                    [
                        "split",
                        str(src),
                        "--output-dir",
                        str(off_dir),
                        "--by-plmn-only",
                        "--confirmed-only",
                        "--uk-only",
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(code, 0)
            self.assertFalse(never.called)
            payload = json.loads(jbuf.getvalue())
            self.assertTrue(payload["dry_run"])
            self.assertEqual(len(payload["buckets"]), 3)


if __name__ == "__main__":
    unittest.main()
