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
