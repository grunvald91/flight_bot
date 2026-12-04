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


@pytest.mark.asyncio
async def test_confirmed_ticket_and_two_reminders(sessions):
    await p.schedule_purchase_check(42, "avia", FLIGHT, now=NOW, sessions=sessions)
    row = (await rows(sessions))[0]
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)))
    await p.send_due_purchase_checks(bot, now=row.due_at, sessions=sessions)
    assert await p.answer_purchase_check(42, row.token, "yes", now=row.due_at, sessions=sessions)
    assert len(await p.confirmed_trips(42, sessions=sessions)) == 1
    assert not await p.confirmed_trips(43, sessions=sessions)
    assert not await p.remove_confirmed_trip(43, row.token, sessions=sessions)
    departure = datetime(2027, 1, 3, 5, 30)
    first = departure - timedelta(hours=24)
    assert await p.send_due_trip_reminders(bot, now=first-timedelta(seconds=1), sessions=sessions) == 0
    assert await p.send_due_trip_reminders(bot, now=first, sessions=sessions) == 1
    assert await p.send_due_trip_reminders(bot, now=first, sessions=sessions) == 0
    second = departure - timedelta(hours=6)
    assert await p.send_due_trip_reminders(bot, now=second, sessions=sessions) == 1
    assert bot.send_message.await_count == 3
    assert await p.remove_confirmed_trip(42, row.token, sessions=sessions)
    assert not await p.confirmed_trips(42, sessions=sessions)


@pytest.mark.asyncio
async def test_no_reminders_for_negative_or_missing_timezone(sessions):
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)))
    for owner, trip, answer in ((42, FLIGHT, "no"), (43, {**FLIGHT, "departure_at": "2027-01-03T08:30:00"}, "yes")):
        await p.schedule_purchase_check(owner, "avia", trip, now=NOW, sessions=sessions)
        row = (await rows(sessions))[-1]
        await p.send_due_purchase_checks(bot, now=row.due_at, sessions=sessions)
        assert await p.answer_purchase_check(owner, row.token, answer, now=row.due_at, sessions=sessions)
    assert await p.send_due_trip_reminders(bot, now=datetime(2027, 1, 2, 8), sessions=sessions) == 0
    assert not await p.confirmed_trips(42, sessions=sessions)
    assert "часового пояса" in p.confirmed_trip_text((await p.confirmed_trips(43, sessions=sessions))[0].trip)


def test_selected_suburban_offer_from_leg_stations():
    offer = {"legs": [{"from": {"station_name": "А"}, "to": {"station_name": "Б"},
                        "segments": [{"departure_at": "2027-01-03T08:30:00+03:00", "voyage_no": "6001"}]}]}
    trip = p.trip_from_offer("etrain", offer)
    assert trip["mode"] == "etrain" and trip["from"] == "А" and trip["to"] == "Б"


@pytest.mark.asyncio
async def test_removal_cancels_pending_reminders_and_stale_alert_is_skipped(sessions):
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)))
    for owner in (42, 43):
        await p.schedule_purchase_check(owner, "avia", FLIGHT, now=NOW, sessions=sessions)
    await p.send_due_purchase_checks(bot, now=NOW+p.DELAY, sessions=sessions)
    for row in await rows(sessions):
        assert await p.answer_purchase_check(row.telegram_id, row.token, "yes", now=row.due_at, sessions=sessions)
        if row.telegram_id == 42:
            assert await p.remove_confirmed_trip(42, row.token, sessions=sessions)
    departure = datetime(2027, 1, 3, 5, 30)
    assert await p.send_due_trip_reminders(bot, now=departure-timedelta(hours=6), sessions=sessions) == 1
    assert bot.send_message.await_args.args[0] == 43
    assert "за 6 ч" in bot.send_message.await_args.args[1]
    assert await p.send_due_trip_reminders(bot, now=departure, sessions=sessions) == 0


@pytest.mark.asyncio
async def test_distinct_rail_seats_and_stable_order(sessions):
    rail = {**FLIGHT, "segments": [], "service": "143Я", "car_number": "07", "seat_numbers": ["16", "14"]}
    assert await p.schedule_purchase_check(42, "rail", rail, now=NOW, sessions=sessions)
    assert not await p.schedule_purchase_check(42, "railway", {**rail, "seat_numbers": ["14", "16"]}, now=NOW, sessions=sessions)
    assert await p.schedule_purchase_check(42, "rail", {**rail, "seat_numbers": ["15"]}, now=NOW, sessions=sessions)
    assert await p.schedule_purchase_check(42, "rail", {**rail, "car_number": "08"}, now=NOW, sessions=sessions)
    assert "Вагон: 07" in p.prompt_text((await rows(sessions))[0].trip)
    assert "Места: 14, 16" in p.prompt_text((await rows(sessions))[0].trip)


@pytest.mark.asyncio
async def test_confirmed_trip_pagination(sessions):
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)))
    for i in range(7):
        assert await p.schedule_purchase_check(42, "bus", {**FLIGHT, "segments": [], "service": str(i)}, now=NOW, sessions=sessions)
    await p.send_due_purchase_checks(bot, now=NOW+p.DELAY, sessions=sessions)
    for row in await rows(sessions):
        assert await p.answer_purchase_check(42, row.token, "yes", now=row.due_at, sessions=sessions)
    first = await p.confirmed_trips(42, limit=5, sessions=sessions)
    second = await p.confirmed_trips(42, limit=5, offset=5, sessions=sessions)
    assert len(first) == 5 and len(second) == 2
    assert not {r.id for r in first} & {r.id for r in second}
    assert not await p.confirmed_trips(43, limit=5, offset=5, sessions=sessions)


@pytest.mark.asyncio
async def test_equivalent_offsets_do_not_duplicate_purchase(sessions):
    assert await p.schedule_purchase_check(42, "avia", FLIGHT, now=NOW, sessions=sessions)
    equivalent = {**FLIGHT, "departure_at": "2027-01-03T05:30:00Z",
                  "segments": [{**FLIGHT["segments"][0], "departure_at": "2027-01-03T05:30:00Z"}]}
    assert not await p.schedule_purchase_check(42, "avia", equivalent, now=NOW, sessions=sessions)


@pytest.mark.asyncio
async def test_expired_survey_rearms_before_cleanup(sessions):
    assert await p.schedule_purchase_check(42, "avia", FLIGHT, now=NOW, sessions=sessions)
    old = (await rows(sessions))[0]
    assert await p.schedule_purchase_check(42, "avia", FLIGHT, now=old.expires_at, sessions=sessions)
    new = (await rows(sessions))[0]
    assert old.token != new.token and new.due_at == old.expires_at + p.DELAY


@pytest.mark.asyncio
async def test_last_minute_purchase_can_still_be_saved(sessions):
    trip = {**FLIGHT, "departure_at": "2027-01-01T12:02:00Z", "segments": []}
    assert await p.schedule_purchase_check(42, "etrain", trip, now=NOW, sessions=sessions)
    row = (await rows(sessions))[0]
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)))
    assert await p.send_due_purchase_checks(bot, now=row.due_at, sessions=sessions) == 1
    assert await p.answer_purchase_check(42, row.token, "yes", now=row.due_at, sessions=sessions)
    assert len(await p.confirmed_trips(42, sessions=sessions)) == 1
    assert await p.send_due_trip_reminders(bot, now=row.due_at, sessions=sessions) == 0


def test_direct_trip_service_and_reverse_route_fallback():
    trip = p.trip_from_offer("rail", {"departure_at": "2027-01-03T08:30:00+03:00", "train_number": "143Я"},
                             {"origin": "Б", "destination": "А"})
    assert trip["from"] == "Б" and trip["to"] == "А" and trip["service"] == "143Я"


@pytest.mark.asyncio
async def test_calendar_export_only_confirmed_owner(sessions):
    await p.schedule_purchase_check(42, "avia", FLIGHT, now=NOW, sessions=sessions)
    row = (await rows(sessions))[0]
    assert await p.confirmed_trip(42, row.token, sessions=sessions) is None
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)))
    await p.send_due_purchase_checks(bot, now=row.due_at, sessions=sessions)
    assert await p.answer_purchase_check(42, row.token, "yes", now=row.due_at, sessions=sessions)
    assert await p.confirmed_trip(43, row.token, sessions=sessions) is None
    confirmed = await p.confirmed_trip(42, row.token, sessions=sessions)
    data = p.trip_calendar(confirmed.trip, confirmed.token, now=NOW).decode()
    assert "DTSTART:20270103T053000Z\r\n" in data
    assert "DTEND:20270103T090000Z\r\n" in data
    assert row.token not in data and "NEVER_SAVE" not in data and "example.invalid" not in data
    assert all(len(line.encode()) <= 75 for line in data.split("\r\n"))
    assert await p.remove_confirmed_trip(42, row.token, sessions=sessions)
    assert await p.confirmed_trip(42, row.token, sessions=sessions) is None


def test_calendar_round_trip_and_missing_timezone():
    summary = {**FLIGHT, "segments": [], "return_departure_at": "2027-01-10T10:00:00+03:00"}
    trip = p.normalize_trip("avia", summary)
    data = p.trip_calendar(trip, "test", now=NOW).decode()
    assert data.count("BEGIN:VEVENT") == 2
    assert "DTSTART:20270110T070000Z" in data
    assert "Сочи → Москва" in data
    unknown = p.normalize_trip("avia", {**summary, "return_departure_at":"2027-01-10T10:00:00"})
    assert p.trip_calendar(unknown, "test", now=NOW) is None
    assert p._ical_text("A,B;C\nD\\E") == r"A\,B\;C\nD\\E"


def test_calendar_rejects_inconsistent_segments_and_normalizes_timestamp():
    from datetime import timezone
    segment = FLIGHT["segments"][0]
    trip = p.normalize_trip("avia", FLIGHT)
    incomplete = {**trip, "departure_at": "2027-01-03T07:30:00+03:00"}
    assert p.trip_calendar(incomplete, "test", now=NOW) is None
    backwards = {**trip, "segments": [{**trip["segments"][0], "arrival_at": "2027-01-03T07:30:00+03:00"}]}
    assert p.trip_calendar(backwards, "test", now=NOW) is None
    malformed = {**trip, "segments": [{"departure_at": "invalid"}]}
    assert p.calendar_legs(malformed) == []
    aware = datetime.fromisoformat("2027-01-01T15:00:00+03:00")
    assert "DTSTAMP:20270101T120000Z" in p.trip_calendar(trip, "test", now=aware).decode()
