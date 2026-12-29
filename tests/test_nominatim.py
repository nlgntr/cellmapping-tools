"""Unit tests for the opt-in OpenStreetMap Nominatim reverse geocoder."""

from __future__ import annotations

import unittest
import urllib.error
from typing import Any

from cellmapping_tools.nominatim import (
    NominatimReverseGeocoder,
    format_nominatim_label,
)


class TestFormatNominatimLabel(unittest.TestCase):
    """Tests for extracting concise labels from Nominatim jsonv2 payloads."""

    def test_prefers_notable_poi_name(self) -> None:
        payload = {
            "class": "amenity",
            "name": "National Gallery",
            "address": {"road": "Trafalgar Square", "city": "London"},
        }
        self.assertEqual(format_nominatim_label(payload), "National Gallery")

    def test_prefers_road_over_residential_building_name(self) -> None:
        house_payload = {
            "category": "building",
            "type": "house",
            "name": "Rose Cottage",
            "address": {"road": "High Street", "city": "London"},
        }
        self.assertEqual(format_nominatim_label(house_payload), "High Street")

        station_payload = {
            "category": "railway",
            "type": "station",
            "name": "Charing Cross",
            "address": {"road": "The Strand", "city": "London"},
        }
        self.assertEqual(format_nominatim_label(station_payload), "Charing Cross")

    def test_prefers_road_when_name_is_postcode_or_non_poi(self) -> None:
        postcode_payload = {
            "class": "building",
            "name": "WC2N 5DN",
            "address": {"road": "The Strand", "city": "London"},
        }
        self.assertEqual(format_nominatim_label(postcode_payload), "The Strand")

        highway_payload = {
            "class": "highway",
            "name": "Some Way",
            "address": {"road": "Whitehall", "city_district": "Westminster"},
        }
        self.assertEqual(format_nominatim_label(highway_payload), "Whitehall")

    def test_falls_back_to_name_place_display_name_and_none(self) -> None:
        self.assertEqual(
            format_nominatim_label({"class": "natural", "name": "St James's Park", "address": {}}),
            "St James's Park",
        )
        self.assertEqual(
            format_nominatim_label({"address": {"suburb": "Soho", "county": "Greater London"}}),
            "Soho",
        )
        self.assertEqual(
            format_nominatim_label({"display_name": "Northumberland Avenue, Westminster, London"}),
            "Northumberland Avenue",
        )
        self.assertIsNone(format_nominatim_label({}))


class TestNominatimReverseGeocoder(unittest.TestCase):
    """Tests for caching, rate limiting, and defensive error handling."""

    def test_caches_nearby_coordinates_and_enforces_rate_limit(self) -> None:
        clock = [10.0]
        sleeps: list[float] = []
        calls: list[str] = []

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        def fake_fetch(url: str) -> dict[str, Any]:
            calls.append(url)
            return {"address": {"road": "The Mall"}}

        geocoder = NominatimReverseGeocoder(
            min_interval_s=1.1,
            sleep_fn=fake_sleep,
            monotonic_fn=fake_monotonic,
            fetch_fn=fake_fetch,
        )

        # First lookup executes without sleeping.
        self.assertEqual(geocoder.reverse(51.508031, -0.128041), "The Mall")
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])

        # Second lookup in the same ~1.1 m cache bucket hits cache with no HTTP call.
        self.assertEqual(geocoder(51.508034, -0.128044), "The Mall")
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])

        # Distant lookup triggers rate-limit sleep after 0.3s elapsed.
        clock[0] += 0.3
        self.assertEqual(geocoder.reverse(51.500729, -0.124625), "The Mall")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 0.8, places=6)

    def test_http_error_returns_none_and_caches_miss(self) -> None:
        calls = 0

        def failing_fetch(_url: str) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            raise urllib.error.HTTPError(
                url="https://nominatim.openstreetmap.org/reverse",
                code=503,
                msg="Service Unavailable",
                hdrs=None,  # type: ignore[arg-type]
                fp=None,
            )

        geocoder = NominatimReverseGeocoder(
            min_interval_s=0.0,
            fetch_fn=failing_fetch,
        )

        self.assertIsNone(geocoder.reverse(51.5, -0.1))
        self.assertEqual(calls, 1)
        self.assertIsNone(geocoder.reverse(51.5, -0.1))
        self.assertEqual(calls, 1)


if __name__ == "__main__":
    unittest.main()
