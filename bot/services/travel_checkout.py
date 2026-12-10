"""Resolve a comparison result against fresh, product-specific provider offers.

Never manufacture a checkout reference or choose another departure by price.
No passenger data, booking calls or Telegram dependencies belong here.
"""
from datetime import datetime
import re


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
    # A wrapper must not lend its reference to a different nested offer.
    outer_ref, inner_ref = _mapping(item.get("checkout_ref")), _mapping(best.get("checkout_ref"))
    if outer_ref and not inner_ref and best.get("offer_id") and item.get("offer_id") != best.get("offer_id"):
        merged.pop("checkout_ref", None)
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
        if not isinstance(leg, dict) or not isinstance(leg.get("segments"), list):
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


def _identifiers(item):
    ref = _mapping(item.get("checkout_ref"))
    return (str(ref.get("offer_hash") or ""), str(item.get("offer_id") or ""))


def _same_reference(left, right):
    a, b = _identifiers(left), _identifiers(right)
    return any(x and x == y for x, y in zip(a, b))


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


def choose_exact(selected, offers, mode, day):
    """Prefer stable provider identity, then a complete unique itinerary.

    An absent or ambiguous match is not a license to pick a different fare.
    """
    selected = unwrap(selected)
    if not valid_date(selected, day):
        return None
    departure, arrival = _departure(selected), _arrival(selected)
    signature = _signature(selected)
    exact, itineraries = [], []
    for candidate in offers:
        if not isinstance(candidate, dict):
            continue
        row = unwrap(candidate)
        declared_mode = mode_of(row)
        if declared_mode and declared_mode != mode:
            continue
        ref = _mapping(row.get("checkout_ref"))
        if ref.get("return_departure_at") or ref.get("is_round_trip"):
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
        if _same_reference(selected, row):
            exact.append(row)
        elif signature and signature == other:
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
            more = meta.get("has_more", meta.get("has_next", len(batch) >= 30))
            if not more:
                complete = True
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
