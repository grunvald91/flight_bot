"""Opt-in connection risk monitoring using the existing shared AirLabs board.

Only public itinerary facts are stored. A delayed departure is not a measured
arrival delay; all forecasts are explicitly conditional.
"""
import hashlib
from datetime import datetime
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from database.database import async_session_maker
from database.models import MixedConnectionWatch
from bot.services.purchase_followup import trip_from_offer, _instant, _trip_key, utcnow


def watch_snapshot(route, *, now=None):
    now=now or utcnow()
    try:
        first,second=route["legs"]
        if first["mode"]!="avia" or second["mode"] not in ("railway","bus"):
            return None
        a=trip_from_offer("avia",first["offer"])
        b=trip_from_offer(second["mode"],second["offer"])
        if not a or not b or len(a.get("segments") or [])!=1 or len(b.get("segments") or [])!=1:
            return None
        from bot.services.connection_planner import combine
        checked=combine(first["offer"],second["offer"],first["mode"],second["mode"],
                        first["origin"],route["hub"],second["destination"],first["day"],second["day"])
        if not checked:
            return None
        start,arrival,end=(_instant(a["departure_at"]),_instant(a["arrival_at"]),_instant(b["departure_at"]))
        if not start or not arrival or not end or not now<start<arrival<end:
            return None
        # The flight must be identifiable, even outside the polling window.
        from bot.services.flight_status import flight_targets
        if not flight_targets(a,start):
            return None
        return {"flight":a,"onward":b,"minimum_wait_min":checked["minimum_wait_min"]}
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
        return None


async def activate_watch(owner,route,*,sessions=None,now=None):
    if type(owner) is not int or owner<=0:
        return None
    snapshot=watch_snapshot(route,now=now)
    if snapshot is None:
        return None
    sessions=sessions or async_session_maker
    key=hashlib.sha256((_trip_key(snapshot["flight"])+_trip_key(snapshot["onward"])).encode()).hexdigest()[:32]
    async with sessions() as session:
        try:
            session.add(MixedConnectionWatch(telegram_id=owner,watch_key=key,route=snapshot,
                expires_at=_instant(snapshot["onward"]["departure_at"])))
            await session.commit()
        except IntegrityError:
            await session.rollback()
            if await session.get(MixedConnectionWatch,(owner,key)) is None:
                raise
    return key


async def stop_watch(owner,key,*,sessions=None):
    sessions=sessions or async_session_maker
    async with sessions() as session:
        result=await session.execute(delete(MixedConnectionWatch).where(
            MixedConnectionWatch.telegram_id==owner,MixedConnectionWatch.watch_key==key))
        await session.commit()
        return bool(result.rowcount)


async def active_watches(sessions,now):
    async with sessions() as session:
        await session.execute(delete(MixedConnectionWatch).where(MixedConnectionWatch.expires_at<=now))
        rows=(await session.execute(select(MixedConnectionWatch).where(MixedConnectionWatch.expires_at>now))).scalars().all()
        await session.commit()
        return rows


async def still_active(sessions,owner,key,now):
    async with sessions() as session:
        row=await session.get(MixedConnectionWatch,(owner,key))
        return bool(row and row.expires_at>now)


def notice_key(key):
    return hashlib.sha256(("mixed-connection:"+key).encode()).hexdigest()


def risk(route,target,event,now):
    """Classify only explicit observations, never missing provider data."""
    try:
        arrival=_instant(route["flight"]["arrival_at"])
        onward=_instant(route["onward"]["departure_at"])
        minimum=route["minimum_wait_min"]
        if not arrival or not onward or now>=onward or type(minimum) is not int or minimum<=0:
            return None
        gap=int((onward-arrival).total_seconds()//60)
        if gap<minimum:
            return None
        if event=="cancelled":
            return "connection_cancelled",None
        if event=="normal":
            return "normal",gap
        if event.startswith("delay_minutes:"):
            delay=int(event.split(":",1)[1])
        elif event.startswith(("delayed:","rescheduled:")):
            estimate=datetime.fromisoformat(event.split(":",1)[1])
            delay=max(0,int((estimate-target["scheduled"]).total_seconds()//60))
        else:
            return None
        if not 0<=delay<=1440:
            return None
        left=gap-delay
        if left<=0:
            return "connection_critical",left
        if left<minimum:
            return "connection_risk",left
        return "normal",left
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
        return None


def stop_keyboard(key):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="Отключить контроль пересадки",callback_data=f"mixstop:{key}")]])


def message(route,target,state,left):
    onward=route["onward"]
    mode="поезд" if onward["mode"]=="rail" else "автобус"
    service=onward.get("service") or ""
    departure=onward["departure_at"].replace("T"," ")[:16]
    header=f"Пересадка после рейса {target['number']}\nСледующий билет: {mode} {service} · {onward['from']} → {onward['to']}\nОтправление: {departure} (местное)."
    if state=="connection_cancelled":
        detail="AirLabs сообщает об отмене первого рейса. Проверьте альтернативу и условия изменения второго билета."
    elif state=="connection_critical":
        detail="Критический риск: если задержка отправления сохранится до прибытия, самолёт может прибыть не раньше отправления второго рейса."
    elif state=="connection_risk":
        detail=f"Если задержка отправления сохранится до прибытия, на пересадку останется около {left} мин вместо необходимого резерва {route['minimum_wait_min']} мин."
    else:
        detail="По последней оценке задержки отправления расчётный резерв снова достаточен. Это не гарантия стыковки."
    return header+"\n\n"+detail+"\nИсточник: AirLabs (отправление, не фактическое прибытие). Сверьте статус и варианты обмена у перевозчиков."
