from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.services import flight_status as f
from bot.services import purchase_followup as p
from database.models import Base, FlightStatusQuota

NOW = datetime(2027, 1, 1, 12)
TRIP = {"from": "Москва (SVO)", "to": "Сочи (AER)",
        "departure_at": "2027-01-01T20:00:00+03:00", "service": "SU-123"}
ROW = {"flight_iata": "SU123", "dep_iata": "SVO", "arr_iata": "AER",
       "dep_time": "2027-01-01 20:00", "status": "scheduled", "dep_estimated": "2027-01-01 21:00"}


@pytest_asyncio.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'status.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def confirm(owner, sessions, trip=TRIP):
    assert await p.schedule_purchase_check(owner, "avia", trip, now=NOW-timedelta(minutes=6), sessions=sessions)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)))
    await p.send_due_purchase_checks(bot, now=NOW, sessions=sessions)
    token = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.split(":")[1]
    assert await p.answer_purchase_check(owner, token, "yes", now=NOW, sessions=sessions)
    return token


def test_exact_identity_and_no_false_cancellation():
    target = f.flight_targets(p.normalize_trip("avia", TRIP), NOW)[0]
    assert f.observed_event([ROW], target) == "delayed:2027-01-01T21:00"
    assert f.observed_event([], target) is None
    assert f.observed_event([{**ROW, "dep_time": "2027-01-02 20:00", "status": "cancelled"}], target) is None
    assert f.observed_event([{**ROW, "arr_iata": "VKO", "status": "cancelled"}], target) is None
    assert f.observed_event([{**ROW, "status": "cancelled"}, ROW], target) is None
    assert f.observed_event([{**ROW, "status": "cancelled"}], target) == "cancelled"
    assert f.observed_event([{**ROW, "dep_estimated": None, "status": "scheduled"}], target) is None
    assert f.observed_event([{**ROW, "dep_estimated": "2027-01-01 19:45"}], target) == "rescheduled:2027-01-01T19:45"
    assert not f.flight_targets(p.normalize_trip("avia", {**TRIP, "departure_at": "2027-01-01T20:00:00"}), NOW)


@pytest.mark.asyncio
async def test_batch_multiple_passengers_and_flights_and_dedup(sessions):
    await confirm(42, sessions)
    await confirm(43, sessions)
    second = {**TRIP, "service": "SU124", "departure_at": "2027-01-01T21:00:00+03:00"}
    await confirm(44, sessions, second)
    second_row = {**ROW, "flight_iata": "SU124", "dep_time": "2027-01-01 21:00", "status": "cancelled"}
    fetch = AsyncMock(return_value=([ROW, second_row], False))
    bot = SimpleNamespace(send_message=AsyncMock())
    assert await f.monitor(bot, None, "test-key", sessions=sessions, now=NOW, fetch=fetch) == 3
    fetch.assert_awaited_once_with(None, "test-key", "SVO", ["SU"], 0)
    assert await f.monitor(bot, None, "test-key", sessions=sessions, now=NOW, fetch=fetch) == 0
    fetch.assert_awaited_once()
    assert await f.monitor(bot, None, "test-key", sessions=sessions, now=NOW+timedelta(hours=1), fetch=fetch) == 0
    assert fetch.await_count == 2
    fetch.return_value = ([{**ROW, "status": "cancelled"}, second_row], False)
    assert await f.monitor(bot, None, "test-key", sessions=sessions, now=NOW+timedelta(hours=2), fetch=fetch) == 2
    assert {call.args[0] for call in bot.send_message.await_args_list[-2:]} == {42, 43}


@pytest.mark.asyncio
async def test_budget_and_pagination(sessions):
    await confirm(42, sessions)
    fetch = AsyncMock(return_value=([], True))
    bot = SimpleNamespace(send_message=AsyncMock())
    assert await f.monitor(bot, None, "test-key", sessions=sessions, now=NOW, fetch=fetch, limit=2) == 0
    assert [call.args[-1] for call in fetch.await_args_list] == [0, 50]
    await f.monitor(bot, None, "test-key", sessions=sessions, now=NOW+timedelta(hours=1), fetch=fetch, limit=2)
    assert fetch.await_count == 2
    async with sessions() as session:
        quota = (await session.execute(select(FlightStatusQuota))).scalar_one()
        assert quota.used == 2
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_deleted_ticket_and_disabled_provider(sessions, monkeypatch):
    token = await confirm(42, sessions)
    assert await p.remove_confirmed_trip(42, token, sessions=sessions)
    fetch = AsyncMock()
    bot = SimpleNamespace(send_message=AsyncMock())
    assert await f.monitor(bot, None, "test-key", sessions=sessions, now=NOW, fetch=fetch) == 0
    fetch.assert_not_awaited()
    monkeypatch.setenv("AIRLABS_API_KEY", "synthetic")
    monkeypatch.setenv("AIRLABS_STATUS_ENABLED", "0")
    assert await f.check_flight_statuses(bot) == 0
    bot.send_message.assert_not_awaited()

@pytest.mark.asyncio
async def test_partial_board_never_notifies(sessions):
    await confirm(42, sessions)
    bot = SimpleNamespace(send_message=AsyncMock())
    fetch = AsyncMock(return_value=([ROW], True))
    assert await f.monitor(bot, None, "test-key", sessions=sessions, now=NOW, fetch=fetch, limit=1) == 0
    assert fetch.await_count == 1
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_page_cap_never_uses_incomplete_board(sessions):
    await confirm(42, sessions)
    bot = SimpleNamespace(send_message=AsyncMock())
    fetch = AsyncMock(return_value=([ROW], True))
    assert await f.monitor(bot, None, "test-key", sessions=sessions, now=NOW, fetch=fetch) == 0
    assert fetch.await_count == f.MAX_PAGES
    bot.send_message.assert_not_awaited()


def test_missing_status_never_notifies():
    target = f.flight_targets(p.normalize_trip("avia", TRIP), NOW)[0]
    assert f.observed_event([{k: v for k, v in ROW.items() if k != "status"}], target) is None
