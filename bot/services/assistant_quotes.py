"""Short-lived, server-sourced air quotes for a paired assistant browser."""
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
import secrets

from sqlalchemy import delete, or_, select

from bot.services.assistant_pairing import _digest, _now, _valid, checkout_scope_condition
from database.models import AssistantBrowserGrant, AssistantFlightQuote

QUOTE_TTL = timedelta(minutes=8)
_MAX_QUOTES = 8
_ALLOWED_REF = {
    "offer_hash", "departure_geo_city_id", "arrival_geo_city_id", "departure_at",
    "service_class", "passengers_full", "passengers_child", "passengers_infant",
    "card_id", "result_id", "departure_avia_id", "arrival_avia_id",
}


def _label(value, limit=120):
    if isinstance(value, dict):
        value = value.get("name") or value.get("city") or value.get("code")
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("Invalid text")
    if re.search(r"[\x00-\x1f\x7f]", value):
        raise ValueError("Invalid characters")
    return value.strip()


def _iso(value):
    value = _label(value, 40)
    parsed = datetime.fromisoformat(value)
    if "T" not in value:
        raise ValueError("Missing departure time")
    return value, parsed


def _route(name):
    name = _label(name, 70)
    if not all(c.isalpha() or c in " .-’'()" for c in name):
        raise ValueError("Enter a city or airport name")
    return name


def validate_search(origin, destination, departure_date, *, today):
    origin, destination = _route(origin), _route(destination)
    if origin.casefold() == destination.casefold():
        raise ValueError("Departure and destination must differ")
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", departure_date):
        raise ValueError("Invalid date")
    when = date.fromisoformat(departure_date)
    if not today <= when <= today + timedelta(days=365):
        raise ValueError("Date outside booking range")
    return origin, destination, departure_date


def normalize_offer(offer, expected_day):
    """Project only booking fields from Tutu, never echo arbitrary content."""
    ref = offer["checkout_ref"]
    if (ref.get("product_type") or ref.get("transport") or "avia") != "avia":
        raise ValueError("Only flights")
    if ref.get("is_multi_pnr") or ref.get("checkout_parts") or ref.get("is_round_trip") or ref.get("return_departure_at"):
        raise ValueError("Only one-way single bookings")
    for key, expected in (("passengers_full", 1), ("passengers_child", 0), ("passengers_infant", 0)):
        value = ref.get(key, expected)
        if type(value) not in {int, str} or str(value) != str(expected):
            raise ValueError("Only one adult")
    legs = offer["legs"]
    if not isinstance(legs, list) or len(legs) != 1:
        raise ValueError("Only one-way tickets")
    segments = legs[0]["segments"]
    if not isinstance(segments, list) or not 1 <= len(segments) <= 6:
        raise ValueError("Missing flight legs")
    from bot.services.purchase_followup import flight_airports
    out = []
    for segment in segments:
        departure, _ = _iso(segment["departure_at"])
        arrival, _ = _iso(segment["arrival_at"])
        out.append({
            **flight_airports(segment),
            "from": _label(segment["from"]),
            "to": _label(segment["to"]),
            "flight": _label(segment.get("voyage_no") or segment.get("flight_number"), 30),
            "carrier": _label(segment.get("carrier") or segment.get("airline") or "—"),
            "departure_at": departure,
            "arrival_at": arrival,
        })
    departure, instant = _iso(ref["departure_at"])
    first, first_instant = _iso(out[0]["departure_at"])
    if first_instant != instant or first[:10] != expected_day:
        raise ValueError("Offer belongs to another departure")
    for before, after in zip(out, out[1:]):
        if datetime.fromisoformat(before["arrival_at"]) > datetime.fromisoformat(after["departure_at"]):
            raise ValueError("Inconsistent connection")
    price = offer["price"]
    amount = Decimal(str(price["amount"]))
    currency = _label(price.get("currency") or "RUB", 3)
    if not amount.is_finite() or not 0 < amount < Decimal("10000000") or not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Invalid price")
    clean = {k: v for k, v in ref.items() if k in _ALLOWED_REF and v is not None}
    for key in ("offer_hash", "departure_geo_city_id", "arrival_geo_city_id"):
        if not clean.get(key):
            raise ValueError("Missing provider identifier")
    if len(json.dumps(clean, ensure_ascii=False)) > 4096:
        raise ValueError("Provider reference too large")
    service_class = _label(ref.get("service_class") or "Y", 12)
    variants = offer.get("variants") or []
    conditions = variants[0].get("conditions") or {} if variants else {}
    fare = conditions.get("fare_family")
    if fare is not None:
        fare = _label(fare)
    encoded_terms = json.dumps(conditions, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(encoded_terms) > 8192:
        raise ValueError("Provider fare rules too large")
    fare_hash = hashlib.sha256(encoded_terms.encode()).hexdigest()
    summary = {
        "from": out[0]["from"], "to": out[-1]["to"], "departure_at": departure,
        "arrival_at": out[-1]["arrival_at"], "price_amount": format(amount.normalize(), "f"),
        "price_currency": currency, "service_class": service_class, "fare_family": fare, "segments": out,
    }
    payload = {"checkout_ref": clean, "offer_summary": summary, "fare_hash": fare_hash}
    search_url = ref.get("search_results_url") or offer.get("search_results_url")
    if isinstance(search_url, str) and len(search_url) <= 3000:
        payload["manual_search_url"] = search_url
    return payload


class AssistantQuotes:
    def __init__(self, sessions, search_avia, clock=_now):
        self.sessions, self.search_avia, self.clock = sessions, search_avia, clock

    def _active(self, browser_hash, now):
        return select(AssistantBrowserGrant.telegram_id).where(
            AssistantBrowserGrant.browser_hash == browser_hash,
            AssistantBrowserGrant.telegram_id.is_not(None),
            checkout_scope_condition(now), AssistantBrowserGrant.expires_at > now,
        )

    async def search(self, browser_token, origin, destination, departure_date):
        if not _valid(browser_token):
            raise PermissionError
        browser_hash = _digest("browser", browser_token)
        async with self.sessions() as s:
            owner = await s.scalar(self._active(browser_hash, self.clock()))
        if owner is None:
            raise PermissionError
        args = validate_search(origin, destination, departure_date, today=self.clock().date())
        provider = await self.search_avia(*args, adults=1, page_size=20)
        expires_at = self.clock() + QUOTE_TTL
        visible = []
        async with self.sessions.begin() as s:
            # The search may have been running while the owner revoked the grant.
            if await s.scalar(self._active(browser_hash, self.clock())) != owner:
                raise PermissionError
            await s.execute(delete(AssistantFlightQuote).where(or_(
                AssistantFlightQuote.receipt_expires_at <= self.clock(),
                (AssistantFlightQuote.receipt_expires_at.is_(None)) & (AssistantFlightQuote.expires_at <= self.clock()),
            )))
            for offer in (provider.get("offers") or [])[:20]:
                try:
                    payload = normalize_offer(offer, departure_date)
                except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
                    continue
                payload["search"] = list(args)
                quote_id = secrets.token_urlsafe(24)
                s.add(AssistantFlightQuote(id=quote_id, browser_hash=browser_hash,
                                           payload=payload, expires_at=expires_at))
                visible.append({"quote_id": quote_id, **payload["offer_summary"]})
                if len(visible) >= _MAX_QUOTES:
                    break
        return visible

    async def for_checkout(self, browser_token, quote_id):
        """For trusted server code only; never return this provider payload to the browser."""
        if not _valid(browser_token) or not _valid(quote_id):
            return None
        now = self.clock()
        browser_hash = _digest("browser", browser_token)
        async with self.sessions() as s:
            return await s.scalar(select(AssistantFlightQuote.payload).where(
                AssistantFlightQuote.id == quote_id, AssistantFlightQuote.browser_hash == browser_hash,
                AssistantFlightQuote.expires_at > now,
                self._active(browser_hash, now).exists(),
            ))

    async def reprice(self, payload):
        """A search's reference may rotate; only match an exact, unambiguous fare."""
        origin, destination, day = payload["search"]
        result = await self.search_avia(origin, destination, day, adults=1, page_size=20)
        expected = {k: v for k, v in payload["offer_summary"].items() if k != "price_amount"}
        matches = []
        for offer in (result.get("offers") or [])[:20]:
            try:
                current = normalize_offer(offer, day)
            except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
                continue
            actual = {k: v for k, v in current["offer_summary"].items() if k != "price_amount"}
            if actual == expected and current["fare_hash"] == payload["fare_hash"]:
                matches.append(current)
        if len(matches) != 1:
            return None
        return {**matches[0], "search": list(payload["search"])}
