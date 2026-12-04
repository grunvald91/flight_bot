"""One private question per purchase attempt, persisted independently of search caches."""
import hashlib
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select, update, delete, or_, and_
from sqlalchemy.exc import IntegrityError

from database.database import async_session_maker
from database.models import PurchaseFollowup, PurchaseReminder

logger = logging.getLogger(__name__)
MODES = {"avia": "Самолёт", "plane": "Самолёт", "rail": "Поезд",
         "railway": "Поезд", "bus": "Автобус", "etrain": "Электричка"}
ALIASES = {"plane": "avia", "railway": "rail"}
DELAY = timedelta(minutes=5)
ANSWER_TTL = timedelta(hours=24)


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _label(value, limit=180):
    if isinstance(value, dict):
        value = value.get("name") or value.get("station_name") or value.get("city_name") or value.get("city") or value.get("code")
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def _stamp(value):
    # Keep local date/time and offsets exactly as provided; do not infer a timezone.
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        datetime.fromisoformat(value)
        return value
    except ValueError:
        return None


def _instant(value):
    stamp = datetime.fromisoformat(value)
    return stamp.astimezone(timezone.utc).replace(tzinfo=None) if stamp.tzinfo else None


def _identity_stamp(value):
    if not value:
        return None
    instant = _instant(value)
    return instant.isoformat() + "Z" if instant is not None else datetime.fromisoformat(value).isoformat() if len(value) > 10 else value


def _still_future(value, now):
    instant = _instant(value)
    # With no known timezone only exclude dates that have certainly passed.
    return instant > now if instant is not None else datetime.fromisoformat(value).date() >= (now-timedelta(hours=14)).date()


def _airport_code(value):
    """Never infer an airport from an arbitrary city name or city IATA code."""
    if isinstance(value, dict):
        value = value.get("airport_iata") or value.get("iata") or value.get("code")
    if not isinstance(value, str):
        return None
    if re.fullmatch(r"[A-Z]{3}", value):
        return value
    codes = {a or b for a, b in re.findall(r"\(([A-Z]{3})\)|,\s*([A-Z]{3})(?:\s|,|$)", value)}
    return next(iter(codes)) if len(codes) == 1 else None


def flight_airports(raw):
    result = {}
    for field, names in (("dep_iata", ("dep_iata", "departure_airport", "origin_airport", "from")),
                         ("arr_iata", ("arr_iata", "arrival_airport", "destination_airport", "to"))):
        for name in names:
            code = _airport_code(raw.get(name))
            if code:
                result[field] = code
                break
    return result


def _segment(raw):
    if not isinstance(raw, dict):
        return None
    dep = _stamp(raw.get("departure_at"))
    origin, destination = _label(raw.get("from")), _label(raw.get("to"))
    if not dep or not origin or not destination or "—" in (origin, destination):
        return None
    return {"from": origin, "to": destination, "departure_at": dep,
            "arrival_at": _stamp(raw.get("arrival_at")),
            "service": _label(raw.get("flight") or raw.get("voyage_no") or raw.get("train_number") or raw.get("flight_number") or raw.get("service"), 60),
            "carrier": _label(raw.get("carrier") or raw.get("airline"), 100),
            **flight_airports(raw)}


def normalize_trip(mode, summary):
    """Allowlist only trip facts. Never persist URLs, refs, documents or contacts."""
    if not isinstance(mode, str) or mode not in MODES or not isinstance(summary, dict):
        return None
    mode = ALIASES.get(mode, mode)
    origin, destination = _label(summary.get("from")), _label(summary.get("to"))
    departure = _stamp(summary.get("departure_at"))
    if not origin or not destination or "—" in (origin, destination) or not departure:
        return None
    trip = {"mode": mode, "from": origin, "to": destination,
            "departure_at": departure, "arrival_at": _stamp(summary.get("arrival_at")),
            "return_departure_at": _stamp(summary.get("return_departure_at")),
            "return_arrival_at": _stamp(summary.get("return_arrival_at")),
            "service": _label(summary.get("service") or summary.get("train_number") or summary.get("flight_number"), 60),
            "carrier": _label(summary.get("carrier"), 100)}
    if mode == "avia":
        trip.update(flight_airports(summary))
    raw = summary.get("segments")
    if isinstance(raw, list) and 0 < len(raw) <= 12:
        segments = [_segment(s) for s in raw]
        if all(segments):
            trip["segments"] = segments
    if mode == "rail":
        trip["car_number"] = _label(str(summary.get("car_number") or ""), 12)
        seats = summary.get("seat_numbers")
        if not seats and summary.get("seat_number") is not None:
            seats = [summary["seat_number"]]
        if isinstance(seats, list) and len(seats) <= 9:
            trip["seat_numbers"] = sorted(set(str(x)[:12] for x in seats if type(x) in (str,int) and str(x).strip()))
    return trip


def trip_from_offer(mode, offer, meta=None):
    """Adapt public search rows, including offers without a booking profile."""
    if not isinstance(offer, dict):
        return None
    meta = meta or {}
    # Comparison results can wrap the selected public offer.
    best = offer.get("best_offer")
    if isinstance(best, dict):
        offer = {**offer, **best}
    legs = offer.get("legs")
    segments = [s for leg in legs if isinstance(leg, dict) and isinstance(leg.get("segments"), list)
                for s in leg["segments"] if isinstance(s, dict)] if isinstance(legs,list) else []
    first, last = (segments[0], segments[-1]) if segments else ({}, {})
    valid_legs = [leg for leg in legs if isinstance(leg, dict)] if isinstance(legs, list) else []
    first_leg, last_leg = (valid_legs[0], valid_legs[-1]) if valid_legs else ({}, {})
    ref = offer.get("checkout_ref") or {}
    ref = ref if isinstance(ref,dict) else {}
    back = ref.get("return_departure_at")
    if not back and (ref.get("is_round_trip") or (isinstance(legs,list) and any(isinstance(leg,dict) and leg.get("label")=="return" for leg in legs))):
        return None
    if back:
        split = [i for i,s in enumerate(segments) if s.get("departure_at") == back]
        if len(split) != 1 or split[0] == 0:
            return None
        outbound_last = segments[split[0]-1]
    else:
        outbound_last = last
    summary = {"from": first.get("from") or offer.get("from") or first_leg.get("from") or meta.get("origin_name") or meta.get("origin"),
               "to": outbound_last.get("to") or offer.get("to") or (last_leg.get("to") if not back else None) or meta.get("target_name") or meta.get("destination"),
               "departure_at": first.get("departure_at") or offer.get("departure_at") or ref.get("departure_at"),
               "arrival_at": outbound_last.get("arrival_at") or offer.get("arrival_at"),
               "return_departure_at": back, "return_arrival_at": last.get("arrival_at") if back else None,
               "service": first.get("voyage_no") or first.get("train_number") or first.get("flight") or first.get("flight_number") or offer.get("service") or offer.get("train_number") or offer.get("flight_number") or offer.get("number"),
               "carrier": first.get("carrier") or offer.get("airline") or offer.get("carrier"),
               "segments": segments,
               **flight_airports(offer)}
    return normalize_trip(mode, summary)


def _trip_key(trip):
    # Ignore rotating provider identifiers and price. Distinguish exact itineraries.
    fields = ("from", "to", "departure_at", "service")
    key = {k:trip.get(k) for k in ("mode","from","to","departure_at","return_departure_at")}
    for field in ("departure_at", "return_departure_at"):
        key[field] = _identity_stamp(key[field])
    segments=trip.get("segments") or []
    if len(segments)>1:
        key["segments"] = [{**{k:s.get(k) for k in fields}, "departure_at": _identity_stamp(s["departure_at"])} for s in segments]
    else:
        key["service"] = (segments[0].get("service") if segments else None) or trip.get("service")
    if trip["mode"] == "rail":
        key["car_number"] = trip.get("car_number") or ""
        key["seat_numbers"] = sorted(set(trip.get("seat_numbers") or []))
    return hashlib.sha256(json.dumps(key, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


async def schedule_purchase_check(owner, mode, summary, *, now=None, sessions=None):
    """Schedule on an actual purchase action, not when a card is rendered."""
    if type(owner) is not int or owner <= 0:
        return False
    trip = normalize_trip(mode, summary)
    now = now or utcnow()
    if not trip or not _still_future(trip["departure_at"], now):
        return False
    sessions = sessions or async_session_maker
    key = _trip_key(trip)
    token = secrets.token_urlsafe(16)
    try:
        async with sessions() as session:
            session.add(PurchaseFollowup(telegram_id=owner, trip_key=key, token=token,
                trip=trip, state="pending", created_at=now, due_at=now+DELAY,
                expires_at=now+DELAY+ANSWER_TTL))
            await session.commit()
        return True
    except IntegrityError:
        # A second tap must not move the due time or create another message.
        # An explicit new purchase after a negative or expired result can rearm.
        async with sessions() as session:
            result = await session.execute(update(PurchaseFollowup).where(
                PurchaseFollowup.telegram_id==owner, PurchaseFollowup.trip_key==key,
                or_(PurchaseFollowup.state.in_(["no","expired","failed"]),
                    and_(PurchaseFollowup.state.in_(["pending","sent","sending"]),
                         PurchaseFollowup.expires_at <= now)),
            ).values(token=token, trip=trip, state="pending", created_at=now,
                due_at=now+DELAY, expires_at=now+DELAY+ANSWER_TTL, answered_at=None, message_id=None))
            await session.commit()
            return bool(result.rowcount)


async def safe_schedule(owner, mode, summary):
    # An unavailable follow-up store must never block buying a ticket.
    try:
        return await schedule_purchase_check(owner, mode, summary)
    except Exception:
        logger.warning("Purchase follow-up scheduling failed; details suppressed")
        return False


async def from_callback(callback, mode, summary):
    msg = getattr(callback, "message", None)
    owner = getattr(getattr(callback,"from_user",None),"id",None)
    chat = getattr(msg,"chat",None)
    if getattr(chat,"type",None) != "private" or getattr(chat,"id",None) != owner:
        return False
    return await safe_schedule(owner, mode, summary)


def prompt_text(trip):
    departure = trip["departure_at"].replace("T"," ")[:16]
    segments=trip.get("segments") or []
    scope = "весь маршрут" if trip.get("return_departure_at") or len(segments)>1 else "этот рейс"
    services=list(dict.fromkeys(s["service"] for s in segments if s.get("service")))
    if not services and trip.get("service"):
        services=[trip["service"]]
    return (f"Удалось купить билет на {scope}?\n\n"
            f"{MODES[trip['mode']]} · {trip['from']} → {trip['to']}\n"
            f"Отправление: {departure}\n"
            + (f"Рейсы: {', '.join(services)}\n" if services else "")
            + (f"Вагон: {trip['car_number']}\n" if trip.get("car_number") else "")
            + (f"Места: {', '.join(trip['seat_numbers'])}\n" if trip.get("seat_numbers") else "")
            + (f"Обратно: {trip['return_departure_at'].replace('T',' ')[:16]}\n" if trip.get("return_departure_at") else "")
            + "\nЭто нужно, чтобы сохранить поездку и в дальнейшем отправлять напоминания о рейсе. "
            "Выберите «Да» только если купили билет именно на указанный маршрут.")


def prompt_keyboard(token):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да, купил", callback_data=f"pcheck:{token}:yes"),
        InlineKeyboardButton(text="❌ Нет, не купил", callback_data=f"pcheck:{token}:no"),
    ]])


async def send_due_purchase_checks(bot, *, now=None, sessions=None, limit=100):
    """Claim atomically before sending; do not resend ambiguous Telegram deliveries."""
    sessions = sessions or async_session_maker
    fixed_clock = now is not None
    now = now or utcnow()
    async with sessions() as session:
        await session.execute(update(PurchaseFollowup).where(
            PurchaseFollowup.state.in_(["pending","sent","sending"]),
            PurchaseFollowup.expires_at<=now,
        ).values(state="expired"))
        # Clean abandoned negative/expired records; keep user-confirmed trips for My Tickets.
        await session.execute(delete(PurchaseFollowup).where(
            PurchaseFollowup.state.in_(["no","expired","failed"]),
            PurchaseFollowup.created_at<now-timedelta(days=7)))
        rows = (await session.execute(select(PurchaseFollowup).where(
            PurchaseFollowup.state=="pending", PurchaseFollowup.due_at<=now,
            PurchaseFollowup.expires_at>now).order_by(PurchaseFollowup.due_at).limit(limit))).scalars().all()
        await session.commit()
    sent = 0
    for row in rows:
        current = now if fixed_clock else utcnow()
        async with sessions() as session:
            claimed = await session.execute(update(PurchaseFollowup).where(
                PurchaseFollowup.id==row.id, PurchaseFollowup.token==row.token,
                PurchaseFollowup.state=="pending", PurchaseFollowup.expires_at>current,
            ).values(state="sending"))
            await session.commit()
        if not claimed.rowcount:
            continue
        # A last-minute ticket is still worth saving after departure.
        # The answer TTL, not departure time, controls the purchase survey.
        if current >= row.expires_at:
            state, message_id = "expired", None
        else:
            try:
                message = await bot.send_message(row.telegram_id, prompt_text(row.trip),
                    parse_mode=None, reply_markup=prompt_keyboard(row.token))
                state, message_id = "sent", message.message_id
                sent += 1
            except Exception:
                # A timeout may mean Telegram accepted the message. Do not retry blindly.
                state, message_id = "failed", None
                logger.warning("Purchase follow-up delivery failed; details suppressed")
        async with sessions() as session:
            await session.execute(update(PurchaseFollowup).where(
                PurchaseFollowup.id==row.id, PurchaseFollowup.token==row.token,
                PurchaseFollowup.state=="sending",
            ).values(state=state, message_id=message_id))
            await session.commit()
    return sent


async def answer_purchase_check(owner, token, answer, *, now=None, sessions=None):
    """Only the intended recipient can answer; first answer wins."""
    if type(owner) is not int or owner<=0 or answer not in ("yes","no") or not isinstance(token,str) or len(token)!=22:
        return False
    now = now or utcnow()
    sessions = sessions or async_session_maker
    async with sessions() as session:
        result = await session.execute(update(PurchaseFollowup).where(
            PurchaseFollowup.telegram_id==owner, PurchaseFollowup.token==token,
            PurchaseFollowup.state.in_(["sending","sent","failed"]),
            PurchaseFollowup.due_at<=now, PurchaseFollowup.expires_at>now,
        ).values(state=answer, answered_at=now))
        if result.rowcount and answer == "yes":
            row = (await session.execute(select(PurchaseFollowup).where(
                PurchaseFollowup.telegram_id == owner, PurchaseFollowup.token == token
            ))).scalar_one()
            for direction, value in _departures(row.trip):
                departure = _instant(value)
                if departure is None:
                    continue
                for hours in (24, 6):
                    due = departure - timedelta(hours=hours)
                    if due >= now:
                        session.add(PurchaseReminder(followup_id=row.id, direction=direction,
                            hours=hours, departure_at=departure, due_at=due, state="pending"))
        await session.commit()
        return bool(result.rowcount)


def _departures(trip):
    yield "outbound", trip["departure_at"]
    if trip.get("return_departure_at"):
        yield "return", trip["return_departure_at"]


def _trip_line(trip):
    return f"{MODES[trip['mode']]} · {trip['from']} → {trip['to']}\nОтправление: {trip['departure_at'].replace('T', ' ')[:16]}"


def confirmed_trip_text(trip):
    text = _trip_line(trip)
    if trip.get("return_departure_at"):
        text += "\nОбратно: " + trip["return_departure_at"].replace("T", " ")[:16]
    services = list(dict.fromkeys(segment["service"] for segment in trip.get("segments", []) if segment.get("service")))
    if not services and trip.get("service"):
        services = [trip["service"]]
    if services:
        text += "\nРейсы: " + ", ".join(services)[:200]
    if trip.get("car_number"):
        text += "\nВагон: " + trip["car_number"]
    if trip.get("seat_numbers"):
        text += " · Места: " + ", ".join(trip["seat_numbers"])
    if any(_instant(value) is None for _, value in _departures(trip)):
        text += "\nДля отправления без часового пояса точное напоминание недоступно."
    return text


async def confirmed_trips(owner, *, sessions=None, limit=10, offset=0):
    if type(owner) is not int or owner <= 0:
        return []
    sessions = sessions or async_session_maker
    async with sessions() as session:
        return (await session.execute(select(PurchaseFollowup).where(
            PurchaseFollowup.telegram_id == owner, PurchaseFollowup.state == "yes"
        ).order_by(PurchaseFollowup.answered_at.desc(), PurchaseFollowup.id.desc()).offset(offset).limit(limit))).scalars().all()


def calendar_legs(trip):
    """Use only dated segments with known timezone; never infer a local timezone."""
    if not isinstance(trip, dict) or trip.get("mode") not in MODES:
        return []
    try:
        segments = trip.get("segments") or []
        if segments:
            legs = segments
            if _identity_stamp(legs[0]["departure_at"]) != _identity_stamp(trip["departure_at"]):
                return []
            if trip.get("return_departure_at") and not any(
                _identity_stamp(leg["departure_at"]) == _identity_stamp(trip["return_departure_at"])
                for leg in legs[1:]
            ):
                return []
        else:
            legs = [trip]
            if trip.get("return_departure_at"):
                legs.append({"from": trip["to"], "to": trip["from"],
                             "departure_at": trip["return_departure_at"],
                             "arrival_at": trip.get("return_arrival_at")})
        previous = None
        for leg in legs:
            departure = _instant(leg["departure_at"])
            if departure is None or not leg.get("from") or not leg.get("to"):
                return []
            if previous is not None and departure < previous:
                return []
            arrival = _instant(leg["arrival_at"]) if leg.get("arrival_at") else None
            if arrival is not None and arrival <= departure:
                return []
            previous = arrival or departure
        return legs
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
        return []


def _ical_text(value):
    return str(value).replace("\\", "\\\\").replace("\r\n", "\\n").replace("\r", "\\n").replace("\n", "\\n").replace(";", "\\;").replace(",", "\\,")


def _ical_fold(line):
    # RFC 5545: fold physical lines at 75 UTF-8 octets without splitting codepoints.
    parts, part, size = [], "", 0
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > 75:
            parts.append(part)
            part, size = " ", 1
        part += char
        size += width
    parts.append(part)
    return "\r\n".join(parts)


def trip_calendar(trip, token, *, now=None):
    """Export a snapshot only; no personal documents, contacts or checkout links."""
    legs = calendar_legs(trip)
    if not legs:
        return None
    def stamp(value):
        return value.strftime("%Y%m%dT%H%M%SZ")
    created_at = now or utcnow()
    if created_at.tzinfo is not None:
        created_at = created_at.astimezone(timezone.utc).replace(tzinfo=None)
    created = stamp(created_at)
    uid = hashlib.sha256(token.encode()).hexdigest()
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//A_TicketBot//Trip Calendar//RU", "CALSCALE:GREGORIAN"]
    for i, leg in enumerate(legs):
        departure = _instant(leg["departure_at"])
        arrival = _instant(leg["arrival_at"]) if leg.get("arrival_at") else None
        title = f"{MODES[trip['mode']]} · {leg['from']} → {leg['to']}"
        service = leg.get("service") or (trip.get("service") if i == 0 else None)
        if service:
            title += " · " + service
        lines.extend(["BEGIN:VEVENT", f"UID:{uid}-{i}@a-ticketbot",
                      f"DTSTAMP:{created}", f"DTSTART:{stamp(departure)}",
                      "SUMMARY:" + _ical_text(title),
                      "DESCRIPTION:" + _ical_text("Время по сохранённому предложению. Проверьте актуальные данные у перевозчика.")])
        if arrival is not None and arrival > departure:
            lines.append(f"DTEND:{stamp(arrival)}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return ("\r\n".join(_ical_fold(line) for line in lines) + "\r\n").encode("utf-8")


async def confirmed_trip(owner, token, *, sessions=None):
    if type(owner) is not int or owner <= 0 or not isinstance(token, str) or len(token) != 22:
        return None
    sessions = sessions or async_session_maker
    async with sessions() as session:
        return (await session.execute(select(PurchaseFollowup).where(
            PurchaseFollowup.telegram_id == owner, PurchaseFollowup.token == token,
            PurchaseFollowup.state == "yes"
        ))).scalar_one_or_none()


async def remove_confirmed_trip(owner, token, *, sessions=None):
    if type(owner) is not int or owner <= 0 or not isinstance(token, str) or len(token) != 22:
        return False
    sessions = sessions or async_session_maker
    async with sessions() as session:
        row = (await session.execute(select(PurchaseFollowup).where(
            PurchaseFollowup.telegram_id == owner, PurchaseFollowup.token == token,
            PurchaseFollowup.state == "yes"
        ).with_for_update())).scalar_one_or_none()
        if row is None:
            return False
        await session.execute(delete(PurchaseReminder).where(PurchaseReminder.followup_id == row.id))
        await session.delete(row)
        await session.commit()
        return True


async def send_due_trip_reminders(bot, *, now=None, sessions=None, limit=100):
    """Claim each reminder once, and never send a past-departure alert."""
    sessions = sessions or async_session_maker
    fixed_clock = now is not None
    now = now or utcnow()
    async with sessions() as session:
        await session.execute(update(PurchaseReminder).where(
            PurchaseReminder.state.in_(["pending", "sending"]),
            PurchaseReminder.due_at < now - timedelta(minutes=30)
        ).values(state="expired"))
        await session.execute(update(PurchaseReminder).where(
            PurchaseReminder.state.in_(["pending", "sending"]),
            PurchaseReminder.departure_at <= now
        ).values(state="expired"))
        rows = (await session.execute(select(PurchaseReminder.id, PurchaseFollowup.telegram_id,
            PurchaseFollowup.trip, PurchaseReminder.direction, PurchaseReminder.hours
        ).join(PurchaseFollowup, PurchaseReminder.followup_id == PurchaseFollowup.id).where(
            PurchaseFollowup.state == "yes", PurchaseReminder.state == "pending",
            PurchaseReminder.due_at <= now, PurchaseReminder.departure_at > now
        ).order_by(PurchaseReminder.due_at).limit(limit))).all()
        await session.commit()
    sent = 0
    for reminder_id, owner, trip, direction, hours in rows:
        # A long scheduler outage must not replay old 24h and 6h reminders.
        current = now if fixed_clock else utcnow()
        async with sessions() as session:
            claimed = await session.execute(update(PurchaseReminder).where(
                PurchaseReminder.id == reminder_id, PurchaseReminder.state == "pending",
                PurchaseReminder.departure_at > current,
                PurchaseReminder.due_at >= current - timedelta(minutes=30)
            ).values(state="sending"))
            await session.commit()
        if not claimed.rowcount:
            continue
        origin, destination = trip["from"], trip["to"]
        departure = trip["departure_at"]
        if direction == "return":
            origin, destination = destination, origin
            departure = trip["return_departure_at"]
        state = "sent"
        try:
            await bot.send_message(owner, f"🔔 Напоминание о поездке\n"
                f"{MODES[trip['mode']]} · {origin} → {destination}\n"
                f"Отправление: {departure.replace('T', ' ')[:16]} (местное время)\n"
                f"Проверьте билет, время и место отправления.\n"
                f"Напоминание за {hours} ч.", parse_mode=None)
            sent += 1
        except Exception:
            state = "failed"
            logger.warning("Trip reminder delivery failed; details suppressed")
        async with sessions() as session:
            await session.execute(update(PurchaseReminder).where(
                PurchaseReminder.id == reminder_id, PurchaseReminder.state == "sending"
            ).values(state=state))
            await session.commit()
    return sent
