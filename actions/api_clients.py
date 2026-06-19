"""api_clients.py

All outbound HTTP calls live here, kept out of actions.py so conversation
logic stays clean and tests can monkeypatch these functions easily. Every
client degrades gracefully: on a failed call or missing key it falls back to
the curated local dataset and tags the result as an estimate, so the user
never sees a stack trace or an invented number.
"""

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

CLIMATIQ_URL = "https://api.climatiq.io/data/v1/estimate"
AMADEUS_AUTH_URL = "https://test.api.amadeus.com/v1/security/oauth2/token"
DUFFEL_STAYS_URL = "https://api.duffel.com/stays/search"
AMADEUS_HOTEL_URL = (
    "https://test.api.amadeus.com/v1/reference-data/locations/hotels/by-city"
)

MOCK_DATA_DIR = Path(__file__).parent / "mock_data"

# Rough emission factors (kg CO2e per passenger-km), local fallback so a
# Climatiq outage doesn't block the carbon comparison.
# Source: Climatiq open emission-factor DB, averaged EU values.
FALLBACK_EMISSION_FACTORS = {
    "flight": 0.255,
    "train": 0.035,
    "bus": 0.068,
    "car": 0.171,
    "ferry": 0.115,
}

# Transport modes mapped to Climatiq activity IDs. Flight handled separately:
# Climatiq splits flights into short-haul (<3700 km) and long-haul (>3700 km)
# factors. The old distance_na flight ID returned no_emission_factors_found,
# so flights silently fell back to the estimate every time.
CLIMATIQ_ACTIVITY_IDS = {
    "train": "passenger_train-route_type_international_rail-fuel_source_na",
    "bus": "passenger_vehicle-vehicle_type_coach-fuel_source_na-distance_na-engine_size_na",
    "car": "passenger_vehicle-vehicle_type_car-fuel_source_na-engine_size_na-vehicle_age_na-vehicle_weight_na",
    "ferry": "passenger_ferry-route_type_foot_passenger-fuel_source_na",
}

FLIGHT_HAUL_THRESHOLD_KM = 3700


def _climatiq_activity_id(mode: str, distance_km: float) -> Optional[str]:
    """Resolve the Climatiq activity ID, picking the right flight haul band."""
    if mode == "flight":
        haul = (
            "short_haul_lt_3700km"
            if distance_km < FLIGHT_HAUL_THRESHOLD_KM
            else "long_haul_gt_3700km"
        )
        return (
            "passenger_flight-route_type_international-aircraft_type_na-"
            f"distance_{haul}-class_economy-rf_included"
        )
    return CLIMATIQ_ACTIVITY_IDS.get(mode)


def _load_mock(filename: str) -> Any:
    """Read a curated JSON dataset from disk."""
    path = MOCK_DATA_DIR / filename
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def estimate_carbon(
    transport_mode: str, distance_km: float, timeout: int = 6
) -> Dict[str, Any]:
    """Climatiq CO2e estimate for one journey leg.

    Returns a dict: kg_co2e, source ("climatiq" | "fallback"), transport_mode,
    distance_km. Never raises - a failed call just switches source to the local
    emission factors.
    """
    api_key = os.getenv("CLIMATIQ_API_KEY")
    mode = transport_mode.lower().strip()
    activity_id = _climatiq_activity_id(mode, distance_km)

    if api_key and activity_id:
        try:
            payload = {
                "emission_factor": {
                    "activity_id": activity_id,
                    "data_version": "^21",
                },
                "parameters": {"passengers": 1, "distance": distance_km,
                               "distance_unit": "km"},
            }
            resp = requests.post(
                CLIMATIQ_URL,
                json=payload,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            return {
                "kg_co2e": round(float(data["co2e"]), 1),
                "source": "climatiq",
                "transport_mode": mode,
                "distance_km": distance_km,
            }
        except (requests.RequestException, KeyError, ValueError) as exc:
            # drop through to the labelled fallback rather than failing
            logger.warning("Climatiq call failed, using fallback factors: %s", exc)

    factor = FALLBACK_EMISSION_FACTORS.get(mode)
    if factor is None:
        return {
            "kg_co2e": None,
            "source": "unknown_mode",
            "transport_mode": mode,
            "distance_km": distance_km,
        }
    return {
        "kg_co2e": round(factor * distance_km, 1),
        "source": "fallback",
        "transport_mode": mode,
        "distance_km": distance_km,
    }


def _amadeus_token(timeout: int = 6) -> Optional[str]:
    """Exchange Amadeus sandbox credentials for a bearer token."""
    client_id = os.getenv("AMADEUS_CLIENT_ID")
    client_secret = os.getenv("AMADEUS_CLIENT_SECRET")
    if not client_id or not client_secret:
        return None
    try:
        resp = requests.post(
            AMADEUS_AUTH_URL,
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        return resp.json().get("access_token")
    except requests.RequestException as exc:
        logger.warning("Amadeus auth failed: %s", exc)
        return None


def _tag_unverified(name: str, city: str, local_for_city: list, source: str) -> Dict[str, Any]:
    """Anti-greenwashing rule in one place: a live result inherits
    certifications only if it matches the curated verified list by name,
    otherwise it's tagged unverified with a deliberately modest score."""
    cert_match = next(
        (c for c in local_for_city if c["name"].lower() == name.lower()), None
    )
    return cert_match or {
        "name": name,
        "city": city.title(),
        "certifications": [],
        "eco_score": 40,
        "price_per_night_eur": None,
        "source": source,
    }


def _fetch_hotels_duffel(
    city: str,
    local_for_city: list,
    check_in: Optional[str] = None,
    check_out: Optional[str] = None,
    timeout: int = 8,
) -> Optional[List[Dict[str, Any]]]:
    """Query Duffel Stays (test mode). Primary live source now that Amadeus is
    sunsetting its self-service portal (keys die 17 July 2026). A free
    duffel_test_ key returns realistic sandbox data.

    TODO: re-check request shape against https://duffel.com/docs/api/stays
    before the demo - sandbox APIs move fields between versions.
    """
    api_key = os.getenv("DUFFEL_API_KEY")
    if not api_key:
        return None
    coords = {h["city"].lower(): h.get("coords") for h in _load_mock("eco_hotels.json")}
    latlng = coords.get(city.lower().strip())
    if not latlng:
        return None  # don't guess coordinates for unknown cities
    try:
        resp = requests.post(
            DUFFEL_STAYS_URL,
            json={
                "data": {
                    "location": {
                        "radius": 5,
                        "geographic_coordinates": {
                            "latitude": latlng[0],
                            "longitude": latlng[1],
                        },
                    },
                    # real stay window if known, else a short default so the
                    # sandbox still returns something
                    "check_in_date": check_in or "2026-08-01",
                    "check_out_date": check_out or "2026-08-03",
                    "rooms": 1,
                    "guests": [{"type": "adult"}],
                }
            },
            headers={
                "Authorization": f"Bearer {api_key}",
                "Duffel-Version": "v2",
                "Content-Type": "application/json",
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        results = resp.json().get("data", {}).get("results", [])[:5]
        merged = [
            _tag_unverified(
                (r.get("accommodation") or {}).get("name", "Unknown hotel"),
                city,
                local_for_city,
                "duffel_unverified",
            )
            for r in results
        ]
        certified_names = {h["name"].lower() for h in local_for_city}
        return local_for_city + [
            m for m in merged if m["name"].lower() not in certified_names
        ]
    except (requests.RequestException, KeyError, ValueError) as exc:
        logger.warning("Duffel stays fetch failed: %s", exc)
        return None


def fetch_hotels(
    city: str,
    check_in: Optional[str] = None,
    check_out: Optional[str] = None,
    timeout: int = 6,
) -> List[Dict[str, Any]]:
    """Fetch hotels through a provider chain, degrading honestly at each step:
    Duffel Stays (free test mode) -> legacy Amadeus (until its 17 July 2026
    shutdown) -> curated certified dataset.

    Results are enriched with eco-certification data from the local dataset -
    no free API exposes certifications reliably.
    """
    eco_hotels = _load_mock("eco_hotels.json")
    local_for_city = [
        h for h in eco_hotels if h["city"].lower() == city.lower().strip()
    ]

    # Provider 1 - Duffel (primary)
    duffel_result = _fetch_hotels_duffel(
        city, local_for_city, check_in, check_out, timeout=timeout + 2
    )
    if duffel_result is not None:
        return duffel_result

    # Provider 2 - Amadeus (legacy; only useful for keys issued before the
    # portal shutdown. Remove this block after July 2026.)
    token = _amadeus_token(timeout=timeout)
    if token:
        try:
            # skip the live call when there's no known IATA city code rather
            # than sending a bad request
            iata = {h["city"].lower(): h.get("iata") for h in eco_hotels}.get(
                city.lower().strip()
            )
            if iata:
                resp = requests.get(
                    AMADEUS_HOTEL_URL,
                    params={"cityCode": iata},
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=timeout,
                )
                resp.raise_for_status()
                live = resp.json().get("data", [])[:5]
                certified_names = {h["name"].lower() for h in local_for_city}
                merged = [
                    _tag_unverified(
                        h.get("name", "Unknown hotel").title(),
                        city,
                        local_for_city,
                        "amadeus_unverified",
                    )
                    for h in live
                ]
                # certified options always come first
                return local_for_city + [
                    m for m in merged if m["name"].lower() not in certified_names
                ]
        except requests.RequestException as exc:
            logger.warning("Amadeus hotel fetch failed, using curated data: %s", exc)

    return local_for_city


def fetch_offset_programmes() -> List[Dict[str, Any]]:
    """Offset programmes from the curated dataset. No reliable free API exists
    for verified offset registries, so this is a hand-checked list (Gold
    Standard / Verra projects) versioned in the repo.
    """
    return _load_mock("offset_programmes.json")


def fetch_cultural_experiences(city: str) -> List[Dict[str, Any]]:
    """Community-benefit experiences for a city, filtered case-insensitively."""
    experiences = _load_mock("cultural_experiences.json")
    return [e for e in experiences if e["city"].lower() == city.lower().strip()]


def lookup_distance_km(origin: str, destination: str) -> Optional[float]:
    """Approximate city-to-city distance from a local matrix.

    Production would call OpenRouteService here (2,000 free requests/day); a
    pre-computed matrix keeps the demo deterministic and avoids burning quota
    during rasa test core runs.
    """
    matrix = _load_mock("distance_matrix.json")
    o = origin.lower().strip()
    d = destination.lower().strip()
    hit = matrix.get(f"{o}|{d}") or matrix.get(f"{d}|{o}")
    if hit:
        return hit
    # Matrix miss: great-circle estimate from each city's coordinates (static
    # table, or geocoding as fallback) so any real city gets a distance - and
    # therefore a carbon figure - instead of a dead end.
    oc = _resolve_coords(origin)
    dc = _resolve_coords(destination)
    if oc and dc:
        return _haversine_km(oc, dc)
    return None


# ---------------------------------------------------------------------------
# Live support relay + flight pricing
# ---------------------------------------------------------------------------

DUFFEL_OFFER_REQUESTS_URL = "https://api.duffel.com/air/offer_requests"

# Known cities -> IATA codes, so flight-offer requests skip a geocoding
# round-trip for the common routes.
CITY_IATA = {
    "berlin": "BER", "munich": "MUC", "hamburg": "HAM", "frankfurt": "FRA",
    "amsterdam": "AMS", "lisbon": "LIS", "copenhagen": "CPH", "vienna": "VIE",
    "prague": "PRG", "paris": "CDG", "barcelona": "BCN", "porto": "OPO",
}

DUFFEL_PLACES_URL = "https://api.duffel.com/places/suggestions"

# cache resolved IATA codes for the action-server's lifetime - a repeated
# route shouldn't re-hit the API
_IATA_CACHE: Dict[str, Optional[str]] = {}


def _resolve_iata(city: str, timeout: int = 6) -> Optional[str]:
    """City name -> IATA code. Static table first (no API call for common
    cities), then Duffel's Places API for anything else - so flight pricing
    works for any city, not just a hardcoded dozen."""
    if not city:
        return None
    key = city.lower().strip()
    if key in CITY_IATA:
        return CITY_IATA[key]
    if key in _IATA_CACHE:
        return _IATA_CACHE[key]
    api_key = os.getenv("DUFFEL_API_KEY")
    if not api_key:
        return None
    try:
        resp = requests.get(
            DUFFEL_PLACES_URL,
            params={"query": city},
            headers={"Authorization": f"Bearer {api_key}", "Duffel-Version": "v2"},
            timeout=timeout,
        )
        resp.raise_for_status()
        places = resp.json().get("data", [])
        # Prefer a metropolitan city code (covers all its airports); otherwise
        # take the first airport that has a code.
        chosen = next(
            (p.get("iata_code") for p in places
             if p.get("type") == "city" and p.get("iata_code")), None
        ) or next((p.get("iata_code") for p in places if p.get("iata_code")), None)
        _IATA_CACHE[key] = chosen
        return chosen
    except (requests.RequestException, KeyError, ValueError) as exc:
        logger.warning("Duffel places lookup failed for %s: %s", city, exc)
        return None


def notify_support_relay(packet: Dict[str, Any], timeout: int = 4) -> bool:
    """Push the handover packet to the live-support relay so the conversation
    shows up in the agent console queue. Failure is non-fatal: the user still
    gets the handover confirmation and the packet stays in the action server
    log as a manual fallback."""
    base = os.getenv("SUPPORT_RELAY_URL", "http://localhost:5056")
    try:
        resp = requests.post(f"{base}/handover", json=packet, timeout=timeout)
        resp.raise_for_status()
        return True
    except requests.RequestException as exc:
        logger.warning("Support relay unreachable, handover logged only: %s", exc)
        return False


def fetch_flight_price(
    origin_city: str,
    destination_city: str,
    departure_date: str,
    return_date: Optional[str] = None,
    timeout: int = 10,
) -> Optional[float]:
    """Cheapest economy fare on the route via Duffel's Offers API (test mode),
    in EUR or None. A return_date requests a round-trip (two slices) so the
    price covers both legs - what the traveller actually pays. None just means
    ranking falls back to the indicative price; never a crash, never a guess
    shown as live data.

    TODO: re-check request shape against
    https://duffel.com/docs/api/offer-requests before the live demo.
    """
    api_key = os.getenv("DUFFEL_API_KEY")
    o = _resolve_iata(origin_city, timeout=timeout)
    d = _resolve_iata(destination_city, timeout=timeout)
    if not api_key or not o or not d or not departure_date:
        return None
    slices = [{"origin": o, "destination": d, "departure_date": departure_date}]
    if return_date:
        # return leg - makes the quote a real round-trip fare
        slices.append({"origin": d, "destination": o, "departure_date": return_date})
    try:
        resp = requests.post(
            DUFFEL_OFFER_REQUESTS_URL,
            params={"return_offers": "true"},
            json={
                "data": {
                    "slices": slices,
                    "passengers": [{"type": "adult"}],
                    "cabin_class": "economy",
                }
            },
            headers={
                "Authorization": f"Bearer {api_key}",
                "Duffel-Version": "v2",
                "Content-Type": "application/json",
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        offers = resp.json().get("data", {}).get("offers", [])
        amounts = [float(of["total_amount"]) for of in offers if of.get("total_amount")]
        return round(min(amounts), 2) if amounts else None
    except (requests.RequestException, KeyError, ValueError) as exc:
        logger.warning("Duffel flight offers failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Geographic distance fallback
# ---------------------------------------------------------------------------
import math as _math

# Small world-cities coordinate table (lat, lon): the curated set plus common
# global destinations, so most routes resolve even when the pre-computed
# matrix doesn't list them.
CITY_COORDS = {
    "berlin": (52.52, 13.405), "munich": (48.137, 11.575),
    "hamburg": (53.551, 9.993), "frankfurt": (50.110, 8.682),
    "amsterdam": (52.370, 4.895), "lisbon": (38.722, -9.139),
    "copenhagen": (55.676, 12.568), "vienna": (48.208, 16.374),
    "prague": (50.075, 14.437), "paris": (48.857, 2.352),
    "barcelona": (41.385, 2.173), "porto": (41.158, -8.629),
    "madrid": (40.417, -3.703), "rome": (41.902, 12.496),
    "london": (51.507, -0.128), "dublin": (53.350, -6.260),
    # More German cities - the logs showed Cologne/Bonn dead-ending because
    # they were missing, leaving the Haversine fallback nothing to use.
    "cologne": (50.938, 6.960), "bonn": (50.737, 7.098),
    "dusseldorf": (51.228, 6.773), "düsseldorf": (51.228, 6.773),
    "stuttgart": (48.776, 9.183), "leipzig": (51.340, 12.373),
    "nuremberg": (49.452, 11.077), "dresden": (51.051, 13.738),
    "hannover": (52.376, 9.732), "bremen": (53.079, 8.802),
    # ...and the rest of Europe's common destinations
    "brussels": (50.850, 4.352), "zurich": (47.377, 8.542),
    "geneva": (46.204, 6.143), "milan": (45.464, 9.190),
    "venice": (45.441, 12.316), "florence": (43.770, 11.256),
    "naples": (40.852, 14.268), "athens": (37.984, 23.728),
    "warsaw": (52.230, 21.012), "krakow": (50.065, 19.945),
    "budapest": (47.498, 19.040), "stockholm": (59.329, 18.069),
    "oslo": (59.914, 10.752), "helsinki": (60.170, 24.938),
    "edinburgh": (55.953, -3.188), "manchester": (53.481, -2.243),
    "lyon": (45.764, 4.836), "marseille": (43.297, 5.370),
    "nice": (43.710, 7.262), "seville": (37.389, -5.984),
    "valencia": (39.470, -0.376), "luxembourg": (49.612, 6.132),
    "sydney": (-33.869, 151.209), "tokyo": (35.690, 139.692),
    "new york": (40.713, -74.006), "bangkok": (13.756, 100.502),
    "cape town": (-33.925, 18.424), "reykjavik": (64.147, -21.942),
    "marrakesh": (31.630, -7.981), "toronto": (43.653, -79.383),
    "singapore": (1.352, 103.820), "dubai": (25.205, 55.271),
    "los angeles": (34.052, -118.244), "istanbul": (41.008, 28.978),
}


def _haversine_km(a: tuple, b: tuple) -> float:
    """Great-circle distance between two (lat, lon) points in km."""
    r = 6371.0
    lat1, lon1, lat2, lon2 = map(_math.radians, (a[0], a[1], b[0], b[1]))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = _math.sin(dlat / 2) ** 2 + _math.cos(lat1) * _math.cos(lat2) * _math.sin(dlon / 2) ** 2
    return round(r * 2 * _math.asin(_math.sqrt(h)))


OPENCAGE_GEOCODE_URL = "https://api.opencagedata.com/geocode/v1/json"
_COORDS_CACHE: Dict[str, Optional[tuple]] = {}


def _resolve_coords(city: str, timeout: int = 6) -> Optional[tuple]:
    """City name -> (lat, lon). Static table first (no API call for curated
    cities), then OpenCage forward-geocoding as fallback, so distances - and
    therefore carbon estimates - work for any real city."""
    if not city:
        return None
    key = city.lower().strip()
    if key in CITY_COORDS:
        return CITY_COORDS[key]
    if key in _COORDS_CACHE:
        return _COORDS_CACHE[key]
    api_key = os.getenv("OPENCAGE_API_KEY")
    if not api_key:
        return None
    try:
        resp = requests.get(
            OPENCAGE_GEOCODE_URL,
            params={"q": city, "key": api_key, "limit": 1, "no_annotations": 1},
            timeout=timeout,
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
        coords = None
        if results:
            g = results[0]["geometry"]
            coords = (g["lat"], g["lng"])
        _COORDS_CACHE[key] = coords
        return coords
    except (requests.RequestException, KeyError, ValueError) as exc:
        logger.warning("OpenCage geocode failed for %s: %s", city, exc)
        return None
