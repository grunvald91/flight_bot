"""Hourly shared AirLabs departure-board polling for user-confirmed flights.

No purchase/profile data goes to the provider. Missing or ambiguous rows do not
prove cancellation. The integration is disabled until a dedicated key is tested.
"""
import asyncio
import hashlib
import logging
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta

import aiohttp
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from bot.services.purchase_followup import _instant, _airport_code, utcnow
from database.database import async_session_maker
from database.models import PurchaseFollowup, FlightStatusBoard, FlightStatusNotice, FlightStatusQuota

logger = logging.getLogger(__name__)
ENDPOINT = "https://airlabs.co/api/v9/schedules"
MONTH_LIMIT = 950
PAGE_SIZE = 50
MAX_PAGES = 4
HORIZON = timedelta(hours=10)
AFTER_DEPARTURE = timedelta(hours=6)
FIELDS = ("flight_iata", "cs_flight_iata", "dep_iata", "arr_iata", "dep_time",
          "dep_estimated", "dep_delayed", "status")
_lock = asyncio.Lock()


def enabled():
    return os.getenv("AIRLABS_STATUS_ENABLED") == "1" and bool(os.getenv("AIRLABS_API_KEY", "").strip())


def _flight_number(value):
    if not isinstance(value, str):
        return None
    number = re.sub(r"[\s-]", "", value.upper())
    return number if re.fullmatch(r"[A-Z0-9]{2}[0-9]{1,4}[A-Z]?", number) and not number[:2].isdigit() else None


def _local_time(value):
    if not isinstance(value, str) or len(value) < 16 or len(value) > 40:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.replace(tzinfo=None, second=0, microsecond=0)
    except (ValueError, OverflowError):
        return None


def flight_targets(trip, now):
    """Require a full IATA flight number, both airports and a timezone-aware date."""
    if not isinstance(trip, dict) or trip.get("mode") != "avia":
        return []
    legs = trip.get("segments") or []
    if not legs:
        # A summary of a multi-leg itinerary is not a single identifiable flight.
        if trip.get("return_departure_at"):
            return []
        legs = [trip]
    targets = []
    for leg in legs:
        try:
            number = _flight_number(leg.get("service"))
            dep = _airport_code(leg.get("dep_iata")) or _airport_code(leg.get("from"))
            arr = _airport_code(leg.get("arr_iata")) or _airport_code(leg.get("to"))
            scheduled = _local_time(leg.get("departure_at"))
            instant = _instant(leg["departure_at"])
            if not number or not dep or not arr or not scheduled or instant is None or dep == arr:
                continue
            if not now - AFTER_DEPARTURE <= instant <= now + HORIZON:
                continue
            key = hashlib.sha256(f"{number}|{dep}|{arr}|{scheduled.isoformat()}".encode()).hexdigest()
            targets.append({"key": key, "number": number, "dep": dep, "arr": arr,
                            "scheduled": scheduled, "instant": instant})
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            continue
    return targets


def _event(row, target):
    status = row.get("status")
    if status == "cancelled":
        return "cancelled"
    if status != "scheduled":
        # The free plan does not guarantee status. Missing status must not
        # lead to a notification that contradicts a cancelled/departed flight.
        return None
    # Prefer the explicit estimated time. Do not equate absence with on-time.
    estimate = _local_time(row.get("dep_estimated"))
    if estimate is not None:
        delta = int((estimate - target["scheduled"]).total_seconds() // 60)
        if delta:
            return ("delayed:" if delta > 0 else "rescheduled:") + estimate.isoformat(timespec="minutes")
        if status == "scheduled":
            return "normal"
    delay = row.get("dep_delayed")
    if type(delay) is int and 0 < delay <= 1440:
        return "delay_minutes:" + str(delay)
    if type(delay) is int and delay == 0 and status == "scheduled":
        return "normal"
    return None


def observed_event(rows, target):
    matches = [row for row in rows if isinstance(row, dict)
               and target["number"] in (_flight_number(row.get("flight_iata")), _flight_number(row.get("cs_flight_iata")))
               and row.get("dep_iata") == target["dep"] and row.get("arr_iata") == target["arr"]
               and _local_time(row.get("dep_time")) == target["scheduled"]]
    if not matches:
        return None
    events = {_event(row, target) for row in matches}
    # Identical codeshare rows are harmless; conflicting observations are not.
    return next(iter(events)) if len(events) == 1 else None


async def reserve_request(sessions, now, limit=MONTH_LIMIT):
    month = now.strftime("%Y-%m")
    try:
        async with sessions() as session:
            session.add(FlightStatusQuota(month=month, used=0))
            await session.commit()
    except IntegrityError:
        pass
    async with sessions() as session:
        result = await session.execute(update(FlightStatusQuota).where(
            FlightStatusQuota.month == month, FlightStatusQuota.used < limit
        ).values(used=FlightStatusQuota.used + 1))
        await session.commit()
        return bool(result.rowcount)


async def _fetch_page(http, api_key, airport, airlines, offset):
    params = {"api_key": api_key, "dep_iata": airport, "airline_iata": ",".join(airlines),
              "limit": PAGE_SIZE, "offset": offset, "_fields": ",".join(FIELDS)}
    # No retry: even a failed request may count against the free allowance.
    async with http.get(ENDPOINT, params=params, allow_redirects=False) as response:
        if response.status != 200:
            raise RuntimeError("AirLabs request failed")
        result = await response.json()
    if not isinstance(result, dict) or result.get("error") or not isinstance(result.get("response"), list):
        raise RuntimeError("AirLabs invalid response")
    rows = result["response"]
    if len(rows) > PAGE_SIZE:
        raise RuntimeError("AirLabs invalid page size")
    # Persist only the allowlisted public operational fields.
    rows = [{field: row.get(field) for field in FIELDS
             if type(row.get(field)) in (str, int) and len(str(row[field])) <= 64}
            for row in rows if isinstance(row, dict)]
    meta = result.get("request")
    has_more = isinstance(meta, dict) and meta.get("has_more") in (True, 1)
    return rows, has_more


async def board(sessions, http, api_key, airport, airlines, now, *, fetch=_fetch_page, limit=MONTH_LIMIT):
    slot = now.replace(minute=0, second=0, microsecond=0)
    key = hashlib.sha256(f"{slot.isoformat()}|{airport}".encode()).hexdigest()
    try:
        async with sessions() as session:
            session.add(FlightStatusBoard(key=key, checked_at=now, rows=None))
            await session.commit()
    except IntegrityError:
        async with sessions() as session:
            existing = await session.get(FlightStatusBoard, key)
            return existing.rows if existing and isinstance(existing.rows, list) else []
    rows = []
    for page in range(MAX_PAGES):
        if not await reserve_request(sessions, now, limit):
            rows = []
            break
        try:
            part, more = await fetch(http, api_key, airport, airlines, page * PAGE_SIZE)
        except Exception:
            logger.warning("Flight status provider unavailable; response details suppressed")
            # No conclusions from failed or incomplete provider responses.
            rows = []
            break
        rows.extend(part)
        if not more:
            break
    else:
        # Page cap reached before the board was complete: do not infer a status.
        rows = []
    async with sessions() as session:
        await session.execute(update(FlightStatusBoard).where(FlightStatusBoard.key == key).values(rows=rows))
        await session.commit()
    return rows


async def _claim_event(sessions, owner, key, event, now):
    """Atomic per-recipient deduplication; normal state is silent on first observation."""
    try:
        async with sessions() as session:
            session.add(FlightStatusNotice(telegram_id=owner, flight_key=key,
                                           event=event, observed_at=now))
            await session.commit()
        return event != "normal"
    except IntegrityError:
        pass
    async with sessions() as session:
        changed = await session.execute(update(FlightStatusNotice).where(
            FlightStatusNotice.telegram_id == owner, FlightStatusNotice.flight_key == key,
            FlightStatusNotice.event != event, FlightStatusNotice.observed_at <= now
        ).values(event=event, observed_at=now))
        await session.commit()
        return bool(changed.rowcount)


def _message(target, event):
    header = f"✈️ {target['number']} · {target['dep']} → {target['arr']}\nПо билету: {target['scheduled']:%d.%m %H:%M}\n"
    if event == "cancelled":
        detail = "Рейс отменён по данным AirLabs."
    elif event == "normal":
        detail = "По данным AirLabs, рейс снова указан по исходному расписанию. Проверьте актуальность у перевозчика."
    else:
        kind, value = event.split(":", 1)
        if kind == "delay_minutes":
            detail = f"Ожидаемая задержка: {value} мин."
        else:
            stamp = datetime.fromisoformat(value)
            detail = ("Ожидается задержка." if kind == "delayed" else "Изменилось ожидаемое время отправления.")
            detail += f"\nНовое ожидаемое время: {stamp:%d.%m %H:%M} (местное)."
    return header + detail + "\nИсточник: AirLabs. Сверьте статус у авиакомпании или аэропорта."


async def monitor(bot, http, api_key, *, sessions=None, now=None, fetch=_fetch_page, limit=MONTH_LIMIT):
    sessions = sessions or async_session_maker
    now = now or utcnow()
    groups = defaultdict(dict)
    async with sessions() as session:
        trips = (await session.execute(select(PurchaseFollowup.telegram_id, PurchaseFollowup.trip).where(
            PurchaseFollowup.state == "yes"
        ))).all()
        await session.execute(delete(FlightStatusBoard).where(FlightStatusBoard.checked_at < now - timedelta(days=2)))
        await session.execute(delete(FlightStatusNotice).where(FlightStatusNotice.observed_at < now - timedelta(days=7)))
        await session.execute(delete(FlightStatusQuota).where(FlightStatusQuota.month < (now - timedelta(days=62)).strftime("%Y-%m")))
        await session.commit()
    for owner, trip in trips:
        for target in flight_targets(trip, now):
            group = groups[target["dep"]]
            entry = group.setdefault(target["key"], (target, set()))
            entry[1].add(owner)
    from bot.services import connection_watch
    watch_groups=defaultdict(list)
    for watch in await connection_watch.active_watches(sessions,now):
        for target in flight_targets(watch.route.get("flight"),now):
            groups[target["dep"]].setdefault(target["key"],(target,set()))
            watch_groups[target["key"]].append(watch)
    sent = 0
    # Most imminent departures first when the quota is nearly exhausted.
    for airport, flights in sorted(groups.items(), key=lambda item: min(t[0]["instant"] for t in item[1].values())):
        airlines = sorted({target["number"][:2] for target, _ in flights.values()})
        rows = await board(sessions, http, api_key, airport, airlines, now, fetch=fetch, limit=limit)
        for target, owners in flights.values():
            event = observed_event(rows, target)
            if event is None:
                continue
            for watch in watch_groups.get(target["key"],[]):
                owner=watch.telegram_id
                outcome=connection_watch.risk(watch.route,target,event,now)
                if outcome is None or not await connection_watch.still_active(sessions,owner,watch.watch_key,now):
                    continue
                state,left=outcome
                if not await _claim_event(sessions,owner,connection_watch.notice_key(watch.watch_key),state,now):
                    continue
                try:
                    await bot.send_message(owner,connection_watch.message(watch.route,target,state,left),
                        parse_mode=None,reply_markup=connection_watch.stop_keyboard(watch.watch_key))
                    sent+=1
                except Exception:
                    logger.warning("Connection notification delivery uncertain; details suppressed")
            for owner in sorted(owners):
                # Deletion since the group was built must not enable new notices.
                async with sessions() as session:
                    current = (await session.execute(select(PurchaseFollowup.trip).where(
                        PurchaseFollowup.telegram_id == owner, PurchaseFollowup.state == "yes"
                    ))).scalars().all()
                if not any(t["key"] == target["key"] for trip in current for t in flight_targets(trip, now)):
                    continue
                if not await _claim_event(sessions, owner, target["key"], event, now):
                    continue
                try:
                    await bot.send_message(owner, _message(target, event), parse_mode=None)
                    sent += 1
                except Exception:
                    # Telegram timeout may mean delivery succeeded. Do not blindly repeat.
                    logger.warning("Flight status notification delivery uncertain; details suppressed")
    return sent


async def check_flight_statuses(bot):
    if not enabled():
        return 0
    async with _lock:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                return await monitor(bot, http, os.environ["AIRLABS_API_KEY"].strip())
        except Exception:
            logger.warning("Flight status monitor failed; details suppressed")
            return 0
