"""tests/test_actions.py

I'm unit-testing the two modules that carry the business logic - scoring and
the API clients - with mocked HTTP throughout, so the suite runs offline and
in CI. For each external call I'm covering the three cases the brief asks
for: success, failure (API down), and an edge case (unknown input).

Running with:  python -m pytest tests/ -v
"""

import json
from datetime import date
from unittest import mock

import pytest

from actions import api_clients
from actions.dates import nights_between, parse_trip_date
from actions.scoring import band_for, rank_options



# Scoring


def _sample_options():
    return [
        {"label": "Train", "kg_co2e": 23.0, "price_eur": 89, "preference_fit": 0.9},
        {"label": "Flight", "kg_co2e": 167.0, "price_eur": 120, "preference_fit": 0.1},
        {"label": "Bus", "kg_co2e": 44.5, "price_eur": 45, "preference_fit": 0.8},
    ]


def test_strict_user_gets_train_first():
    # I'm checking that a strict sustainability preference ranks the
    # lowest-carbon mode on top regardless of price.
    ranked = rank_options(_sample_options(), "strict")
    assert ranked[0]["label"] == "Train"
    assert ranked[-1]["label"] == "Flight"


def test_flexible_user_weights_price_heavily():
    # With a flexible preference the cheap bus should beat the train.
    ranked = rank_options(_sample_options(), "flexible")
    assert ranked[0]["label"] == "Bus"


def test_unknown_preference_falls_back_to_balanced():
    # Edge case: a garbage preference level must not crash the ranking.
    ranked = rank_options(_sample_options(), "ultra-mega-green")
    assert len(ranked) == 3
    assert all("eco_rank" in o for o in ranked)


def test_missing_carbon_is_penalised_not_crashing():
    # An option with unknown emissions must never rank first and never raise.
    # (My first version asserted it ranks dead last, but that was wrong: a
    # flight that's worst on every dimension can legitimately score lower.)
    opts = _sample_options() + [{"label": "Mystery", "kg_co2e": None, "price_eur": 10}]
    ranked = rank_options(opts, "strict")
    assert ranked[0]["label"] != "Mystery"
    assert any(o["label"] == "Mystery" for o in ranked)


def test_band_thresholds():
    assert band_for(0.9) == "green"
    assert band_for(0.5) == "amber"
    assert band_for(0.1) == "red"


# Climatiq client


def test_carbon_success_path(monkeypatch):
    # I'm simulating a healthy Climatiq response and asserting the figure
    # comes through tagged with its live provenance.
    monkeypatch.setenv("CLIMATIQ_API_KEY", "test-key")
    fake = mock.Mock()
    fake.json.return_value = {"co2e": 22.94}
    fake.raise_for_status.return_value = None
    with mock.patch.object(api_clients.requests, "post", return_value=fake):
        result = api_clients.estimate_carbon("train", 655)
    assert result["kg_co2e"] == 22.9
    assert result["source"] == "climatiq"


def test_carbon_api_failure_uses_fallback(monkeypatch):
    # Failure case: the request raises, and I'm expecting a clearly-labelled
    # fallback estimate instead of an exception.
    monkeypatch.setenv("CLIMATIQ_API_KEY", "test-key")
    with mock.patch.object(
        api_clients.requests,
        "post",
        side_effect=api_clients.requests.RequestException("boom"),
    ):
        result = api_clients.estimate_carbon("train", 655)
    assert result["source"] == "fallback"
    assert result["kg_co2e"] == pytest.approx(0.035 * 655, rel=0.01)


def test_carbon_unknown_mode_is_honest(monkeypatch):
    # Edge case: an unsupported transport mode returns None rather than a
    # made-up number - my anti-greenwashing rule in miniature.
    monkeypatch.delenv("CLIMATIQ_API_KEY", raising=False)
    result = api_clients.estimate_carbon("zeppelin", 500)
    assert result["kg_co2e"] is None
    assert result["source"] == "unknown_mode"


def test_carbon_no_key_uses_fallback(monkeypatch):
    monkeypatch.delenv("CLIMATIQ_API_KEY", raising=False)
    result = api_clients.estimate_carbon("bus", 100)
    assert result["source"] == "fallback"


# Hotels client


def test_hotels_curated_fallback_without_credentials(monkeypatch):
    # With no Amadeus credentials I'm expecting the curated dataset only.
    monkeypatch.delenv("AMADEUS_CLIENT_ID", raising=False)
    monkeypatch.delenv("AMADEUS_CLIENT_SECRET", raising=False)
    hotels = api_clients.fetch_hotels("Amsterdam")
    assert len(hotels) >= 1
    assert all(h["city"] == "Amsterdam" for h in hotels)
    assert all(h.get("certifications") for h in hotels)


def test_hotels_unknown_city_returns_empty(monkeypatch):
    # Edge case: a city outside the dataset returns [] so the action can
    # offer a human handover instead of inventing recommendations.
    monkeypatch.delenv("AMADEUS_CLIENT_ID", raising=False)
    hotels = api_clients.fetch_hotels("Atlantis")
    assert hotels == []


def test_hotels_amadeus_failure_degrades_to_curated(monkeypatch):
    # Failure case: auth succeeds but the hotel endpoint dies - the user
    # still gets my verified list.
    monkeypatch.setenv("AMADEUS_CLIENT_ID", "id")
    monkeypatch.setenv("AMADEUS_CLIENT_SECRET", "secret")
    auth_resp = mock.Mock()
    auth_resp.json.return_value = {"access_token": "tok"}
    auth_resp.raise_for_status.return_value = None
    with mock.patch.object(api_clients.requests, "post", return_value=auth_resp), \
         mock.patch.object(
             api_clients.requests,
             "get",
             side_effect=api_clients.requests.RequestException("down"),
         ):
        hotels = api_clients.fetch_hotels("Vienna")
    assert any(h["name"] == "Boutiquehotel Stadthalle" for h in hotels)


# Distance + curated datasets


def test_distance_is_symmetric():
    assert api_clients.lookup_distance_km("Berlin", "Amsterdam") == \
           api_clients.lookup_distance_km("Amsterdam", "Berlin") == 655


def test_distance_unknown_route_returns_none(monkeypatch):
    # With no geocoding key, a city outside my coord table can't be resolved,
    # so the route stays unknown (and the action offers a human handover).
    monkeypatch.delenv("OPENCAGE_API_KEY", raising=False)
    api_clients._COORDS_CACHE.clear()
    assert api_clients.lookup_distance_km("Berlin", "Ulaanbaatar") is None


def test_offset_programmes_are_registry_backed():
    # I'm asserting every offset entry names a registry - no anonymous offsets.
    for p in api_clients.fetch_offset_programmes():
        assert p["registry"]


# Duffel client (primary hotel source since the Amadeus sunset)


def test_hotels_duffel_success_merges_with_certified(monkeypatch):
    # I'm simulating a healthy Duffel Stays response and asserting that my
    # certified curated hotels still lead the list, with the live result
    # appended as explicitly unverified.
    monkeypatch.setenv("DUFFEL_API_KEY", "duffel_test_x")
    monkeypatch.delenv("AMADEUS_CLIENT_ID", raising=False)
    fake = mock.Mock()
    fake.raise_for_status.return_value = None
    fake.json.return_value = {
        "data": {"results": [{"accommodation": {"name": "Generic Canal Inn"}}]}
    }
    with mock.patch.object(api_clients.requests, "post", return_value=fake):
        hotels = api_clients.fetch_hotels("Amsterdam")
    assert hotels[0]["source"] == "curated_verified"
    generic = next(h for h in hotels if h["name"] == "Generic Canal Inn")
    assert generic["source"] == "duffel_unverified"
    assert generic["certifications"] == []


def test_hotels_duffel_failure_falls_through_to_curated(monkeypatch):
    # Failure case: Duffel errors out and no Amadeus creds exist - I'm
    # expecting the curated dataset, never an exception.
    monkeypatch.setenv("DUFFEL_API_KEY", "duffel_test_x")
    monkeypatch.delenv("AMADEUS_CLIENT_ID", raising=False)
    with mock.patch.object(
        api_clients.requests, "post",
        side_effect=api_clients.requests.RequestException("down"),
    ):
        hotels = api_clients.fetch_hotels("Vienna")
    assert any(h["name"] == "Boutiquehotel Stadthalle" for h in hotels)


def test_hotels_duffel_skips_unknown_city(monkeypatch):
    # Edge case: I have no coordinates for the city, so I'm not calling
    # Duffel at all and the curated chain returns empty honestly.
    monkeypatch.setenv("DUFFEL_API_KEY", "duffel_test_x")
    monkeypatch.delenv("AMADEUS_CLIENT_ID", raising=False)
    assert api_clients.fetch_hotels("Atlantis") == []




def test_relay_full_lifecycle():
    # I'm walking the whole journey in one test: handover arrives -> appears
    # in the agent queue with context -> agent claims -> both sides exchange
    # messages with cursor-based polling -> close emits the system line.
    from support.relay import app, _CONVERSATIONS
    _CONVERSATIONS.clear()
    c = app.test_client()

    packet = {
        "conversation_id": "web-test1",
        "slots": {"destination": "Lisbon", "budget": "500-1500"},
        "transcript": [{"who": "user", "text": "plan me a trip"}],
    }
    assert c.post("/handover", json=packet).status_code == 200

    queue = c.get("/conversations").get_json()
    assert queue[0]["id"] == "web-test1" and queue[0]["status"] == "waiting"
    assert queue[0]["destination"] == "Lisbon"

    detail = c.get("/conversations/web-test1").get_json()
    assert detail["transcript"][0]["text"] == "plan me a trip"

    c.post("/conversations/web-test1/claim")
    c.post("/messages", json={"conversation_id": "web-test1", "who": "user", "text": "hello?"})
    c.post("/messages", json={"conversation_id": "web-test1", "who": "agent", "text": "Hi! I have your full context."})

    fresh = c.get("/messages/web-test1?since=-1").get_json()
    assert [m["who"] for m in fresh["messages"]] == ["user", "agent"]
    # I'm checking the cursor works: polling from the last seq returns nothing new.
    last = fresh["messages"][-1]["seq"]
    assert c.get(f"/messages/web-test1?since={last}").get_json()["messages"] == []

    c.post("/conversations/web-test1/close")
    closed = c.get(f"/messages/web-test1?since={last}").get_json()
    assert closed["status"] == "closed"
    assert closed["messages"][0]["who"] == "system"


def test_relay_rejects_malformed_message():
    from support.relay import app
    c = app.test_client()
    assert c.post("/messages", json={"who": "user"}).status_code == 400
    assert c.post("/handover", json={}).status_code == 400


def test_handover_notify_failure_is_nonfatal(monkeypatch):
    # Failure case: the relay is down - I'm expecting False, never a raise.
    with mock.patch.object(
        api_clients.requests, "post",
        side_effect=api_clients.requests.RequestException("relay down"),
    ):
        assert api_clients.notify_support_relay({"conversation_id": "x"}) is False


# Duffel flight pricing


def test_flight_price_success(monkeypatch):
    monkeypatch.setenv("DUFFEL_API_KEY", "duffel_test_x")
    fake = mock.Mock()
    fake.raise_for_status.return_value = None
    fake.json.return_value = {"data": {"offers": [
        {"total_amount": "142.50"}, {"total_amount": "98.20"},
    ]}}
    with mock.patch.object(api_clients.requests, "post", return_value=fake):
        price = api_clients.fetch_flight_price("Berlin", "Lisbon", "2026-07-12")
    assert price == 98.20  # I'm expecting the cheapest offer.


def test_flight_price_unknown_city_or_no_key(monkeypatch):
    monkeypatch.delenv("DUFFEL_API_KEY", raising=False)
    assert api_clients.fetch_flight_price("Berlin", "Lisbon", "2026-07-12") is None
    monkeypatch.setenv("DUFFEL_API_KEY", "duffel_test_x")
    assert api_clients.fetch_flight_price("Berlin", "Atlantis", "2026-07-12") is None


# Haversine distance fallback (fixes the Berlin->Sydney dead-end)

def test_distance_matrix_still_wins_for_known_routes():
    # Known routes must keep their curated value, not the geo estimate.
    assert api_clients.lookup_distance_km("Berlin", "Amsterdam") == 655


def test_distance_haversine_fallback_for_unlisted_route():
    # Berlin->Sydney isn't in the matrix; the great-circle estimate should
    # land near the real ~16,000 km.
    d = api_clients.lookup_distance_km("Berlin", "Sydney")
    assert d is not None and 15500 < d < 16500


def test_distance_none_when_city_truly_unknown(monkeypatch):
    # A city in neither matrix nor coord table, with no geocoding key, still
    # returns None so the action can offer the human-handover fallback.
    monkeypatch.delenv("OPENCAGE_API_KEY", raising=False)
    api_clients._COORDS_CACHE.clear()
    assert api_clients.lookup_distance_km("Atlantis", "Berlin") is None


def test_iata_resolved_via_places_api_for_unmapped_city(monkeypatch):
    # A city outside the static CITY_IATA table is resolved through Duffel's
    # Places API, then used in the (round-trip) offer request.
    monkeypatch.setenv("DUFFEL_API_KEY", "duffel_test_x")
    api_clients._IATA_CACHE.clear()

    def fake_get(url, **kwargs):
        m = mock.Mock()
        m.raise_for_status.return_value = None
        m.json.return_value = {"data": [{"type": "airport", "iata_code": "CGN", "name": "Cologne Bonn"}]}
        return m

    captured = {}

    def fake_post(url, **kwargs):
        captured.update(kwargs.get("json", {}))
        m = mock.Mock()
        m.raise_for_status.return_value = None
        m.json.return_value = {"data": {"offers": [{"total_amount": "150.00"}]}}
        return m

    with mock.patch.object(api_clients.requests, "get", side_effect=fake_get), \
         mock.patch.object(api_clients.requests, "post", side_effect=fake_post):
        # Cologne -> Places API (CGN); Lisbon -> static table (LIS, no API call).
        price = api_clients.fetch_flight_price("Cologne", "Lisbon", "2026-07-15")

    assert api_clients._IATA_CACHE.get("cologne") == "CGN"
    assert captured["data"]["slices"][0]["origin"] == "CGN"
    assert price == 150.0


def test_distance_resolved_via_geocoding_for_unmapped_city(monkeypatch):
    # A city not in CITY_COORDS gets geocoded via OpenCage, so the route still
    # yields a (great-circle) distance instead of dead-ending.
    monkeypatch.setenv("OPENCAGE_API_KEY", "oc_x")
    api_clients._COORDS_CACHE.clear()

    def fake_get(url, **kwargs):
        m = mock.Mock()
        m.raise_for_status.return_value = None
        m.json.return_value = {"results": [{"geometry": {"lat": 3.15, "lng": 101.7}}]}
        return m

    with mock.patch.object(api_clients.requests, "get", side_effect=fake_get):
        # Kuala Lumpur isn't in CITY_COORDS; Berlin is. Expect a long-haul distance.
        d = api_clients.lookup_distance_km("Kuala Lumpur", "Berlin")
    assert d is not None and d > 9000


# Rich transcript flow to customer service (buttons included)


def test_relay_rich_transcript_with_buttons():
    from support.relay import app, _CONVERSATIONS
    _CONVERSATIONS.clear()
    c = app.test_client()
    c.post("/handover", json={"conversation_id": "rt1", "slots": {"destination": "Sydney"}, "transcript": []})
    rich = [
        {"kind": "bot", "text": "Where to?"},
        {"kind": "buttons_offered", "buttons": [{"title": "Amsterdam", "payload": "Amsterdam"}]},
        {"kind": "user", "text": "Sydney"},
    ]
    r = c.post("/transcript", json={"conversation_id": "rt1", "transcript": rich})
    assert r.get_json()["entries"] == 3
    detail = c.get("/conversations/rt1").get_json()
    assert len(detail["rich_transcript"]) == 3
    # the buttons-offered entry must survive so debug mode can show it
    assert any(e["kind"] == "buttons_offered" for e in detail["rich_transcript"])


def test_relay_transcript_requires_id():
    from support.relay import app
    assert app.test_client().post("/transcript", json={}).status_code == 400


# Date parsing (Wave B - exact dates so prices reflect the real trip)

def test_parse_exact_dates():
    t = date(2026, 6, 17)
    assert parse_trip_date("2026-07-15", t) == "2026-07-15"
    assert parse_trip_date("15 July", t) == "2026-07-15"
    assert parse_trip_date("July 15", t) == "2026-07-15"
    assert parse_trip_date("15/07/2026", t) == "2026-07-15"
    # A month that has already passed this year rolls to next year.
    assert parse_trip_date("5 January", t) == "2027-01-05"


def test_parse_rejects_vague_or_range_dates():
    # The whole point: vague input is refused so the form re-asks for an exact day.
    assert parse_trip_date("mid July") is None
    assert parse_trip_date("12-16 August") is None
    assert parse_trip_date("summer") is None
    assert parse_trip_date("next week") is None
    assert parse_trip_date("") is None
    assert parse_trip_date("31 February") is None  # invalid calendar day


def test_nights_between_counts_and_rejects_bad_order():
    assert nights_between("2026-07-15", "2026-07-19") == 4
    assert nights_between("2026-07-19", "2026-07-15") is None  # return before depart
    assert nights_between("2026-07-15", "2026-07-15") is None  # zero nights


def test_flight_price_roundtrip_builds_two_slices(monkeypatch):
    # With a return date I expect a 2-slice (round-trip) Duffel request, and the
    # cheapest offer returned. This is what makes the fare cover both legs.
    monkeypatch.setenv("DUFFEL_API_KEY", "duffel_test_x")
    captured = {}
    fake = mock.Mock()
    fake.raise_for_status.return_value = None
    fake.json.return_value = {"data": {"offers": [{"total_amount": "210.00"}]}}

    def capture_post(url, **kwargs):
        captured.update(kwargs.get("json", {}))
        return fake

    with mock.patch.object(api_clients.requests, "post", side_effect=capture_post):
        price = api_clients.fetch_flight_price("Berlin", "Lisbon", "2026-07-15", "2026-07-19")

    slices = captured["data"]["slices"]
    assert len(slices) == 2
    assert (slices[0]["origin"], slices[0]["destination"]) == ("BER", "LIS")
    assert (slices[1]["origin"], slices[1]["destination"]) == ("LIS", "BER")
    assert slices[1]["departure_date"] == "2026-07-19"
    assert price == 210.0


def test_flight_price_oneway_when_no_return(monkeypatch):
    monkeypatch.setenv("DUFFEL_API_KEY", "duffel_test_x")
    captured = {}
    fake = mock.Mock()
    fake.raise_for_status.return_value = None
    fake.json.return_value = {"data": {"offers": [{"total_amount": "99.00"}]}}

    def capture_post(url, **kwargs):
        captured.update(kwargs.get("json", {}))
        return fake

    with mock.patch.object(api_clients.requests, "post", side_effect=capture_post):
        api_clients.fetch_flight_price("Berlin", "Lisbon", "2026-07-15")
    assert len(captured["data"]["slices"]) == 1
