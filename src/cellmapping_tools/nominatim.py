"""Opt-in reverse geocoding client powered by OpenStreetMap Nominatim."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from cellmapping_tools import __version__

NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"
NOMINATIM_USER_AGENT = (
    f"cellmapping-tools/{__version__} (https://github.com/nlgntr/cellmapping-tools)"
)
DEFAULT_MIN_INTERVAL_S = 1.1  # Respects OSM Nominatim's 1 req/s usage policy.

_UK_POSTCODE_RE = re.compile(r"^[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}$", re.IGNORECASE)
# Omit "building" so private residential house names (`building=house`) fall back to `address.road`.
_POI_CATEGORIES = frozenset(
    {
        "amenity",
        "leisure",
        "shop",
        "tourism",
        "aeroway",
        "railway",
        "man_made",
        "office",
    }
)
_ROAD_KEYS = (
    "road",
    "pedestrian",
    "footway",
    "residential",
    "path",
    "industrial",
    "retail",
    "commercial",
)
_PLACE_KEYS = (
    "hamlet",
    "village",
    "suburb",
    "neighbourhood",
    "town",
    "city_district",
    "city",
    "county",
)


def _clean_text(value: Any) -> str | None:
    """Collapse internal whitespace and return None for blank/non-string values."""
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split()).strip()
    return cleaned or None


def format_nominatim_label(payload: dict[str, Any]) -> str | None:
    """Extract a concise street or POI label from a Nominatim `jsonv2` payload.

    Selection order:
      1. Notable POI `name` (when `class`/`category` is in `_POI_CATEGORIES` and not a postcode).
      2. First non-empty road-like key in `address`.
      3. Non-empty `name` fallback (when no road was returned).
      4. First non-empty place/locality key in `address`.
      5. First comma-separated segment of `display_name`.
    """
    if not isinstance(payload, dict):
        return None

    name = _clean_text(payload.get("name"))
    category = _clean_text(payload.get("class") or payload.get("category"))
    category_norm = category.lower() if category else ""
    address = payload.get("address") if isinstance(payload.get("address"), dict) else {}

    if name and category_norm in _POI_CATEGORIES and not _UK_POSTCODE_RE.match(name):
        return name

    for key in _ROAD_KEYS:
        road = _clean_text(address.get(key))
        if road:
            return road

    if name and not _UK_POSTCODE_RE.match(name):
        return name

    for key in _PLACE_KEYS:
        place = _clean_text(address.get(key))
        if place:
            return place

    display_name = _clean_text(payload.get("display_name"))
    if display_name:
        first_part = _clean_text(display_name.split(",", 1)[0])
        if first_part:
            return first_part

    return None


class NominatimReverseGeocoder:
    """Rate-limited, caching reverse geocoder using public OpenStreetMap Nominatim."""

    def __init__(
        self,
        endpoint: str = NOMINATIM_REVERSE_URL,
        user_agent: str = NOMINATIM_USER_AGENT,
        min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
        timeout_s: float = 15.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        fetch_fn: Callable[[str], dict[str, Any]] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.user_agent = user_agent
        self.min_interval_s = max(0.0, min_interval_s)
        self.timeout_s = timeout_s
        self._sleep_fn = sleep_fn
        self._monotonic_fn = monotonic_fn
        self._fetch_fn = fetch_fn or self._default_fetch_json
        self._last_request_at: float | None = None
        self._cache: dict[tuple[float, float], str | None] = {}

    def _default_fetch_json(self, url: str) -> dict[str, Any]:
        """Perform a GET request with bounded retries on transient errors."""
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": self.user_agent},
        )
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                last_err = err
                if err.code in (429, 500, 502, 503, 504) and attempt < 2:
                    self._sleep_fn(1.5 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError) as err:
                last_err = err
                if attempt < 2:
                    self._sleep_fn(1.5 * (attempt + 1))
                    continue
                raise
        assert last_err is not None
        raise last_err

    def _wait_for_rate_limit(self) -> None:
        """Sleep if needed to preserve at least `min_interval_s` between requests."""
        now = self._monotonic_fn()
        if self._last_request_at is not None and self.min_interval_s > 0:
            elapsed = now - self._last_request_at
            remaining = self.min_interval_s - elapsed
            if remaining > 0:
                self._sleep_fn(remaining)
                now = self._monotonic_fn()
        self._last_request_at = now

    def reverse(self, lat: float, lon: float) -> str | None:
        """Resolve `(lat, lon)` to a concise label, returning None on lookup failure."""
        cache_key = (round(lat, 5), round(lon, 5))  # ~1.1 m cache bucket
        if cache_key in self._cache:
            return self._cache[cache_key]

        self._wait_for_rate_limit()
        query = urllib.parse.urlencode(
            {
                "format": "jsonv2",
                "lat": f"{lat:.6f}",
                "lon": f"{lon:.6f}",
                "zoom": "18",
                "addressdetails": "1",
            }
        )
        url = f"{self.endpoint}?{query}"

        try:
            payload = self._fetch_fn(url)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError, OSError):
            # Do not crash batch updates when optional reverse-geocoding fails.
            self._cache[cache_key] = None
            return None

        label = format_nominatim_label(payload)
        self._cache[cache_key] = label
        return label

    def __call__(self, lat: float, lon: float) -> str | None:
        """Allow using an instance directly as a `(lat, lon) -> str | None` callable."""
        return self.reverse(lat, lon)
