"""Unit tests for CellDex formatting and validation helpers."""

from __future__ import annotations

import unittest

from cellmapping_tools.celldex import (
    format_coordinate,
    quote_celldex_string,
    validate_celldex,
)


class TestFormattingHelpers(unittest.TestCase):
    """Tests for coordinate formatting and CellDex string quoting."""

    def test_format_coordinate_trims_trailing_zeros_and_negative_zero(self) -> None:
        self.assertEqual(format_coordinate(51.50686), "51.50686")
        self.assertEqual(format_coordinate(-0.12345678), "-0.1234568")
        self.assertEqual(format_coordinate(51.0), "51")
        self.assertEqual(format_coordinate(-0.00000001), "0")

    def test_quote_celldex_string_escapes_special_characters(self) -> None:
        self.assertEqual(quote_celldex_string("High Street"), '"High Street"')
        self.assertEqual(
            quote_celldex_string('St "A" \\ B\r\nLine2'),
            '"St \\"A\\" \\\\ B\\nLine2"',
        )


class TestValidateCelldex(unittest.TestCase):
    """Tests for strict `celldex 1` parsing and bounds validation."""

    def test_valid_document_counts_nets_sites_cells_and_azimuths(self) -> None:
        doc = "\n".join(
            [
                "celldex 1",
                'net 23410 "O₂" color=0050FF gnb=22',
                "",
                'site 23410 51.50686 -0.126709 "Trafalgar Square"',
                "  lte 542131/110 tac=10001 pci=251 ch=6400 az=120",
                "  nr 9903/10702 tac=20001 pci=515 ch=152690 band=28 az=omni",
                "  nr - pci=2 ch=152690 band=28 nsa",
            ]
        )
        stats = validate_celldex(doc)
        self.assertEqual(stats.net_count, 1)
        self.assertEqual(stats.site_count, 1)
        self.assertEqual(stats.cell_count, 3)
        self.assertEqual(stats.lte_count, 1)
        self.assertEqual(stats.nr_count, 2)
        self.assertEqual(stats.other_rat_count, 0)
        self.assertEqual(stats.az_count, 2)
        self.assertEqual(stats.skipped_lines, 0)
        self.assertEqual(stats.cells_by_plmn, {"23410": 3})
        self.assertEqual(stats.sites_by_plmn, {"23410": 1})

    def test_missing_header_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            validate_celldex("site 23410 51.5 -0.1\n")
        with self.assertRaises(ValueError):
            validate_celldex("   \n\n")

    def test_counts_malformed_lines_as_skipped(self) -> None:
        doc = "\n".join(
            [
                "celldex 1",
                'net 23410 "O₂" gnb=22',
                "site 23410 999 -0.1",  # invalid latitude -> skipped + child skipped
                "  lte 542131/110 tac=10001 pci=251 ch=6400",
                "site 23410 51.5 -0.1",
                "  lte 542131/999 tac=10001 pci=251 ch=6400",  # clid > 255
                "  lte 542131/110 tac=10001 pci=251 ch=6400",
            ]
        )
        stats = validate_celldex(doc)
        self.assertEqual(stats.skipped_lines, 3)
        self.assertEqual(stats.cell_count, 1)

    def test_validates_nr_gnb_bit_length(self) -> None:
        missing_gnb = "\n".join(
            [
                "celldex 1",
                'net 23410 "O₂"',
                "site 23410 51.5 -0.1",
                "  nr 9903/10702 tac=20001 pci=515 ch=152690 band=28",
            ]
        )
        self.assertEqual(validate_celldex(missing_gnb).skipped_lines, 1)

        out_of_range_gnb = "\n".join(
            [
                "celldex 1",
                'net 23410 "O₂" gnb=21',
                "site 23410 51.5 -0.1",
                "  nr 9903/10702 tac=20001 pci=515 ch=152690 band=28",
            ]
        )
        self.assertEqual(validate_celldex(out_of_range_gnb).skipped_lines, 2)


if __name__ == "__main__":
    unittest.main()
