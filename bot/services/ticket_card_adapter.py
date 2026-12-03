"""Provider-neutral adapter for the approved visual template."""
from datetime import date
from math import ceil

from bot.services.unified_search import from_tutu, from_aviasales


def _short(value, limit=80):
    value = str(value or "").strip()
    return value if len(value) <= limit else value[:limit-1] + "…"


def _label(value):
    if isinstance(value, dict):
        return value.get("name") or value.get("city_name") or value.get("code") or ""
    return value if isinstance(value, str) else ""


def to_card(row, ctx, source_index, *, fetched_at, provider="tutu"):
    if provider not in ("tutu", "aviasales"):
        raise ValueError("Unsupported provider")
    offer = (from_tutu if provider == "tutu" else from_aviasales)(
        row, ctx, source_index, fetched_at=fetched_at)
    if offer.price.amount is None or not offer.price.currency:
        raise ValueError("No verified display price")
    dep, arr = offer.departure, offer.arrival
    day = dep.date() if dep else ctx.departure_day
    if day is None:
        raw = row.get("departure_at") or row.get("depart_date")
        try:
            day = date.fromisoformat(raw[:10])
        except (ValueError, TypeError):
            pass
    if day is None or (ctx.departure_day and day != ctx.departure_day):
        raise ValueError("Departure date mismatch")
    offset = (arr.date()-dep.date()).days if dep and arr else 0
    duration = offer.duration_min
    scope = {
        "single":"За 1 билет",
        "party":f"За группу · {sum(ctx.party)} пасс.",
        "adult_seats":f"Запрос на {ctx.adults} взрослых мест · итог уточняется",
        "unknown":"Стоимость для состава уточняется",
    }[offer.price.scope]
    if provider == "aviasales":
        scope = "За 1 взрослого · ориентировочная цена"
    fare = [scope]
    perks = []
    variants = row.get("variants") or []
    variant = variants[0] if isinstance(variants,list) and variants and isinstance(variants[0],dict) else {}
    conditions = variant.get("conditions") or {}
    if isinstance(conditions,dict):
        if conditions.get("fare_family"):
            fare.append(_short(conditions["fare_family"],40))
        for field, icon, label in (("cabin_baggage","carry","Ручная кладь"),("baggage","baggage","Багаж")):
            bag = conditions.get(field)
            if not isinstance(bag,dict):
                continue
            kg, pieces = bag.get("kg"),bag.get("pieces")
            if type(pieces) is int and pieces == 0:
                perks.append({"icon":"nobaggage" if field=="baggage" else icon,"text":"Без багажа" if field=="baggage" else "Без ручной клади","muted":True})
            elif type(kg) in (int,float) and 0 < kg <= 100:
                perks.append({"icon":icon,"text":f"{label} {kg:g} кг"})
            elif type(pieces) is int and 0 < pieces <= 20:
                perks.append({"icon":icon,"text":f"{label}: {pieces} мест."})
        if conditions.get("refundable") is True:
            fare.append("возвратный")
        elif conditions.get("refundable") is False:
            fare.append("невозвратный")
    return {
        "mode":offer.mode, "price":ceil(offer.price.amount), "currency":offer.price.currency,
        "carrier":_short(offer.carrier or "Перевозчик не указан",55),
        "number":_short(offer.number,40),
        "date":day.strftime("%d.%m.%Y"),
        "dep_time":dep.strftime("%H:%M") if dep else "—",
        "arr_time":arr.strftime("%H:%M") if arr else "—",
        "dep_city":_short(offer.origin,45), "arr_city":_short(offer.destination,45),
        "arr_offset":f"{offset:+d}" if offset else "",
        "duration":f"{duration//60} ч {duration%60:02d} мин" if duration is not None else "—",
        "transfers":offer.transfers, "perks":perks, "fare":" · ".join(fare),
        "badge":"Цена ориентировочная" if offer.price.preliminary else "",
    }
