

import logging
import re
from datetime import date
from typing import Any, Dict, List, Text
from urllib.parse import quote, quote_plus

from rasa_sdk import Action, FormValidationAction, Tracker
from rasa_sdk.events import (
    EventType,
    SlotSet,
    UserUtteranceReverted,
)
from rasa_sdk.executor import CollectingDispatcher

from . import api_clients
from .dates import nights_between, parse_trip_date
from .scoring import rank_options

logger = logging.getLogger(__name__)

TRANSPORT_MODES = ["train", "bus", "flight", "car"]

# indicative leg prices (EUR) for the demo ranking; prod would pull these
# per-route from Amadeus flight-offers.
INDICATIVE_PRICES = {"train": 89, "bus": 45, "flight": 120, "car": 95}

# 0-1 prior for how well each mode fits a sustainability preference - a strict
# user gets a small extra nudge towards rail.
MODE_PREFERENCE_FIT = {
    "strict": {"train": 0.9, "bus": 0.8, "ferry": 0.7, "car": 0.3, "flight": 0.1},
    "balanced": {"train": 0.8, "bus": 0.7, "ferry": 0.6, "car": 0.5, "flight": 0.4},
    "flexible": {"train": 0.6, "bus": 0.6, "ferry": 0.5, "car": 0.6, "flight": 0.6},
}


# max sensible distance per ground mode - nobody takes a coach Berlin->Sydney.
MODE_MAX_KM = {"train": 2500, "bus": 1500, "car": 2000, "flight": float("inf")}

# listed once so the reset action and the form stay in lockstep
TRIP_SLOTS = [
    "destination", "origin", "travel_date", "return_date",
    "budget", "sustainability_level",
]

# Sentinel for the return_date slot on a one-way trip: lets the required slot
# count as "filled" while meaning "no return".
ONE_WAY = "none"


def _return_date(tracker: Tracker):
    """Return the actual return date, or None for a one-way trip."""
    ret = _slot_or_none(tracker, "return_date")
    return None if (ret or "").strip().lower() == ONE_WAY else ret


def _slot_or_none(tracker: Tracker, name: Text) -> Any:
    value = tracker.get_slot(name)
    return value if value else None


def _viable_modes(distance_km: float) -> List[Text]:
    """Modes that make sense for the distance - no train across an ocean."""
    return [m for m in TRANSPORT_MODES if distance_km <= MODE_MAX_KM.get(m, float("inf"))]


def _next_step_buttons(exclude=None) -> List[Dict[Text, Text]]:
    """'What next?' quick-replies so results don't dead-end (logs showed users
    typing 'what else?' into a fallback). Drops whatever was just answered."""
    exclude = exclude or set()
    catalogue = [
        ("transport", {"title": "🚆 Compare transport", "payload": "/ask_transport_options"}),
        ("hotels", {"title": "🏨 Eco hotels", "payload": "/ask_eco_hotels"}),
        ("offsets", {"title": "🌱 Offset programmes", "payload": "/ask_offset_programmes"}),
        ("experiences", {"title": "🎭 Local experiences", "payload": "/ask_cultural_experiences"}),
        ("plan", {"title": "🧳 Plan another trip", "payload": "/plan_trip"}),
        ("human", {"title": "🤝 Talk to a human", "payload": "/request_human_advisor"}),
    ]
    return [btn for key, btn in catalogue if key not in exclude]


def _offer_next_steps(dispatcher: CollectingDispatcher, exclude=None) -> None:
    """Follow-up prompt as its own message so it lands after the cards."""
    dispatcher.utter_message(
        text="Anything else I can help with?",
        buttons=_next_step_buttons(exclude),
    )


# Each card gets a pressable link out to a well-known search page rather than a
# fake live booking engine - honest about the prototype, still useful.

def _transport_link(mode: str, origin: str, destination: str) -> str:
    if mode == "flight":
        return "https://www.google.com/travel/flights?q=" + quote_plus(
            f"flights from {origin} to {destination}"
        )
    if mode == "car":
        return f"https://www.google.com/maps/dir/{quote(origin)}/{quote(destination)}"
    # train / bus / ferry - Rome2Rio's /s/<from>/<to> URLs open straight to the route
    return f"https://www.rome2rio.com/s/{quote(origin)}/{quote(destination)}"


def _transport_cta(mode: str) -> str:
    return {"flight": "Find flights", "car": "Driving route"}.get(mode, "Book tickets")


def _hotel_link(name: str, city: str) -> str:
    return "https://www.booking.com/searchresults.html?ss=" + quote_plus(f"{name} {city}")


def _experience_link(name: str, city: str) -> str:
    return "https://www.getyourguide.com/s/?q=" + quote_plus(f"{name} {city}")


def _offset_link(name: str, registry: str) -> str:
    return "https://www.google.com/search?q=" + quote_plus(f"{name} {registry} carbon offset project")


class ValidateTripIntakeForm(FormValidationAction):


    def name(self) -> Text:
        return "validate_trip_intake_form"

    @staticmethod
    def _looks_like_payload(value: Any) -> bool:
        return isinstance(value, str) and value.strip().startswith("/")

    def validate_origin(self, slot_value, dispatcher, tracker, domain):
        # location-share now arrives as the geocoded city text, so it lands here
        # like any typed city; only reject leftover '/payload' taps
        if self._looks_like_payload(slot_value):
            dispatcher.utter_message(
                text="I couldn't read your location automatically - what city are you starting from?"
            )
            return {"origin": None}
        return {"origin": slot_value}

    def validate_destination(self, slot_value, dispatcher, tracker, domain):
        if self._looks_like_payload(slot_value):
            return {"destination": None}  # form re-asks cleanly
        return {"destination": slot_value}

    def validate_travel_date(self, slot_value, dispatcher, tracker, domain):
        # empty means the slot was just reset / not being filled yet, stay
        # silent; only complain about something the user actually typed
        if not slot_value:
            return {"travel_date": None}
        iso = parse_trip_date(str(slot_value))
        if not iso:
            dispatcher.utter_message(
                text="I need an exact departure date so the prices are real - "
                "e.g. 2026-07-15 or '15 July'. When do you leave?"
            )
            return {"travel_date": None}
        # departure must be today or later
        if iso < date.today().isoformat():
            dispatcher.utter_message(
                text=f"{iso} is already in the past - I can only plan trips from "
                "today onward. When are you actually leaving?"
            )
            return {"travel_date": None}
        return {"travel_date": iso}

    def validate_return_date(self, slot_value, dispatcher, tracker, domain):
        if not slot_value:
            return {"return_date": None}
        # "no return" fills the slot with the sentinel so the form completes
        if str(slot_value).strip().lower() in ("no return", "no", "one-way", "one way", "none"):
            return {"return_date": ONE_WAY}
        iso = parse_trip_date(str(slot_value))
        if not iso:
            dispatcher.utter_message(
                text="An exact return date too, please - e.g. 2026-07-19, "
                "or tap 'No return' for a one-way trip."
            )
            return {"return_date": None}
        depart = tracker.get_slot("travel_date")
        if depart and iso <= depart:
            dispatcher.utter_message(
                text=f"That return ({iso}) isn't after your departure ({depart}). "
                "When do you head back?"
            )
            return {"return_date": None}
        return {"return_date": iso}


class ActionCalculateCarbon(Action):

    def name(self) -> Text:
        return "action_calculate_carbon"

    def run(
        self,
        dispatcher: CollectingDispatcher,
        tracker: Tracker,
        domain: Dict[Text, Any],
    ) -> List[EventType]:
        origin = _slot_or_none(tracker, "origin") or next(
            tracker.get_latest_entity_values("origin"), None
        )
        destination = _slot_or_none(tracker, "destination") or next(
            tracker.get_latest_entity_values("destination"), None
        )

        if not origin or not destination:
            dispatcher.utter_message(
                text=(
                    "I'm happy to calculate that - I just need both ends of the "
                    "journey. Where are you travelling from, and to where?"
                )
            )
            return []

        distance = api_clients.lookup_distance_km(origin, destination)
        if distance is None:
            dispatcher.utter_message(
                text=(
                    f"I don't have {origin} -> {destination} in my route data, so "
                    "I can't give you reliable emission figures for it. Rather "
                    "than guess, I'd hand this to a human advisor who can work "
                    "the route out properly - want me to do that?"
                ),
                buttons=[
                    {"title": "🤝 Yes, connect me",
                     "payload": "/request_human_advisor"},
                    {"title": "No thanks",
                     "payload": "/deny"},
                ],
            )
            return []

        modes = _viable_modes(distance)
        results = []
        for mode in modes:
            est = api_clients.estimate_carbon(mode, distance)
            if est["kg_co2e"] is not None:
                results.append(est)

        if not results:
            dispatcher.utter_message(
                text="I couldn't reach the carbon service just now - please try again in a moment."
            )
            return []

        results.sort(key=lambda r: r["kg_co2e"])
        lowest = results[0]
        flight_only = len(results) == 1 and results[0]["transport_mode"] == "flight"
        lines = [
            f"Here's the footprint for {origin} -> {destination} (~{int(distance)} km), per passenger:"
        ]
        for r in results:
            # no green leaf on a flight, even if it's the lowest shown
            flag = " 🌿 lowest" if r is lowest and r["transport_mode"] != "flight" else ""
            lines.append(f"• {r['transport_mode'].title()}: ~{r['kg_co2e']} kg CO₂e{flag}")
        if flight_only:
            lines.append(
                "✈️ Only a flight is realistic over this distance - I'd pair it with an offset programme."
            )
        elif len(modes) < len(TRANSPORT_MODES):
            # to say why modes are missing rather than dropping them silently
            lines.append(
                "(I'm only showing modes that are realistic over this distance.)"
            )
        provenance = (
            "Figures from the Climatiq emission-factor database."
            if all(r["source"] == "climatiq" for r in results)
            else "Some figures are my own averaged EU estimates - the live service was unavailable, so treat them as indicative."
        )
        lines.append(provenance)

        # label + deep link so each card is pressable, not just informational
        for r in results:
            r["label"] = f"{r['transport_mode'].title()} {origin} -> {destination}"
            r["url"] = _transport_link(r["transport_mode"], str(origin), str(destination))
            r["cta"] = _transport_cta(r["transport_mode"])

        # structured comparison alongside the text for the colour-coded bars
        dispatcher.utter_message(
            text="\n".join(lines),
            custom={"type": "carbon_comparison", "options": results},
        )
        _offer_next_steps(dispatcher, exclude={"transport"})
        return [
            SlotSet("origin", str(origin)),
            SlotSet("destination", str(destination)),
        ]


class ActionFetchEcoHotels(Action):
    """Fetches certified accommodation, labelling provenance honestly."""

    def name(self) -> Text:
        return "action_fetch_eco_hotels"

    def run(self, dispatcher, tracker, domain) -> List[EventType]:
        destination = _slot_or_none(tracker, "destination") or next(
            tracker.get_latest_entity_values("destination"), None
        )
        if not destination:
            dispatcher.utter_message(
                text="Which city should I look for eco-certified stays in?"
            )
            return []

        # with dates, price the whole stay and search the real check-in/out window
        depart = _slot_or_none(tracker, "travel_date")
        ret = _return_date(tracker)  # None when one-way
        nights = nights_between(depart, ret) if depart and ret else None

        try:
            hotels = api_clients.fetch_hotels(destination, depart, ret)
        except Exception as exc:  # noqa: BLE001
            logger.error("Hotel fetch raised unexpectedly: %s", exc)
            hotels = []

        if not hotels:
            # explicit buttons, no yes/no - typed "yes" used to misfire into
            # unrelated responses; handover is one tap away in the next-steps set
            dispatcher.utter_message(
                text=(
                    f"I don't have verified eco-certified hotels for "
                    f"{destination} in my dataset yet - I'd rather say so than "
                    "point you at something I can't vouch for."
                )
            )
            _offer_next_steps(dispatcher, exclude={"hotels"})
            return []

        shown = hotels[:4]
        header = f"Eco-certified stays I'm confident about in {destination}"
        header += f" - {nights} nights ({depart} -> {ret}):" if nights else ":"
        lines = [header]
        for h in shown:
            certs = ", ".join(h.get("certifications") or []) or "no verified certification"
            per_night = h.get("price_per_night_eur")
            if per_night and nights:
                total = per_night * nights
                price = f"€{per_night}/night × {nights} = €{total}"
                h["nights"] = nights
                h["total_eur"] = total
            elif per_night:
                price = f"€{per_night}/night"
            else:
                price = "price on request"
            lines.append(f"• {h['name']} - {certs} - {price}")
            h["url"] = _hotel_link(h["name"], str(destination))
            h["cta"] = "Book stay"

        dispatcher.utter_message(
            text="\n".join(lines),
            custom={"type": "hotel_carousel", "hotels": shown},
        )
        _offer_next_steps(dispatcher, exclude={"hotels"})
        return [SlotSet("destination", str(destination))]


class ActionRankRecommendations(Action):

    def name(self) -> Text:
        return "action_rank_recommendations"

    def run(self, dispatcher, tracker, domain) -> List[EventType]:
        origin = _slot_or_none(tracker, "origin")
        destination = _slot_or_none(tracker, "destination")
        level = _slot_or_none(tracker, "sustainability_level") or "balanced"

        distance = (
            api_clients.lookup_distance_km(origin, destination)
            if origin and destination
            else None
        )
        if distance is None:
            dispatcher.utter_message(
                text=(
                    f"I've saved your trip details, but {origin} -> {destination} "
                    "isn't in my route-coverage data, so I can't calculate "
                    "trustworthy carbon figures for it - and I won't show numbers "
                    "I can't stand behind. This is exactly the kind of trip a "
                    "human advisor handles best."
                ),
                buttons=[
                    {"title": "🤝 Connect me to a human advisor",
                     "payload": "/request_human_advisor"},
                    {"title": "Try a different destination",
                     "payload": "/plan_trip"},
                ],
            )
            return []

        options = []
        fits = MODE_PREFERENCE_FIT.get(level, MODE_PREFERENCE_FIT["balanced"])
        # form collects validated ISO dates, so the live fare is for the actual
        # departure, priced round-trip when there's a return date
        depart = _slot_or_none(tracker, "travel_date")
        ret = _return_date(tracker)  # None when one-way
        round_trip = bool(ret)
        live_flight_price = api_clients.fetch_flight_price(
            origin, destination, depart, ret
        )
        for mode in _viable_modes(distance):
            est = api_clients.estimate_carbon(mode, distance)
            if est["kg_co2e"] is None:
                continue
            price = INDICATIVE_PRICES.get(mode)
            if price is not None and round_trip:
                price = price * 2  # there and back
            if mode == "flight" and live_flight_price is not None:
                price = live_flight_price  # Duffel fare already covers both legs
            options.append(
                {
                    "label": f"{mode.title()} {origin} -> {destination}",
                    "transport_mode": mode,
                    "kg_co2e": est["kg_co2e"],
                    "price_eur": price,
                    "preference_fit": fits.get(mode, 0.5),
                    "source": est["source"],
                }
            )

        ranked = rank_options(options, level)
        top = ranked[0]

        if depart and ret:
            trip_dates = f", {depart} -> {ret}"
        elif depart:
            trip_dates = f", {depart} (one-way)"
        else:
            trip_dates = ""
        trip_note = " - fares are round-trip" if round_trip else ""
        lines = [
            f"Ranked for your '{level}' preference ({origin} -> {destination}{trip_dates}){trip_note}:"
        ]
        band_emoji = {"green": "🟢", "amber": "🟠", "red": "🔴"}
        for opt in ranked:
            lines.append(
                f"{band_emoji[opt['carbon_band']]} {opt['label']} - "
                f"~{opt['kg_co2e']} kg CO₂e, ~€{opt['price_eur']} "
                f"(score {opt['eco_rank']}/100)"
            )
        if top["carbon_band"] != "green":
            # explicit high-emission alert (brief requires it) when even the best
            # option is carbon-heavy
            lines.append(
                "⚠️ Heads up: every option on this route is fairly "
                "carbon-intensive. Want me to show offset programmes for the remainder?"
            )

        for opt in ranked:
            opt["url"] = _transport_link(opt["transport_mode"], str(origin), str(destination))
            opt["cta"] = _transport_cta(opt["transport_mode"])

        dispatcher.utter_message(
            text="\n".join(lines),
            custom={"type": "ranked_results", "options": ranked},
        )
        # ranked list is the transport comparison, so steer follow-up elsewhere
        _offer_next_steps(dispatcher, exclude={"transport"})
        return []


class ActionFetchTransportOptions(Action):
    """Low-carbon ways to make the journey, greenest-first. Lighter cousin of
    the full ranking action - modes ordered by emissions, no price modelling."""

    def name(self) -> Text:
        return "action_fetch_transport_options"

    def run(self, dispatcher, tracker, domain) -> List[EventType]:
        origin = _slot_or_none(tracker, "origin") or next(
            tracker.get_latest_entity_values("origin"), None
        )
        destination = _slot_or_none(tracker, "destination") or next(
            tracker.get_latest_entity_values("destination"), None
        )
        if not origin or not destination:
            dispatcher.utter_message(
                text=(
                    "Tell me where you're travelling from and to, and I'll line "
                    "up the greenest ways to get there."
                )
            )
            return []

        distance = api_clients.lookup_distance_km(origin, destination)
        if distance is None:
            dispatcher.utter_message(
                text=(
                    f"I don't have {origin} -> {destination} in my route data, so "
                    "I can't compare transport emissions reliably. A human advisor "
                    "could map this one out - want me to connect you?"
                ),
                buttons=[
                    {"title": "🤝 Connect me", "payload": "/request_human_advisor"},
                    {"title": "No thanks", "payload": "/deny"},
                ],
            )
            return []

        modes = _viable_modes(distance)
        results = []
        for mode in modes:
            est = api_clients.estimate_carbon(mode, distance)
            if est["kg_co2e"] is not None:
                results.append(est)
        results.sort(key=lambda r: r["kg_co2e"])

        # a flight is never "greenest" - the leaf only goes to a genuine
        # low-carbon mode, so a flight-only route doesn't get greenwashed
        flight_only = len(results) == 1 and results[0]["transport_mode"] == "flight"
        lines = [f"Greenest ways from {origin} to {destination} (~{int(distance)} km):"]
        for i, r in enumerate(results):
            tag = " 🌿 greenest" if i == 0 and r["transport_mode"] != "flight" else ""
            lines.append(f"• {r['transport_mode'].title()}: ~{r['kg_co2e']} kg CO₂e{tag}")
            r["label"] = f"{r['transport_mode'].title()} {origin} -> {destination}"
            r["url"] = _transport_link(r["transport_mode"], str(origin), str(destination))
            r["cta"] = _transport_cta(r["transport_mode"])
        if flight_only:
            lines.append(
                "✈️ This route realistically needs a flight - there's no low-carbon "
                "ground option over this distance, so I'd pair it with an offset programme."
            )
        elif len(modes) < len(TRANSPORT_MODES):
            lines.append(
                "(Some modes are off the list - they aren't realistic over this distance.)"
            )
        dispatcher.utter_message(
            text="\n".join(lines),
            custom={"type": "carbon_comparison", "options": results},
        )
        _offer_next_steps(dispatcher, exclude={"transport"})
        return [SlotSet("origin", str(origin)), SlotSet("destination", str(destination))]


class ActionFetchOffsetProgrammes(Action):
    """Verified offset projects, with the honesty caveat the ethics literature
    demands - offsets complement, never replace, reduction."""

    def name(self) -> Text:
        return "action_fetch_offset_programmes"

    def run(self, dispatcher, tracker, domain) -> List[EventType]:
        try:
            programmes = api_clients.fetch_offset_programmes()
        except Exception as exc:  # noqa: BLE001
            logger.error("Offset fetch failed: %s", exc)
            dispatcher.utter_message(
                text="I couldn't load the offset catalogue just now - try again shortly."
            )
            return []

        lines = [
            "Verified offset programmes I'm comfortable recommending "
            "(Gold Standard / Verra registries only):"
        ]
        shown = programmes[:3]
        for p in shown:
            lines.append(
                f"• {p['name']} ({p['registry']}) - ~€{p['price_per_tonne_eur']}/tonne - {p['summary']}"
            )
            p["url"] = _offset_link(p["name"], p.get("registry", ""))
            p["cta"] = "Learn more"
        lines.append(
            "One honest note: offsets are a complement to flying less, not a "
            "substitute - reducing the emission beats compensating it."
        )
        dispatcher.utter_message(
            text="\n".join(lines),
            custom={"type": "offset_list", "programmes": shown},
        )
        _offer_next_steps(dispatcher, exclude={"offsets"})
        return []


class ActionFetchCulturalExperiences(Action):
    """Surfaces community-benefit experiences for the destination."""

    def name(self) -> Text:
        return "action_fetch_cultural_experiences"

    def run(self, dispatcher, tracker, domain) -> List[EventType]:
        destination = _slot_or_none(tracker, "destination") or next(
            tracker.get_latest_entity_values("destination"), None
        )
        if not destination:
            dispatcher.utter_message(
                text="Tell me the city and I'm finding experiences that put money into local hands."
            )
            return []

        experiences = api_clients.fetch_cultural_experiences(destination)
        if not experiences:
            dispatcher.utter_message(
                text=(
                    f"My curated list doesn't cover {destination} yet - I'd "
                    "rather say that than point you at generic tourist listings."
                )
            )
            _offer_next_steps(dispatcher, exclude={"experiences"})
            return []

        shown = experiences[:3]
        lines = [f"Community-positive experiences in {destination}:"]
        for e in shown:
            lines.append(f"• {e['name']} - {e['summary']} (≈€{e['price_eur']})")
            e["url"] = _experience_link(e["name"], str(destination))
            e["cta"] = "Book experience"
        dispatcher.utter_message(
            text="\n".join(lines),
            custom={"type": "experience_list", "experiences": shown},
        )
        _offer_next_steps(dispatcher, exclude={"experiences"})
        return []


class ActionDetectLocation(Action):
    """Captures a manual or GPS-shared location into the origin slot.

    Frontend posts GPS coords as message metadata; falls back to the typed city.
    """

    def name(self) -> Text:
        return "action_detect_location"

    def run(self, dispatcher, tracker, domain) -> List[EventType]:
        metadata = (tracker.latest_message or {}).get("metadata") or {}
        gps_city = metadata.get("resolved_city")  # frontend geocodes it via OpenCage
        typed_city = next(tracker.get_latest_entity_values("origin"), None)

        city = gps_city or typed_city
        if not city:
            dispatcher.utter_message(
                text=(
                    "I couldn't read a location from that. You can type your "
                    "city, or tap 'Share location' and I'm resolving it for you."
                )
            )
            return []

        dispatcher.utter_message(
            text=(
                f"Got it - I'm using {city} as your starting point for routes "
                "and emissions. (I'm only keeping this for the current session.)"
            )
        )
        return [SlotSet("origin", str(city))]


class ActionResetTrip(Action):
    """Wipes the trip slots so a new planning request starts fresh.

    Without this, 'Plan another trip' / 'Try a different destination' re-activates
    the form with every slot filled, instantly re-submits, and replays the same
    result (the Berlin -> Cologne dead-end loop from the logs).
    """

    def name(self) -> Text:
        return "action_reset_trip_slots"

    def run(self, dispatcher, tracker, domain) -> List[EventType]:
        # clear every trip slot except one supplied in the same breath -
        # "plan a trip to Porto" keeps Porto, bare "plan another trip" wipes all
        latest_entities = {
            e["entity"]: e["value"]
            for e in (tracker.latest_message or {}).get("entities", [])
        }
        # also clear the handover flag so a plan after a closed support session
        # starts clean (no lingering "escalated" state)
        return [SlotSet(slot, latest_entities.get(slot)) for slot in TRIP_SLOTS] + [
            SlotSet("handover_active", False)
        ]


class ActionStartWithDestination(Action):
    """Starts a fresh trip with the typed city as the destination.

    At the greeting a bare city is ambiguous (DIET may tag it origin or
    destination), so read it here and set destination explicitly, wiping the
    rest - kills the 'Munich -> Munich' / 'asks for the city again' bug.
    """

    def name(self) -> Text:
        return "action_start_with_destination"

    # words that mark a sentence rather than a bare "A to B" route
    _STOP = {"i", "want", "go", "going", "like", "plan", "show", "find", "need",
             "travel", "trip", "to", "a", "the", "my", "we", "let", "get", "please"}

    def _parse_route(self, text: str):
        """Clean 'A to B' (e.g. 'Berlin to Bonn') -> (origin, destination), else
        None. Kept strict - short sides, no verbs - so 'I want to go to Lisbon'
        isn't read as a route."""
        m = re.match(r"^\s*(?:from\s+)?(.+?)\s+to\s+(.+?)\s*$", text or "", re.I)
        if not m:
            return None
        a, b = m.group(1).strip(), m.group(2).strip()
        aw, bw = a.split(), b.split()
        if 1 <= len(aw) <= 2 and 1 <= len(bw) <= 2 and not (
            set(w.lower() for w in aw + bw) & self._STOP
        ):
            return a, b
        return None

    def run(self, dispatcher, tracker, domain) -> List[EventType]:
        msg = tracker.latest_message or {}
        text = (msg.get("text") or "").strip()
        dest_ent = next(tracker.get_latest_entity_values("destination"), None)
        orig_ent = next(tracker.get_latest_entity_values("origin"), None)

        events = [SlotSet(slot, None) for slot in TRIP_SLOTS]
        events.append(SlotSet("handover_active", False))

        route = self._parse_route(text)
        if dest_ent and orig_ent:
            # both named explicitly ("from Berlin to Amsterdam")
            events += [SlotSet("origin", orig_ent), SlotSet("destination", dest_ent)]
        elif route:
            # "Berlin to Bonn" - keep both so we don't re-ask for the origin
            events += [SlotSet("origin", route[0]), SlotSet("destination", route[1])]
        elif dest_ent:
            events.append(SlotSet("destination", dest_ent))
        elif orig_ent:
            # a lone city tagged 'origin' at the 'where to?' prompt is really the destination
            events.append(SlotSet("destination", orig_ent))
        elif text and not text.startswith("/"):
            events.append(SlotSet("destination", text))
        return events


class ActionHumanHandover(Action):
    """Packages the full context for the human advisor - the brief is explicit
    that the user must never have to repeat themselves."""

    def name(self) -> Text:
        return "action_human_handover"

    def run(self, dispatcher, tracker, domain) -> List[EventType]:
        # handover packet: slots plus a readable transcript of recent turns.
        # prod posts this to the advisor's ticketing webhook; here we log it and
        # ship it to the frontend so the banner can confirm what was shared.
        transcript = []
        for event in tracker.events[-30:]:
            if event.get("event") == "user" and event.get("text"):
                transcript.append({"who": "user", "text": event["text"]})
            elif event.get("event") == "bot" and event.get("text"):
                transcript.append({"who": "bot", "text": event["text"]})

        packet = {
            "conversation_id": tracker.sender_id,
            "slots": {
                "destination": tracker.get_slot("destination"),
                "origin": tracker.get_slot("origin"),
                "travel_date": tracker.get_slot("travel_date"),
                "budget": tracker.get_slot("budget"),
                "sustainability_level": tracker.get_slot("sustainability_level"),
            },
            "transcript": transcript,
        }
        logger.info("Handover packet prepared: %s", packet["conversation_id"])

        # push to the live-support relay so the traveller lands in the agent
        # console queue; if it's down, the log line above is the manual fallback
        # and the user still gets the confirmation message
        relayed = api_clients.notify_support_relay(packet)

        dispatcher.utter_message(
            custom={"type": "handover", "packet": packet, "live": relayed}
        )
        # deliberately NOT pausing the conversation: while support is live the
        # frontend routes every turn to the human and never calls the bot, so
        # pausing did nothing but leave the bot mute after the session closed
        return [SlotSet("handover_active", True)]


class ActionDefaultFallback(Action):
    """Two-stage clarification flow.

    Stage 1: revert the misunderstood turn, re-prompt with constrained buttons.
    Stage 2: if the next turn also falls through, escalate to human handover -
    a third guess helps nobody.
    """

    def name(self) -> Text:
        return "action_default_fallback"

    def run(self, dispatcher, tracker, domain) -> List[EventType]:
        attempts = float(tracker.get_slot("fallback_attempts") or 0)

        if attempts < 1:
            dispatcher.utter_message(response="utter_clarify_options")
            # revert the utterance so the failed turn doesn't pollute the
            # dialogue history TEDPolicy conditions on
            return [
                SlotSet("fallback_attempts", attempts + 1),
                UserUtteranceReverted(),
            ]

        dispatcher.utter_message(
            text=(
                "I'm clearly not understanding this well enough, and I'd rather "
                "bring in a person than keep guessing."
            )
        )
        handover_events = ActionHumanHandover().run(dispatcher, tracker, domain)
        dispatcher.utter_message(response="utter_handover_confirmed")
        return [SlotSet("fallback_attempts", 0)] + handover_events
