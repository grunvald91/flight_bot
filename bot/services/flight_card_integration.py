"""Bridge live Tutu flight offers to the supplied aviation card.

Only public display data crosses this boundary. Do not copy checkout refs,
passenger documents or session tokens into the HTML.
"""
from datetime import datetime
from decimal import Decimal, InvalidOperation
import math
import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from bot.services.flight_card_view import build_view, UNKNOWN, SELF_TRANSFER_WARNING
from bot.services.ticket_card import ICONS as BASE_ICONS
from bot.services.tutu_mcp import avia_party_counts

ICONS = {**BASE_ICONS, "refund": '<path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v5h5"/>'}
_ENV = Environment(loader=FileSystemLoader(str(Path(__file__).resolve().parents[1] / "templates")),
                   autoescape=True, undefined=StrictUndefined)
_CABINS = {"Y":"economy", "ECONOMIC":"economy", "ECONOMY":"economy",
           "C":"business", "BUSINESS":"business", "F":"first", "FIRST":"first",
           "PREMIUM_ECONOMY":"premium_economy"}


def _mapping(value):
    return value if isinstance(value,dict) else {}


def _label(value, limit=180):
    return value.strip()[:limit] if isinstance(value,str) else ""


def _number(value, maximum):
    return value if type(value) in (int,float) and 0<=value<=maximum and math.isfinite(value) else None


def _iata(value):
    return value.upper() if isinstance(value,str) and re.fullmatch(r"[A-Za-z]{3}",value) else ""


def _point(value, local):
    result = {"local":local if isinstance(local,str) and "T" in local else None}
    if isinstance(value,dict):
        result.update(city=_label(value.get("city_name") or value.get("city")),
                      airport=_label(value.get("airport") or value.get("name")),
                      iata=_iata(value.get("iata") or value.get("code")),
                      terminal=_label(value.get("terminal"),12))
        if not result["city"]:
            result["city"]=_label(value.get("name"))
        return result
    label=_label(value)
    # Actual Tutu labels: "Москва — Шереметьево (SVO), терм. D" / "Сочи, AER".
    match=re.fullmatch(r"(.+?)\s+—\s+(.+?)\s+\(([A-Z]{3})\)(?:,\s*терм\.\s*(.+))?",label)
    if match:
        city,airport,iata,terminal=match.groups()
        result.update(city=city,airport=airport,iata=iata,terminal=terminal or "")
    else:
        match=re.fullmatch(r"(.+?)(?:,\s*|\s+\()([A-Z]{3})\)?(?:,\s*терм\.\s*(.+))?",label)
        if match:
            city,iata,terminal=match.groups()
            result.update(city=city,iata=iata,terminal=terminal or "")
        else:
            result["city"]=label
    return result


def _bag(raw):
    raw=_mapping(raw)
    pieces=_number(raw.get("pieces"),20)
    kg=_number(raw.get("kg",raw.get("weight_kg")),100)
    included=raw.get("included")
    if type(included) is not bool:
        included=False if pieces==0 else True if (pieces or 0)>0 or (kg or 0)>0 else None
    if included is None or (included is False and ((pieces or 0)>0 or (kg or 0)>0)) or (included is True and pieces==0):
        return {}
    if pieces is not None and int(pieces)!=pieces:
        pieces=None
    return {"included":included,"pieces":pieces,"weight_kg":kg}


def _segment(raw, conditions, cabin):
    explicit=_mapping(raw.get("conditions"))
    # Whole-route terms must not be copied to individual flights when unknown.
    c=explicit or conditions
    connection=_mapping(raw.get("connection"))
    result={
        "dep":_point(raw.get("from"),raw.get("departure_at")),
        "arr":_point(raw.get("to"),raw.get("arrival_at")),
        "carrier":_label(raw.get("carrier") or raw.get("airline")),
        "flight_number":_label(raw.get("voyage_no") or raw.get("flight_number"),40),
        "duration_min":_number(raw.get("duration_min"),10080),
        "cabin":_CABINS.get(str(raw.get("service_class") or raw.get("cabin") or cabin or "").upper(),""),
        "carry_on":_bag(c.get("cabin_baggage") or c.get("carry_on")),
        "baggage":_bag(c.get("baggage")),
        "refundable":c.get("refundable"),
        "exchangeable":c.get("changeable",c.get("exchangeable")),
        "connection":{"self_transfer":connection.get("self_transfer") is True,
                      "layover_min":_number(connection.get("layover_min"),10080)},
    }
    return result


def to_flight_card(row, ctx):
    ref=_mapping(row.get("checkout_ref"))
    summary=_mapping(row.get("booking_summary"))
    price=_mapping(row.get("price"))
    try:
        value=price.get("amount")
        if type(value) not in (int,float,str) or (isinstance(value,str) and len(value)>64):
            raise ValueError("Invalid price")
        amount=Decimal(str(value))
        if not amount.is_finite() or not 0<amount<=10_000_000 or price.get("currency")!="RUB":
            raise ValueError("Invalid price")
        amount=float(amount)
    except (ValueError,InvalidOperation,OverflowError):
        raise ValueError("Unverified flight price") from None
    if not ref or avia_party_counts(ref)!=ctx.party:
        raise ValueError("Unverified flight party")
    legs=row.get("legs")
    if not isinstance(legs,list) or not legs or any(not isinstance(leg,dict) or not isinstance(leg.get("segments"),list) or not leg["segments"] or any(not isinstance(s,dict) or not s for s in leg["segments"]) for leg in legs):
        raise ValueError("Incomplete itinerary")
    round_trip=bool(ref.get("return_departure_at"))
    if (ref.get("is_round_trip") or any(leg.get("label")=="return" for leg in legs)) and not round_trip:
        raise ValueError("Missing return")
    raw_segments=[s for leg in legs for s in leg["segments"]]
    if len(raw_segments)>12:
        raise ValueError("Too many segments")
    variants=row.get("variants") or []
    conditions=_mapping(_mapping(variants[0]).get("conditions")) if isinstance(variants,list) and variants else {}
    conditions=conditions if len(raw_segments)==1 else {}
    # Archive from older versions stores full display facts in booking_summary.
    summaries=summary.get("segments")
    if isinstance(summaries,list) and len(summaries)==len(raw_segments):
        merged=[]
        for raw,saved in zip(raw_segments,summaries):
            saved=_mapping(saved)
            if raw.get("departure_at")!=saved.get("departure_at") or raw.get("arrival_at")!=saved.get("arrival_at"):
                raise ValueError("Archive itinerary mismatch")
            merged.append({**{"from":saved.get("from"),"to":saved.get("to"),"carrier":saved.get("carrier"),"flight_number":saved.get("flight")},**raw})
        raw_segments=merged
    # The return timestamp identifies the first inbound flight; never guess from leg count.
    split=len(raw_segments)
    if round_trip:
        indices=[i for i,s in enumerate(raw_segments) if s.get("departure_at")==ref["return_departure_at"]]
        if len(indices)!=1 or indices[0]==0:
            raise ValueError("Incomplete return")
        split=indices[0]
    groups=[raw_segments[:split]]+([raw_segments[split:]] if round_trip else [])
    directions=[]
    previous=None
    for group in groups:
        if not all(s.get("from") and s.get("to") and s.get("departure_at") and s.get("arrival_at") for s in group):
            raise ValueError("Incomplete flight locations or times")
        for s in group:
            dep,arr=(datetime.fromisoformat(s[field]) for field in ("departure_at","arrival_at"))
            if dep.tzinfo is None or arr.tzinfo is None:
                raise ValueError("Flight time without offset")
            if arr<=dep or (previous is not None and dep<previous):
                raise ValueError("Invalid flight chronology")
            previous=arr
        # Absolute elapsed time includes connections and handles timezone changes.
        # Provider duration may represent only flight time.
        duration=(datetime.fromisoformat(group[-1]["arrival_at"])-datetime.fromisoformat(group[0]["departure_at"])).total_seconds()/60
        rendered=[_segment(s,conditions,ref.get("service_class") if len(raw_segments)==1 else None) for s in group]
        for i, segment in enumerate(group):
            dep=datetime.fromisoformat(segment["departure_at"])
            arr=datetime.fromisoformat(segment["arrival_at"])
            rendered[i]["duration_min"]=(arr-dep).total_seconds()/60
            if i+1<len(group):
                next_dep=datetime.fromisoformat(group[i+1]["departure_at"])
                rendered[i]["connection"]["layover_min"]=(next_dep-arr).total_seconds()/60
        directions.append({"duration_min":duration,"segments":rendered})
    first=datetime.fromisoformat(raw_segments[0]["departure_at"])
    if ctx.departure_day and first.date()!=ctx.departure_day:
        raise ValueError("Departure date mismatch")
    if ref.get("departure_at"):
        selected=datetime.fromisoformat(ref["departure_at"])
        if selected.tzinfo is None or selected!=first:
            raise ValueError("Departure reference mismatch")
    global_self_transfer=bool(ref.get("is_multi_pnr") or ref.get("checkout_parts") or row.get("has_self_transfer") or row.get("is_multi_pnr") or summary.get("self_transfer"))
    return {"price":{"amount":amount,"currency":price["currency"]},
            "passengers":dict(zip(("adults","children","infants"),ctx.party)),
            "trip_type":"round_trip" if round_trip else "one_way",
            "directions":directions,"global_self_transfer":global_self_transfer}


def flight_card_html(row,ctx,mode=None):
    raw=to_flight_card(row,ctx)
    view=build_view(raw,mode=mode)
    return _ENV.get_template("flight_card.html.j2").render(view=view,icons=ICONS,unknown=UNKNOWN,
        warning=SELF_TRANSFER_WARNING,global_self_transfer=raw["global_self_transfer"] and not view.has_self_transfer)

def flight_card_rich(row, ctx, *, detailed=False, context_note=""):
    """Native Bot API blocks, no external scripts or widget HTML."""
    from aiogram.types import InputRichMessage
    raw=to_flight_card(row,ctx)
    view=build_view(raw)
    def paragraph(text):
        return {"type":"paragraph", "text":text}
    def point(p):
        time=p.time or UNKNOWN
        if p.offset:
            time += f" ({p.offset:+d} дн.)"
        return (f"{time} · {p.city}" + (f" · {p.place_line}" if p.place_line else "")
                + (f" · {p.airport}" if p.show_airport else ""))
    blocks=[paragraph(f"{view.price} {view.currency} · {view.trip_label}"),
            paragraph(f"{view.pax_total} · {view.price_scope}") ]
    for d in view.directions:
        blocks.append(paragraph(f"{d.label} · {d.date_label} · в пути {d.duration}"))
        blocks.append(paragraph(f"{point(d.first)} → {point(d.last)} · {d.stops_label}"))
        parts=[]
        for i, seg in enumerate(d.segments):
            parts.append(paragraph(f"{seg.flight_label} · {seg.duration}"))
            parts.append(paragraph(f"{point(seg.dep)} → {point(seg.arr)}"))
            if i<len(d.connections):
                c=d.connections[i]
                parts.append(paragraph(f"Пересадка: {c.city} {c.iata} · {c.layover}"
                    + (f" · смена аэропорта {c.airport_change}" if c.airport_change else "")
                    + (" · самостоятельная пересадка" if c.self_transfer else "")))
        if d.has_self_transfer:
            blocks.append(paragraph(SELF_TRANSFER_WARNING))
        blocks.append({"type":"details","summary":"Расписание сегментов","blocks":parts,"is_open":True if detailed else None})
    if raw["global_self_transfer"] and not view.has_self_transfer:
        blocks.append(paragraph(SELF_TRANSFER_WARNING+". Конкретный участок не указан поставщиком."))
    terms=[paragraph(f"{name}: {cond.value}") for name,cond in
           (("Ручная кладь",view.carry_on),("Багаж",view.baggage),("Возврат",view.refund),
            ("Обмен",view.exchange),("Класс",view.cabin))]
    terms.append(paragraph("Пассажиры: "+view.pax_composition))
    for segment in view.segment_rows:
        terms.append(paragraph(segment.title+" · "+" · ".join(f"{label}: {cond.value}" for label,cond in segment.items)))
    blocks.append({"type":"details","summary":"Тариф и багаж","blocks":terms,"is_open":True if detailed else None})
    blocks.append(paragraph(view.price_note+" Время указано местное."))
    if context_note:
        blocks.append(paragraph(context_note))
    return InputRichMessage(blocks=blocks,skip_entity_detection=True)
