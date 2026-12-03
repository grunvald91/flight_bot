"""Provider-neutral search and display models. No passport or checkout payloads."""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Literal, Mapping

Mode = Literal["plane", "train", "bus", "suburban"]
Intent = Literal["tickets", "month", "abroad", "compare", "nearby"]
Provider = Literal["aviasales", "tutu"]
PriceScope = Literal["single", "party", "adult_seats", "unknown"]

MODES = {"avia": "plane", "railway": "train", "bus": "bus", "etrain": "suburban",
         "plane": "plane", "train": "train", "suburban": "suburban"}

@dataclass(frozen=True)
class SearchContext:
    owner_id: int
    chat_id: int
    intent: Intent
    mode: Mode | None
    origin: str
    destination: str | None = None
    destination_kind: Literal["city", "country", "any"] = "city"
    departure_day: date | None = None
    adults: int = 1
    children: int = 0
    infants: int = 0
    direct_only: bool = False

    def __post_init__(self):
        if self.intent not in {"tickets", "month", "abroad", "compare", "nearby"}:
            raise ValueError("Invalid search intent")
        if self.mode not in {"plane", "train", "bus", "suburban", None}:
            raise ValueError("Invalid transport")
        if not isinstance(self.origin, str) or not self.origin.strip():
            raise ValueError("Origin required")
        if self.destination_kind not in {"city", "country", "any"}:
            raise ValueError("Invalid destination type")
        if self.destination_kind != "any" and not self.destination:
            raise ValueError("Destination required")
        if self.destination_kind == "any" and self.destination:
            raise ValueError("Unexpected destination")
        if any(type(n) is not int or n < 0 for n in self.party) or not self.adults:
            raise ValueError("Invalid party")
        if sum(self.party) > (8 if self.mode == "bus" else 9):
            raise ValueError("Party too large")
        if self.mode == "plane" and self.infants > self.adults:
            raise ValueError("Invalid infant count")
        if self.mode in {"train", "suburban"} and (self.children or self.infants):
            raise ValueError("Unsupported child fare")
        if self.mode == "bus" and self.infants:
            raise ValueError("Unsupported infant fare")
        if self.intent in {"tickets", "nearby"} and self.mode is None:
            raise ValueError("Transport required")
        if self.intent in {"month", "abroad"} and self.mode != "plane":
            raise ValueError("Discovery is available for flights")
        if self.intent == "compare" and self.mode is not None:
            raise ValueError("Comparison must not preselect transport")
        if self.intent == "nearby" and not self.departure_day:
            raise ValueError("Anchor date required")

    @property
    def party(self):
        return self.adults, self.children, self.infants

    def belongs_to(self, owner_id: int, chat_id: int) -> bool:
        return (self.owner_id, self.chat_id) == (owner_id, chat_id)


def provider_for(ctx: SearchContext) -> Provider:
    """Choose one primary provider per action; no hidden double search."""
    if ctx.intent in {"month", "abroad"}:
        return "aviasales"
    if ctx.intent == "nearby" and ctx.mode == "plane":
        return "aviasales"
    if ctx.intent == "tickets" and ctx.mode == "plane" and ctx.departure_day is None:
        if ctx.party != (1, 0, 0):
            raise ValueError("Date required for group search")
        return "aviasales"
    if not ctx.departure_day or ctx.destination_kind != "city" or not ctx.destination:
        raise ValueError("Select city and date before searching live offers")
    return "tutu"


@dataclass(frozen=True)
class PriceQuote:
    amount: Decimal | None
    currency: str | None
    scope: PriceScope
    provider: Provider
    fetched_at: datetime
    preliminary: bool


@dataclass(frozen=True)
class Offer:
    """Display data only; source index identifies original server-side offer."""
    source_index: int
    mode: Mode
    provider: Provider
    price: PriceQuote
    origin: str
    destination: str
    departure: datetime | None
    arrival: datetime | None
    duration_min: int | None
    transfers: int | None
    carrier: str | None
    number: str | None


def _amount(value):
    if isinstance(value, bool):
        return None
    try:
        n = Decimal(str(value))
        return n if n.is_finite() and 0 < n <= 10_000_000 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _text(value):
    if isinstance(value, Mapping):
        value = next((value[k] for k in ("name", "city_name", "station_name", "city", "code")
                      if isinstance(value.get(k), str) and value[k].strip()), None)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _stamp(value):
    # Date-only cache records must not invent a midnight departure.
    if not isinstance(value, str) or len(value) < 16:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _checked_time(fetched_at):
    if not isinstance(fetched_at, datetime) or fetched_at.utcoffset() is None:
        raise ValueError("Fetch time must include timezone")
    return fetched_at.astimezone(timezone.utc)


def from_aviasales(row: Mapping, ctx: SearchContext, source_index: int, *, fetched_at: datetime) -> Offer:
    if ctx.mode != "plane":
        raise ValueError("Aviasales is flight discovery only")
    if ctx.party != (1, 0, 0) and ctx.intent == "tickets":
        raise ValueError("Do not display single price as group fare")
    if row.get("return_at") or row.get("return_date"):
        raise ValueError("Round trip not supported by this adapter")
    origin = _text(row.get("origin")) or ctx.origin
    destination = _text(row.get("destination")) or (ctx.destination if ctx.destination_kind == "city" else None)
    if not destination or origin != ctx.origin or (ctx.destination_kind == "city" and destination != ctx.destination):
        raise ValueError("Offer route mismatch")
    currency = _text(row.get("currency")) or "RUB"  # current client explicitly requests RUB
    if currency.upper() != "RUB":
        raise ValueError("Unexpected Aviasales currency")
    quote = PriceQuote(_amount(row.get("price", row.get("value"))), "RUB", "single",
                       "aviasales", _checked_time(fetched_at), True)
    return Offer(source_index, "plane", "aviasales", quote, origin, destination,
                 _stamp(row.get("departure_at") or row.get("depart_date")),
                 _stamp(row.get("arrival_at")), _count(row.get("duration")),
                 _count(row.get("transfers", row.get("number_of_changes"))),
                 _text(row.get("airline")), _text(row.get("flight_number")))


def from_tutu(row: Mapping, ctx: SearchContext, source_index: int, *, fetched_at: datetime) -> Offer:
    if ctx.mode is None or not ctx.destination or ctx.destination_kind != "city":
        raise ValueError("Select transport and concrete destination")
    legs = row.get("legs")
    if isinstance(legs, list) and len(legs) > 1:
        raise ValueError("Multi-leg offer needs itinerary-aware display")
    leg = _mapping(legs[0]) if isinstance(legs, list) and legs else {}
    raw_segments = leg.get("segments")
    segments = [_mapping(s) for s in raw_segments] if isinstance(raw_segments, list) else []
    first, last = (segments[0], segments[-1]) if segments else ({}, {})
    transfers = len(segments) - 1 if segments and all(segments) else None
    info = _mapping(row.get("price"))
    ref = _mapping(row.get("checkout_ref"))
    scope: PriceScope = "unknown"
    if ctx.mode == "suburban":
        scope = "single"
    elif ctx.mode == "train":
        scope = "adult_seats"
    elif ctx.party == (1, 0, 0):
        scope = "single"
    elif ctx.mode == "plane":
        if (ref.get("passengers_full"), ref.get("passengers_child", 0), ref.get("passengers_infant", 0)) != ctx.party:
            raise ValueError("Passenger count mismatch")
        scope = "party"
    elif ctx.mode == "bus":
        if (ref.get("passengers"), ref.get("passengers_adult"), ref.get("passengers_child")) != (sum(ctx.party), ctx.adults, ctx.children):
            raise ValueError("Passenger count mismatch")
        scope = "party"
    currency = _text(info.get("currency"))
    quote = PriceQuote(_amount(info.get("amount")), currency.upper() if currency else None,
                       scope, "tutu", _checked_time(fetched_at), False)
    carriers = row.get("carriers")
    carrier = ", ".join(filter(None, map(_text, carriers))) if isinstance(carriers, list) else ""
    number = first.get("voyage_no") or first.get("train_number") or row.get("number")
    if isinstance(number, int) and not isinstance(number, bool):
        number = str(number)
    return Offer(source_index, ctx.mode, "tutu", quote,
                 _text(first.get("from") or leg.get("from")) or ctx.origin,
                 _text(last.get("to") or leg.get("to")) or ctx.destination,
                 _stamp(first.get("departure_at") or leg.get("departure_at") or row.get("departure_at")),
                 _stamp(last.get("arrival_at") or leg.get("arrival_at") or row.get("arrival_at")),
                 _count(row.get("duration_min", leg.get("duration_min"))), transfers,
                 carrier or _text(first.get("carrier") or row.get("carrier")), _text(number))
