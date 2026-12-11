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


def mixed_route(*, now=None):
    from bot.services.connection_planner import combine
    from datetime import timezone
    now=now or datetime.now(timezone.utc).replace(tzinfo=None)
    depart=(now+timedelta(hours=2)).replace(tzinfo=timezone.utc,second=0,microsecond=0)
    arrival=depart+timedelta(hours=3)
    onward=arrival+timedelta(hours=8)
    def row(mode,dep,arr,src,dst,number,key):
        ref={"transport":mode,"offer_hash":key,"departure_at":dep.isoformat()}
        if mode=="railway":
            ref.update(train_number=number,segment_hash="rail-ref")
        return {"transport":mode,"price":{"amount":1000,"currency":"RUB"},
            "checkout_ref":ref,"departure_at":dep.isoformat(),"arrival_at":arr.isoformat(),
            "legs":[{"segments":[{"from":src,"to":dst,"departure_at":dep.isoformat(),
                "arrival_at":arr.isoformat(),"voyage_no":number}]}]}
    a=row("avia",depart,arrival,"Сочи (AER)","Москва (SVO)","SU123","first")
    b=row("railway",onward,onward+timedelta(hours=4),"Москва — Белорусский вокзал (2000006)","Брест","003Б","second")
    r=combine(a,b,"avia","railway","Сочи","Москва","Брест",depart.date().isoformat(),onward.date().isoformat())
    assert r and r["minimum_wait_min"]==360
    return r, depart

@pytest.mark.parametrize("event,expected",[
    ("delay_minutes:120",("normal",360)),
    ("delay_minutes:121",("connection_risk",359)),
    ("delay_minutes:480",("connection_critical",0)),
    ("delay_minutes:600",("connection_critical",-120)),
    ("cancelled",("connection_cancelled",None)),
    ("normal",("normal",480)),
    ("delay_minutes:1441",None),
])
def test_connection_risk_is_conditional_and_boundary_checked(event,expected):
    from bot.services import connection_watch as w
    route,depart=mixed_route()
    snapshot=w.watch_snapshot(route)
    assert snapshot
    now=depart.replace(tzinfo=None)-timedelta(hours=1)
    target=f.flight_targets(snapshot["flight"],now)[0]
    assert w.risk(snapshot,target,event,now)==expected
    if expected and expected[0]=="connection_risk":
        msg=w.message(snapshot,target,*expected)
        assert "Если задержка отправления сохранится" in msg
        assert "359 мин" in msg
    assert w.risk(snapshot,target,event,now+timedelta(days=2)) is None

@pytest.mark.asyncio
async def test_connection_watch_uses_shared_board_and_dedup(sessions):
    from bot.services import connection_watch as w
    route,depart=mixed_route()
    now=depart.replace(tzinfo=None)-timedelta(hours=1,minutes=30)
    key=await w.activate_watch(42,route,sessions=sessions,now=now)
    assert key and await w.activate_watch(42,route,sessions=sessions,now=now)==key
    assert await w.activate_watch(43,route,sessions=sessions,now=now)==key
    assert not await w.stop_watch(99,key,sessions=sessions)
    snapshot=w.watch_snapshot(route,now=now)
    target=f.flight_targets(snapshot["flight"],now)[0]
    row={"flight_iata":target["number"],"dep_iata":target["dep"],"arr_iata":target["arr"],
         "dep_time":target["scheduled"].isoformat(),"status":"scheduled","dep_delayed":130}
    fetch=AsyncMock(return_value=([row],False))
    bot=SimpleNamespace(send_message=AsyncMock())
    assert await f.monitor(bot,None,"test",sessions=sessions,now=now,fetch=fetch)==2
    fetch.assert_awaited_once()
    assert {c.args[0] for c in bot.send_message.await_args_list}=={42,43}
    assert await f.monitor(bot,None,"test",sessions=sessions,now=now,fetch=fetch)==0
    assert await w.stop_watch(43,key,sessions=sessions)
    fetch.return_value=([{**row,"dep_delayed":140}],False)
    assert await f.monitor(bot,None,"test",sessions=sessions,now=now+timedelta(hours=1),fetch=fetch)==0
    fetch.return_value=([{**row,"dep_delayed":480}],False)
    assert await f.monitor(bot,None,"test",sessions=sessions,now=now+timedelta(hours=2),fetch=fetch)==1
    assert bot.send_message.await_args.args[0]==42
    assert "Критический риск" in bot.send_message.await_args.args[1]
    fetch.return_value=([{**row,"dep_delayed":0}],False)
    assert await f.monitor(bot,None,"test",sessions=sessions,now=now+timedelta(hours=3),fetch=fetch)==1
    assert "снова достаточен" in bot.send_message.await_args.args[1]
    assert await f.monitor(bot,None,"test",sessions=sessions,now=now+timedelta(days=2),fetch=fetch)==0
    assert not await w.still_active(sessions,42,key,now+timedelta(days=2))

@pytest.mark.asyncio
async def test_connection_watch_no_false_alert_on_incomplete_board(sessions):
    from bot.services import connection_watch as w
    route,depart=mixed_route()
    now=depart.replace(tzinfo=None)-timedelta(hours=1)
    assert await w.activate_watch(42,route,sessions=sessions,now=now)
    bot=SimpleNamespace(send_message=AsyncMock())
    fetch=AsyncMock(return_value=([],True))
    assert await f.monitor(bot,None,"test",sessions=sessions,now=now,fetch=fetch,limit=1)==0
    bot.send_message.assert_not_awaited()

def test_watch_excludes_ground_first_and_missing_flight_identity():
    from bot.services import connection_watch as w
    from copy import deepcopy
    route,_=mixed_route()
    reversed_route={**route,"legs":list(reversed(route["legs"]))}
    assert w.watch_snapshot(reversed_route) is None
    invalid=deepcopy(route)
    invalid["legs"][0]["offer"]["legs"][0]["segments"][0]["voyage_no"]="UNKNOWN"
    assert w.watch_snapshot(invalid) is None
