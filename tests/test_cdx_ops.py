"""Unit tests for CellDex batch validation (`validate`) and merging (`merge`)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from cellmapping_tools import cli
from cellmapping_tools.cdx_ops import (
    collect_cdx_files,
    merge_cdx_files,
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


if __name__ == "__main__":
    unittest.main()
