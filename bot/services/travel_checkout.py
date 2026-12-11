"""Resolve a comparison result against fresh, product-specific provider offers.

Never manufacture a checkout reference or choose another departure by price.
No passenger data, booking calls or Telegram dependencies belong here.
"""
from datetime import datetime
import re
import json
from decimal import Decimal, InvalidOperation


MODES = {"avia": "avia", "plane": "avia", "rail": "railway",
         "railway": "railway", "bus": "bus", "etrain": "etrain"}


def mode_of(item):
    return MODES.get(str(item.get("transport") or _mapping(item.get("best_offer")).get("transport") or "").lower())


def unwrap(item):
    best = item.get("best_offer")
    if not isinstance(best, dict):
        return item
    # The outer row contains comparison metadata; the nested row is the offer.
    merged = {**item, **best}
    merged.pop("best_offer", None)
    # Only inherit offer-specific fields when the wrapper and nested offer
    # explicitly identify the same offer. Otherwise keep the search context,
    # never a reference, link, itinerary, or tariff belonging to another row.
    same_id = bool(best.get("offer_id") and best.get("offer_id") == item.get("offer_id"))
    if not same_id:
        for key in ("offer_id", "checkout_ref", "checkout_url", "details_ref",
                    "booking_summary", "legs", "variants"):
            if key not in best:
                merged.pop(key, None)
    return merged


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _stamp(value):
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _segments(item):
    legs = item.get("legs")
    if not isinstance(legs, list):
        return []
    result = []
    for leg in legs:
        if not isinstance(leg, dict) or not isinstance(leg.get("segments"), list) or not leg["segments"]:
            return []
        for seg in leg["segments"]:
            if not isinstance(seg, dict):
                return []
            result.append(seg)
    return result


def _departure(item):
    segs = _segments(item)
    return _stamp(item.get("departure_at") or _mapping(item.get("checkout_ref")).get("departure_at")
                  or (segs[0].get("departure_at") if segs else None))


def _arrival(item):
    segs = _segments(item)
    return _stamp(item.get("arrival_at") or (segs[-1].get("arrival_at") if segs else None))


def _number(seg):
    value = seg.get("voyage_no") or seg.get("flight_number") or seg.get("train_number") or seg.get("number")
    return re.sub(r"\s+", "", str(value)).upper() if value and not isinstance(value, bool) else ""


def _place(seg, side):
    place = seg.get(side)
    if isinstance(place, dict):
        place = place.get("iata") or place.get("code") or place.get("name")
    value = seg.get(side + "_geo_point_id") or place
    return str(value).strip().casefold() if value else ""


def _signature(item):
    segments = _segments(item)
    if not segments:
        # Flat rows may describe connecting journeys: do not infer missing legs.
        return None
    signature = []
    for seg in segments:
        fields = (_number(seg), _stamp(seg.get("departure_at")), _stamp(seg.get("arrival_at")),
                  _place(seg, "from"), _place(seg, "to"))
        if not all(fields):
            return None
        signature.append(fields)
    return tuple(signature)


def _hash_identity(value):
    # Tutu accepts both raw hash strings and parsed JSON objects.
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                value = parsed
        except ValueError:
            pass
    if isinstance(value, dict) and value:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return value if isinstance(value, str) and value.strip() else ""


def _identifiers(item):
    ref = _mapping(item.get("checkout_ref"))
    offer_id = item.get("offer_id")
    return (_hash_identity(ref.get("offer_hash")),
            str(offer_id) if type(offer_id) in (str, int) else "")


def _same_reference(left, right):
    a, b = _identifiers(left), _identifiers(right)
    if a[0] and b[0]:
        return a[0] == b[0]
    return bool(a[1] and a[1] == b[1])


def _consistent(item, mode):
    ref = _mapping(item.get("checkout_ref"))
    declared = ref.get("transport") or ref.get("product_type")
    if declared and MODES.get(declared) != mode:
        return False
    if ref.get("return_departure_at") or ref.get("is_round_trip"):
        return False
    dep = _departure(item)
    segs = _segments(item)
    if ref.get("departure_at") and _stamp(ref["departure_at"]) != dep:
        return False
    if segs and _stamp(segs[0].get("departure_at")) != dep:
        return False
    if segs and item.get("arrival_at") and _stamp(segs[-1].get("arrival_at")) != _arrival(item):
        return False
    if mode == "avia":
        counts = tuple(ref.get(k, d) for k, d in (
            ("passengers_full", 1), ("passengers_child", 0), ("passengers_infant", 0)))
        if any(type(n) is not int for n in counts) or counts != (1, 0, 0):
            return False
    if mode == "bus":
        counts = tuple(ref.get(k, d) for k, d in (
            ("passengers", 1), ("passengers_adult", 1), ("passengers_child", 0)))
        if any(type(n) is not int for n in counts) or counts != (1, 1, 0):
            return False
    return True


def _known_segments_agree(left, right):
    """Check all jointly available facts even if a full signature is missing."""
    a, b = _segments(left), _segments(right)
    if not a or not b:
        return True
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        for getter in (_number, lambda s: _stamp(s.get("departure_at")),
                       lambda s: _stamp(s.get("arrival_at")),
                       lambda s: _place(s, "from"), lambda s: _place(s, "to")):
            v, w = getter(x), getter(y)
            if v and w and v != w:
                return False
    return True


def valid_date(item, day):
    departure = _departure(item)
    return bool(departure and departure.date().isoformat() == day
                and departure > datetime.now(departure.tzinfo))


def _same_fare(left, right):
    def terms(item):
        ref = _mapping(item.get("checkout_ref"))
        variants = item.get("variants")
        first = variants[0] if isinstance(variants, list) and variants else None
        conditions = _mapping(_mapping(first).get("conditions"))
        return (ref.get("service_class"), conditions.get("fare_family"),
                conditions.get("baggage"))
    a, b = terms(left), terms(right)
    return all(x is None or x == y for x, y in zip(a, b))


def _confirmed_avia_price(item):
    price=_mapping(item.get("price"))
    amount=price.get("amount")
    if price.get("currency")!="RUB" or type(amount) not in (int,float,str):
        return False
    try:
        value=Decimal(str(amount))
        return value.is_finite() and 0<value<=10_000_000
    except (InvalidOperation,ValueError):
        return False


def choose_exact(selected, offers, mode, day):
    """Prefer stable provider identity, then a complete unique itinerary.

    An absent or ambiguous match is not a license to pick a different fare.
    """
    selected = unwrap(selected)
    if not valid_date(selected, day) or not _consistent(selected, mode):
        return None
    departure, arrival = _departure(selected), _arrival(selected)
    signature = _signature(selected)
    bus_identity = None
    if mode == "bus":
        from bot.services.ground_booking import bus_identity as identity_of
        try:
            identity = identity_of(selected)
            if all(identity.get(k) for k in ("departure_stop_id","arrival_stop_id","carrier","arrival_at")):
                bus_identity = identity
        except (ValueError,TypeError,KeyError,AttributeError):
            pass
    exact, itineraries = [], []
    for candidate in offers:
        if not isinstance(candidate, dict):
            continue
        row = unwrap(candidate)
        if mode=="avia" and not _confirmed_avia_price(row):
            continue
        declared_mode = mode_of(row)
        if declared_mode and declared_mode != mode:
            continue
        if not _consistent(row, mode) or not _known_segments_agree(selected, row):
            continue
        if not valid_date(row, day) or _departure(row) != departure:
            continue
        if arrival and _arrival(row) != arrival:
            continue
        other = _signature(row)
        if signature and other and signature != other:
            continue
        if not _same_fare(selected, row):
            continue
        if bus_identity is not None:
            try:
                if identity_of(row) != bus_identity:
                    continue
            except (ValueError,TypeError,KeyError,AttributeError):
                continue
        if _same_reference(selected, row):
            exact.append(row)
        elif (signature and signature == other) or bus_identity is not None:
            # A changed hash can be a different fare. Only auto-select it when
            # price and any known fare terms agree, otherwise require new search.
            if _mapping(selected.get("price")) != _mapping(row.get("price")):
                continue
            itineraries.append(row)
    matches = exact or itineraries
    # A complete itinerary can have multiple tariffs; require a unique match.
    return matches[0] if len(matches) == 1 else None


async def refresh_offer(client, selected, mode, origin, destination, day):
    if not valid_date(unwrap(selected), day):
        return None
    if mode == "avia":
        result = await client.search_avia_all(origin, destination, day)
        rows = result.get("offers") or []
    else:
        method = {"railway": "search_rail", "bus": "search_bus", "etrain": "search_etrain"}.get(mode)
        if method is None:
            return None
        search = getattr(client, method)
        rows = []
        complete = False
        for page in range(1, 4):
            result = await search(origin, destination, day, page=page, page_size=30)
            batch = result.get("offers")
            if not isinstance(batch, list):
                return None
            rows.extend(batch)
            meta = result.get("meta") or {}
            more = meta.get("has_more", meta.get("has_next"))
            if more is False or (more is None and len(batch) < 30):
                complete = meta.get("complete") is not False and meta.get("total_matched_exact") is not False
                break
        if not complete:
            # Partial results can still establish a stable ID, but not uniqueness
            # of an itinerary with no matching provider identifier.
            match = choose_exact(selected, rows, mode, day)
            return match if match and _same_reference(unwrap(selected), match) else None
    match = choose_exact(selected, rows, mode, day)
    if mode == "avia" and (result.get("meta") or {}).get("complete") is not True:
        return match if match and _same_reference(unwrap(selected), match) else None
    return match
