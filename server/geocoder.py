"""Reverse geocoding utilities for WhereIsTur.

Determines (city, state_code) from temporary GPS coordinates.
Precise coordinates are never persisted or logged.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

import aiohttp

US_STATES: dict[str, str] = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI",
    "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME",
    "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE",
    "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH",
    "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX",
    "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}

STATE_CODES = set(US_STATES.values())

# Representative cities for fast offline fallback: (lat, lng, city, state_code)
_KNOWN_CITIES: list[tuple[float, float, str, str]] = [
    (39.1157, -77.5636, "Leesburg", "VA"),
    (38.9586, -77.3570, "Reston", "VA"),
    (39.0438, -77.4874, "Ashburn", "VA"),
    (38.7509, -77.4753, "Manassas", "VA"),
    (38.8816, -77.0910, "Arlington", "VA"),
    (38.8048, -77.0469, "Alexandria", "VA"),
    (38.8462, -77.3064, "Fairfax", "VA"),
    (37.5407, -77.4360, "Richmond", "VA"),
    (36.8508, -76.2859, "Norfolk", "VA"),
    (36.8529, -75.9780, "Virginia Beach", "VA"),
    (38.0293, -78.4767, "Charlottesville", "VA"),
    (37.2710, -79.9414, "Roanoke", "VA"),
    (39.0840, -77.1528, "Rockville", "MD"),
    (38.9847, -77.0947, "Bethesda", "MD"),
    (39.4143, -77.4105, "Frederick", "MD"),
    (39.2904, -76.6122, "Baltimore", "MD"),
    (38.9784, -76.4922, "Annapolis", "MD"),
    (39.4562, -77.9639, "Martinsburg", "WV"),
    (39.3292, -77.7389, "Harpers Ferry", "WV"),
    (38.3498, -81.6326, "Charleston", "WV"),
    (39.6295, -79.9559, "Morgantown", "WV"),
    (38.9072, -77.0369, "Washington", "DC"),
    (40.7128, -74.0060, "New York", "NY"),
    (34.0522, -118.2437, "Los Angeles", "CA"),
    (37.7749, -122.4194, "San Francisco", "CA"),
    (41.8781, -87.6298, "Chicago", "IL"),
    (29.7604, -95.3698, "Houston", "TX"),
    (30.2672, -97.7431, "Austin", "TX"),
    (25.7617, -80.1918, "Miami", "FL"),
    (33.7490, -84.3880, "Atlanta", "GA"),
    (47.6062, -122.3321, "Seattle", "WA"),
    (42.3601, -71.0589, "Boston", "MA"),
    (39.9526, -75.1652, "Philadelphia", "PA"),
    (39.7392, -104.9903, "Denver", "CO"),
    (33.4484, -112.0740, "Phoenix", "AZ"),
]

# Approximate US state bounding boxes for offline fallback: (min_lat, max_lat, min_lng, max_lng, code)
# Ordered smaller/specific regions first to reduce overlap ambiguity.
_STATE_BOXES: list[tuple[float, float, float, float, str]] = [
    (38.79, 39.00, -77.12, -76.91, "DC"),
    (38.80, 39.72, -79.49, -75.05, "MD"),
    (37.20, 40.64, -82.64, -77.72, "WV"),
    (36.54, 39.47, -83.68, -75.24, "VA"),
    (38.45, 39.84, -75.79, -75.05, "DE"),
    (38.93, 41.36, -75.56, -73.89, "NJ"),
    (41.15, 42.02, -71.86, -71.12, "RI"),
    (40.98, 42.05, -73.73, -71.78, "CT"),
    (41.24, 42.89, -73.51, -69.93, "MA"),
    (39.72, 42.27, -80.52, -74.69, "PA"),
    (40.50, 45.02, -79.76, -71.86, "NY"),
    (42.73, 45.02, -73.44, -71.46, "VT"),
    (42.70, 45.31, -72.56, -70.61, "NH"),
    (43.06, 47.46, -71.08, -66.95, "ME"),
    (33.84, 36.59, -84.32, -75.46, "NC"),
    (32.03, 35.22, -83.35, -78.54, "SC"),
    (30.36, 35.00, -85.61, -80.84, "GA"),
    (24.52, 31.00, -87.63, -80.03, "FL"),
    (34.98, 36.68, -90.31, -81.65, "TN"),
    (36.50, 39.15, -89.57, -81.96, "KY"),
    (38.40, 42.33, -84.82, -80.52, "OH"),
    (37.77, 41.76, -88.10, -84.78, "IN"),
    (41.70, 48.31, -90.42, -82.41, "MI"),
    (36.97, 42.51, -91.51, -87.02, "IL"),
    (42.49, 47.08, -92.89, -86.25, "WI"),
    (43.50, 49.38, -97.24, -89.49, "MN"),
    (40.38, 43.50, -96.64, -90.14, "IA"),
    (35.99, 40.61, -95.77, -89.10, "MO"),
    (33.00, 36.50, -94.62, -89.64, "AR"),
    (28.93, 33.02, -94.04, -88.82, "LA"),
    (30.17, 35.01, -91.66, -88.10, "MS"),
    (30.22, 35.01, -88.47, -84.89, "AL"),
    (25.84, 36.50, -106.65, -93.51, "TX"),
    (33.62, 37.00, -103.00, -94.43, "OK"),
    (36.99, 40.00, -102.05, -94.59, "KS"),
    (40.00, 43.00, -104.05, -95.31, "NE"),
    (42.48, 45.95, -104.06, -96.44, "SD"),
    (45.94, 49.00, -104.05, -96.55, "ND"),
    (44.36, 49.00, -116.05, -104.04, "MT"),
    (40.99, 45.01, -111.06, -104.05, "WY"),
    (36.99, 41.00, -109.06, -102.04, "CO"),
    (31.33, 37.00, -109.05, -103.00, "NM"),
    (31.33, 37.00, -114.82, -109.04, "AZ"),
    (37.00, 42.00, -114.05, -109.04, "UT"),
    (41.99, 49.00, -117.24, -111.04, "ID"),
    (35.00, 42.00, -120.01, -114.04, "NV"),
    (32.53, 42.01, -124.48, -114.13, "CA"),
    (41.99, 46.29, -124.57, -116.46, "OR"),
    (45.54, 49.00, -124.85, -116.92, "WA"),
    (51.21, 71.39, -179.15, -129.97, "AK"),
    (18.91, 22.24, -160.25, -154.81, "HI"),
]


@dataclass(frozen=True)
class GeoRegion:
    city: str
    state_code: str

    @property
    def label(self) -> str:
        return f"{self.city}, {self.state_code}" if self.city else self.state_code


def normalize_state(state_value: Optional[str]) -> Optional[str]:
    """Normalize a US state name or 2-letter abbreviation to uppercase 2-letter code."""
    if not state_value:
        return None
    cleaned = state_value.strip()
    upper = cleaned.upper()
    if upper in STATE_CODES:
        return upper
    return US_STATES.get(cleaned.lower())


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(d_lng / 2) ** 2
    )
    return 2 * r * math.asin(math.sqrt(a))


def offline_reverse_geocode(lat: float, lng: float) -> Optional[GeoRegion]:
    """Fallback reverse geocoder using known cities and US state bounding boxes."""
    best_city: Optional[tuple[float, str, str]] = None
    for c_lat, c_lng, city, state_code in _KNOWN_CITIES:
        dist = _haversine_km(lat, lng, c_lat, c_lng)
        if dist <= 35.0 and (best_city is None or dist < best_city[0]):
            best_city = (dist, city, state_code)

    if best_city is not None:
        return GeoRegion(city=best_city[1], state_code=best_city[2])

    for min_lat, max_lat, min_lng, max_lng, code in _STATE_BOXES:
        if min_lat <= lat <= max_lat and min_lng <= lng <= max_lng:
            return GeoRegion(city="Nearby Area", state_code=code)

    return None


async def reverse_geocode(
    lat: float,
    lng: float,
    session: Optional[aiohttp.ClientSession] = None,
    use_network: bool = True,
) -> Optional[GeoRegion]:
    """Resolve (lat, lng) to a GeoRegion(city, state_code).

    Attempts Nominatim first when use_network=True, falling back to offline US lookup.
    Coordinates are never stored or logged.
    """
    if use_network and session is not None:
        try:
            url = "https://nominatim.openstreetmap.org/reverse"
            params = {
                "format": "jsonv2",
                "lat": f"{lat:.4f}",
                "lon": f"{lng:.4f}",
                "zoom": "10",
                "addressdetails": "1",
            }
            headers = {"User-Agent": "WhereIsTur/1.0 (https://whereistur.com)"}
            timeout = aiohttp.ClientTimeout(total=1.0)
            async with session.get(url, params=params, headers=headers, timeout=timeout) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    addr = data.get("address", {})
                    country_code = (addr.get("country_code") or "").lower()
                    if country_code == "us":
                        state_code = normalize_state(
                            addr.get("state") or addr.get("ISO3166-2-lvl4", "").replace("US-", "")
                        )
                        city = (
                            addr.get("city")
                            or addr.get("town")
                            or addr.get("village")
                            or addr.get("hamlet")
                            or addr.get("county")
                            or "Nearby Area"
                        )
                        if state_code:
                            return GeoRegion(city=city, state_code=state_code)
        except Exception:
            # Fall back to offline lookup silently without logging coordinates.
            pass

    return offline_reverse_geocode(lat, lng)
