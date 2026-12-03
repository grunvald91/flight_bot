"""Validate the exact rail seat against a server-side Tutu seat map."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
import re


class RailSeatUnavailable(ValueError):
    pass


class RailBeddingUnverified(ValueError):
    """The provider does not expose a bedding selection/confirmation in MCP."""


_REF_FIELDS = (
    "offer_hash", "segment_hash", "train_number", "departure_at",
    "departure_geo_point_id", "arrival_geo_point_id",
    "departure_station_code", "arrival_station_code",
    "departure_geo_city_id", "arrival_geo_city_id", "search_id", "result_id", "card_id",
)
_REQUIRED = frozenset(_REF_FIELDS[:8])


def _id(value):
    """Compare zero-padded numeric identifiers without rewriting provider values."""
    text = str(value)
    if not re.fullmatch(r"[0-9]{1,4}", text) or int(text) < 1:
        raise RailSeatUnavailable("Invalid wagon or seat")
    return int(text)


def _fare_amount(value):
    try:
        price = Decimal(str(value))
    except InvalidOperation as exc:
        raise RailSeatUnavailable("Missing fare price") from exc
    if not price.is_finite() or not 0 < price < Decimal("10000000"):
        raise RailSeatUnavailable("Missing fare price")
    return format(price.normalize(), "f")


def _rail_time(value):
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise RailSeatUnavailable("Missing departure time") from exc


def _bedding_info(car):
    # BEDDING is a vehicle amenity, not confirmation that the selected fare
    # already includes linen or that the issuing cart has added it.
    codes = {entry.get("code") for entry in car.get("amenities", []) if isinstance(entry, dict)}
    return "available_not_confirmed" if "BEDDING" in codes else "not_reported"


def rail_seat_payload(offer, seatmap, car_number, seat_number, *, includes_bedding: bool):
    """Build a server-only rail offer and review facts; never reserves a seat."""
    if seatmap.get("seatmap_status") != "ok":
        raise RailSeatUnavailable("Provider did not return a seat map")
    expected_car, expected_seat = _id(car_number), _id(seat_number)
    cars = [c for c in seatmap.get("cars", []) if _id(c.get("car_number")) == expected_car]
    if len(cars) != 1:
        raise RailSeatUnavailable("Wagon is absent or ambiguous")
    car = cars[0]
    seats = [s for s in car.get("seats", []) if _id(s.get("number")) == expected_seat]
    if len(seats) != 1:
        raise RailSeatUnavailable("Seat is not confirmed available")
    seat = seats[0]
    groups = [g for g in car.get("seat_groups", []) if g.get("group_index") == seat.get("group_index")]
    if len(groups) != 1:
        raise RailSeatUnavailable("Fare group is absent or ambiguous")
    group = groups[0]
    if group.get("is_gender") or seat.get("gender") not in {"NO_GENDER", "MIXED"}:
        # A gender-specific compartment needs its own review and rules.
        raise RailSeatUnavailable("Seat has a compartment restriction")
    fares = [f for f in group.get("fares") or []
             if f.get("fare_type") == "REFUNDABLE" and not f.get("discounted")]
    if len(fares) != 1:
        raise RailSeatUnavailable("Refundable adult fare is absent or ambiguous")
    fare = fares[0]
    price = fare.get("price") or {}
    amount = _fare_amount(price.get("amount"))
    currency = price.get("currency")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise RailSeatUnavailable("Missing fare currency")
    bedding = _bedding_info(car)
    if includes_bedding:
        # The authoritative Tutu rail_offer schema has no ancillary/linen flag.
        raise RailBeddingUnverified("The provider has not confirmed linen in the payable order")
    ref = offer.get("checkout_ref") or {}
    clean = {k: ref[k] for k in _REF_FIELDS if k in ref and ref[k] is not None}
    if not _REQUIRED.issubset(clean):
        raise RailSeatUnavailable("Incomplete provider reference")
    segments = offer.get("legs") or []
    if len(segments) != 1 or len(segments[0].get("segments") or []) != 1:
        raise RailSeatUnavailable("Only one direct train")
    leg = segments[0]
    if _rail_time(leg.get("departure_at")) != _rail_time(clean["departure_at"]):
        raise RailSeatUnavailable("Train departure changed")
    if not leg.get("from") or not leg.get("to") or not leg.get("arrival_at"):
        raise RailSeatUnavailable("Missing route")
    _rail_time(leg["arrival_at"])
    clean.update(car_number=str(car["car_number"]), seat_numbers=[str(seat["number"])],
                 fare_type=fare["fare_type"])
    return {
        "rail_offer": clean,
        "review": {
            "from": leg["from"], "to": leg["to"], "departure_at": clean["departure_at"],
            "arrival_at": leg["arrival_at"], "train_number": clean["train_number"],
            "car_number": str(car["car_number"]), "seat_number": str(seat["number"]),
            "seat_type": seat.get("type"), "service_class": group.get("service_class"),
            "fare_type": fare["fare_type"], "bedding_status": bedding,
            # Seat map prices are for comparison; only the payable cart can confirm its total.
            "seat_price_amount": amount, "seat_price_currency": currency,
        },
    }


def _train_key(value):
    text = str(value).strip().upper()
    match = re.fullmatch(r"([0-9]{1,3})([А-ЯЁA-Z])", text)
    if not match:
        raise RailSeatUnavailable("Invalid train number")
    return str(int(match[1])) + match[2]


def _strict_departure(value, expected_day):
    departure = _rail_time(value)
    if departure.tzinfo is None or departure.date().isoformat() != expected_day:
        raise RailSeatUnavailable("Unexpected train departure date")
    from datetime import timedelta, timezone
    if departure <= datetime.now(timezone.utc) + timedelta(minutes=15):
        raise RailSeatUnavailable("Departure is too close or already passed")
    return departure


class AssistantRailQuotes:
    """One exact direct adult train seat, for the same protected quote workflow."""

    def __init__(self, sessions, search, seatmap):
        self.sessions, self.search_rail, self.seatmap = sessions, search, seatmap

    async def _resolve(self, query):
        origin, destination, day, train, wagon, seat = query
        expected = _train_key(train)
        answer = await self.search_rail(
            origin, destination, day, passengers=1, page_size=20, train_numbers=[train],
        )
        choices = []
        for offer in answer.get("offers", []):
            ref = offer.get("checkout_ref") or {}
            try:
                if _train_key(ref.get("train_number")) != expected:
                    continue
                _strict_departure(ref.get("departure_at"), day)
            except RailSeatUnavailable:
                continue
            if offer.get("details_ref"):
                choices.append(offer)
        if len(choices) != 1:
            raise RailSeatUnavailable("Train not unique, sold out, or departed")
        offer = choices[0]
        chart = await self.seatmap(offer["details_ref"], str(wagon))
        payload = rail_seat_payload(offer, chart, wagon, seat, includes_bedding=False)
        review = payload["review"]
        summary = {
            "transport": "rail",
            "from": review["from"], "to": review["to"], "departure_at": review["departure_at"],
            "arrival_at": review["arrival_at"], "price_amount": review["seat_price_amount"],
            "price_currency": review["seat_price_currency"], "service_class": review["service_class"],
            "fare_family": review["fare_type"], "train_number": review["train_number"],
            "car_number": review["car_number"], "seat_number": review["seat_number"],
            "seat_type": review["seat_type"], "bedding_status": review["bedding_status"],
            "price_note": "Цена места по схеме, без подтверждения окончательной суммы; итог у Туту",
            "segments": [{"from": review["from"], "to": review["to"], "flight": review["train_number"],
                          "departure_at": review["departure_at"], "arrival_at": review["arrival_at"]}],
        }
        return {"product_type": "rail", "checkout_ref": payload["rail_offer"],
                "offer_summary": summary, "search": list(query)}

    async def quote(self, browser_token, origin, destination, day, train, wagon, seat):
        from datetime import timezone
        from bot.services.assistant_pairing import _digest, _valid, _now, checkout_scope_condition
        from bot.services.assistant_quotes import validate_search, QUOTE_TTL
        from database.models import AssistantBrowserGrant, AssistantFlightQuote
        from sqlalchemy import select
        import secrets

        if not _valid(browser_token):
            raise PermissionError
        browser_hash = _digest("browser", browser_token)
        def grant():
            return select(AssistantBrowserGrant.telegram_id).where(
                AssistantBrowserGrant.browser_hash == browser_hash,
                checkout_scope_condition(_now()),
                AssistantBrowserGrant.telegram_id.is_not(None), AssistantBrowserGrant.expires_at > _now(),
            )
        async with self.sessions() as s:
            owner = await s.scalar(grant())
            if owner is None:
                raise PermissionError
        args = validate_search(origin, destination, day, today=datetime.now(timezone.utc).date())
        _train_key(train)
        _id(wagon)
        _id(seat)
        payload = await self._resolve([*args, train.strip().upper(), wagon, seat])
        qid = secrets.token_urlsafe(24)
        async with self.sessions.begin() as s:
            if await s.scalar(grant()) != owner:
                raise PermissionError
            s.add(AssistantFlightQuote(id=qid, browser_hash=browser_hash,
                                       payload=payload, expires_at=_now()+QUOTE_TTL))
        return {"quote_id": qid, **payload["offer_summary"]}

    async def reprice(self, payload):
        current = await self._resolve(payload["search"])
        old = {k:v for k,v in payload["offer_summary"].items() if k != "price_amount"}
        latest = {k:v for k,v in current["offer_summary"].items() if k != "price_amount"}
        return current if old == latest else None
