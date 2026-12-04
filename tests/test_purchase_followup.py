from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from database.models import Base, PurchaseFollowup
from bot.services import purchase_followup as p

NOW=datetime(2027,1,1,12)
FLIGHT={"from":"Москва","to":"Сочи","departure_at":"2027-01-03T08:30:00+03:00",
        "arrival_at":"2027-01-03T12:00:00+03:00",
        "segments":[{"from":"Москва","to":"Сочи","departure_at":"2027-01-03T08:30:00+03:00",
                     "arrival_at":"2027-01-03T12:00:00+03:00","flight":"SU 123"}],
        "checkout_ref":{"offer_hash":"secret"},"document_number":"NEVER_SAVE","email":"never@example.invalid"}


@pytest_asyncio.fixture
async def sessions(tmp_path):
    engine=create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'purchase.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine,expire_on_commit=False)
    finally:
        await engine.dispose()


async def rows(sessions):
    async with sessions() as session:
        return (await session.execute(select(PurchaseFollowup).order_by(PurchaseFollowup.id))).scalars().all()


@pytest.mark.asyncio
async def test_due_after_five_minutes_restart_duplicate_and_owner(sessions):
    assert await p.schedule_purchase_check(42,"avia",FLIGHT,now=NOW,sessions=sessions)
    assert not await p.schedule_purchase_check(42,"plane",FLIGHT,now=NOW+timedelta(seconds=30),sessions=sessions)
    records=await rows(sessions)
    row=records[0]
    assert len(records)==1 and row.due_at==NOW+timedelta(minutes=5)
    assert "secret" not in repr(row.trip) and "NEVER_SAVE" not in repr(row.trip) and "example.invalid" not in repr(row.trip)
    bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)))
    assert not await p.answer_purchase_check(42,row.token,"yes",now=NOW,sessions=sessions)
    assert await p.send_due_purchase_checks(bot,now=NOW+timedelta(seconds=299),sessions=sessions)==0
    bot.send_message.assert_not_awaited()
    assert await p.send_due_purchase_checks(bot,now=row.due_at,sessions=sessions)==1
    assert await p.send_due_purchase_checks(bot,now=row.due_at+timedelta(seconds=15),sessions=sessions)==0
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[0]==42
    assert "напоминания о рейсе" in bot.send_message.await_args.args[1]
    assert bot.send_message.await_args.kwargs["parse_mode"] is None
    buttons=bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0]
    assert [b.callback_data for b in buttons]==[f"pcheck:{row.token}:yes",f"pcheck:{row.token}:no"]
    assert not await p.answer_purchase_check(43,row.token,"yes",now=row.due_at,sessions=sessions)
    assert await p.answer_purchase_check(42,row.token,"yes",now=row.due_at,sessions=sessions)
    assert not await p.answer_purchase_check(42,row.token,"no",now=row.due_at,sessions=sessions)
    assert (await rows(sessions))[0].state=="yes"
    assert not await p.schedule_purchase_check(42,"avia",FLIGHT,now=NOW+timedelta(hours=1),sessions=sessions)


@pytest.mark.asyncio
async def test_negative_rearm_and_old_callback_invalid(sessions):
    await p.schedule_purchase_check(42,"avia",FLIGHT,now=NOW,sessions=sessions)
    row=(await rows(sessions))[0]
    bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)))
    await p.send_due_purchase_checks(bot,now=row.due_at,sessions=sessions)
    assert await p.answer_purchase_check(42,row.token,"no",now=row.due_at,sessions=sessions)
    assert await p.schedule_purchase_check(42,"avia",FLIGHT,now=NOW+timedelta(minutes=10),sessions=sessions)
    assert not await p.schedule_purchase_check(42,"avia",FLIGHT,now=NOW+timedelta(minutes=11),sessions=sessions)
    new=(await rows(sessions))[0]
    assert new.token!=row.token and new.state=="pending"
    assert not await p.answer_purchase_check(42,row.token,"yes",now=new.due_at,sessions=sessions)


@pytest.mark.asyncio
async def test_expired_or_ambiguous_delivery_never_repeated(sessions):
    await p.schedule_purchase_check(42,"avia",FLIGHT,now=NOW,sessions=sessions)
    row=(await rows(sessions))[0]
    bot=SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError()))
    assert await p.send_due_purchase_checks(bot,now=row.due_at,sessions=sessions)==0
    assert await p.send_due_purchase_checks(bot,now=row.due_at+timedelta(minutes=1),sessions=sessions)==0
    bot.send_message.assert_awaited_once()
    assert (await rows(sessions))[0].state=="failed"
    assert not await p.answer_purchase_check(42,row.token,"yes",now=row.expires_at,sessions=sessions)


@pytest.mark.asyncio
async def test_owner_scope_and_separate_trips(sessions,monkeypatch):
    spy=AsyncMock(return_value=True)
    monkeypatch.setattr(p,"safe_schedule",spy)
    cb=SimpleNamespace(from_user=SimpleNamespace(id=42),message=SimpleNamespace(chat=SimpleNamespace(id=-1,type="group")))
    assert not await p.from_callback(cb,"avia",FLIGHT)
    spy.assert_not_awaited()
    cb.message.chat=SimpleNamespace(id=42,type="private")
    assert await p.from_callback(cb,"avia",FLIGHT)
    spy.assert_awaited_once()
    assert await p.schedule_purchase_check(42,"avia",FLIGHT,now=NOW,sessions=sessions)
    assert await p.schedule_purchase_check(43,"avia",FLIGHT,now=NOW,sessions=sessions)
    assert await p.schedule_purchase_check(42,"bus",{**FLIGHT,"segments":[]},now=NOW,sessions=sessions)
    assert len(await rows(sessions))==3


def test_return_and_ground_identity_from_public_offers():
    a=FLIGHT["segments"][0]
    b={"from":"Сочи","to":"Москва","departure_at":"2027-01-10T10:00:00+03:00","flight":"SU 124"}
    row={"legs":[{"segments":[a]},{"segments":[b]}],"checkout_ref":{"return_departure_at":b["departure_at"]}}
    trip=p.trip_from_offer("avia",row)
    assert trip["to"]=="Сочи" and trip["return_departure_at"]==b["departure_at"]
    assert "весь маршрут" in p.prompt_text(trip)
    assert p.trip_from_offer("avia",{"legs":[{"segments":[a]}],"checkout_ref":row["checkout_ref"]}) is None
    rail=p.normalize_trip("railway",{"from":"Москва","to":"Смоленск","departure_at":"2027-01-03T08:30:00+03:00","car_number":"07","seat_numbers":["14","16"],"service":"143Я"})
    assert rail["mode"]=="rail" and rail["seat_numbers"]==["14","16"]
    assert p.normalize_trip("hotel",FLIGHT) is None
    assert p.normalize_trip("avia",{**FLIGHT,"departure_at":"invalid"}) is None


@pytest.mark.asyncio
async def test_two_workers_claim_only_one_delivery(sessions):
    import asyncio
    await p.schedule_purchase_check(42,"avia",FLIGHT,now=NOW,sessions=sessions)
    bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)))
    sent=await asyncio.gather(*(p.send_due_purchase_checks(bot,now=NOW+p.DELAY,sessions=sessions) for _ in range(2)))
    assert sum(sent)==1
    bot.send_message.assert_awaited_once()
