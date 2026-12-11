"""Price alert entry points: no real provider requests or bookings."""
from datetime import date,timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.base import StorageKey

from bot.handlers import subscriptions,travel,search,tutu
from bot.services.notifications import notify_price_drop
from bot.keyboards.common_kb import subscription_keyboard

TODAY=date.today()
DAY=TODAY+timedelta(days=5)
RETURN=DAY+timedelta(days=3)

def subscription(**kw):
    return SimpleNamespace(**({"id":7,"transport":"avia","origin":"MOW","destination":"IST",
        "depart_date":DAY,"return_date":None,"last_price":1000,"max_price":None}|kw))

def callback(data,owner=42,chat=42):
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=chat),message_id=123,
        reply_markup=SimpleNamespace(inline_keyboard=[[SimpleNamespace(callback_data=data)]]),
        answer=AsyncMock(),edit_text=AsyncMock())
    return SimpleNamespace(data=data,from_user=SimpleNamespace(id=owner),message=message,answer=AsyncMock())

def state():
    return FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=1,chat_id=42,user_id=42))

@pytest.mark.asyncio
async def test_aviation_notification_contains_selected_day_and_filter():
    bot=SimpleNamespace(send_message=AsyncMock())
    assert await notify_price_drop(bot,42,subscription(depart_date=None),800,
        {"departure_at":DAY.isoformat(),"transfers":0},direct_only=True)
    kwargs=bot.send_message.await_args.kwargs
    rows=kwargs["reply_markup"].inline_keyboard
    assert rows[0][0].callback_data==f"subsearch:7:{DAY}:1"
    assert rows[1][0].text=="Проверить на Aviasales"
    assert "Купить на Aviasales" not in kwargs["text"]

@pytest.mark.asyncio
@pytest.mark.parametrize("mode",["bus","railway","etrain"])
async def test_ground_alert_preserves_transport(monkeypatch,mode):
    monkeypatch.setattr(subscriptions,"_alert_today",lambda:TODAY)
    load=AsyncMock(return_value=subscription(transport=mode,origin="Москва",destination="Тверь"))
    monkeypatch.setattr(subscriptions,"get_subscription",load)
    party=AsyncMock()
    monkeypatch.setattr(travel,"start_party_search",party)
    cb=callback("subtravel:7")
    s=state()
    await subscriptions.search_subscribed_transport(cb,s)
    load.assert_awaited_once_with(7,42)
    party.assert_awaited_once_with(cb.message,s,mode,"Москва","Тверь",DAY.isoformat(),42,
        source="alert",direct_only=False,return_day=None)

@pytest.mark.asyncio
@pytest.mark.parametrize("kind",["fixed","flexible","return"])
async def test_aviation_alert_preserves_actual_dates(monkeypatch,kind):
    monkeypatch.setattr(subscriptions,"_alert_today",lambda:TODAY)
    sub=subscription(depart_date=None if kind=="flexible" else DAY,
        return_date=RETURN if kind=="return" else None)
    monkeypatch.setattr(subscriptions,"get_subscription",AsyncMock(return_value=sub))
    party=AsyncMock()
    monkeypatch.setattr(travel,"start_party_search",party)
    cb=callback(f"subsearch:7:{DAY}:1")
    s=state()
    await subscriptions.search_subscribed_transport(cb,s)
    party.assert_awaited_once_with(cb.message,s,"avia","MOW","IST",DAY.isoformat(),42,
        source="alert",direct_only=True,return_day=RETURN.isoformat() if kind=="return" else None)

@pytest.mark.asyncio
@pytest.mark.parametrize("case",["other_chat","deleted","wrong_date","past","stale","wrong_mode","outside_window"])
async def test_alert_rejects_invalid_scope_or_date(monkeypatch,case):
    monkeypatch.setattr(subscriptions,"_alert_today",lambda:TODAY)
    sub=subscription()
    day=DAY
    if case=="wrong_date": day=DAY+timedelta(days=1)
    if case=="past": day=TODAY-timedelta(days=1); sub.depart_date=day
    if case=="wrong_mode": sub.transport="bus"
    if case=="outside_window": sub.depart_date=None; day=TODAY+timedelta(days=31)
    monkeypatch.setattr(subscriptions,"get_subscription",AsyncMock(return_value=None if case=="deleted" else sub))
    party=AsyncMock()
    monkeypatch.setattr(travel,"start_party_search",party)
    cb=callback(f"subsearch:7:{day}:0",chat=99 if case=="other_chat" else 42)
    if case=="stale": cb.message.reply_markup=None
    await subscriptions.search_subscribed_transport(cb,state())
    party.assert_not_awaited()

@pytest.mark.asyncio
async def test_flexible_management_alert_starts_date_picker(monkeypatch):
    monkeypatch.setattr(subscriptions,"get_subscription",AsyncMock(return_value=subscription(depart_date=None)))
    monkeypatch.setattr(subscriptions,"get_user_settings",AsyncMock(return_value=SimpleNamespace(direct_flights_only=True)))
    calendar=AsyncMock()
    monkeypatch.setattr(search,"open_route_calendar",calendar)
    key=subscription_keyboard(7,"MOW","IST").inline_keyboard[0][0].callback_data
    assert key=="subsearch:7"
    cb=callback(key)
    s=state()
    await subscriptions.search_subscribed_transport(cb,s)
    calendar.assert_awaited_once_with(cb.message,s,"MOW","IST",direct_only=True,source="alert")

@pytest.mark.asyncio
async def test_roundtrip_alert_search_keeps_return_and_direct_filter(monkeypatch):
    cb=callback("subsearch:7")
    s=state()
    # Use edit mode in the unit test so the real message ID is available.
    await travel.start_party_search(cb.message,s,"avia","MOW","IST",DAY.isoformat(),42,
        edit=True,source="alert",direct_only=True,return_day=RETURN.isoformat())
    data=await s.get_data()
    assert data["party_return_day"]==RETURN.isoformat()
    assert "обратно" in cb.message.edit_text.await_args.args[0]
    run=AsyncMock(return_value=True)
    monkeypatch.setattr(tutu,"_run_tutu_search",run)
    cb.data=f"party:{data['party_nonce']}:go"
    await travel.change_party(cb,s)
    run.assert_awaited_once_with(cb.message,"MOW","IST",DAY.isoformat(),owner_id=42,
        progress_message=cb.message,party={"adults":1,"children":0,"infants":0},
        return_date=RETURN.isoformat(),direct_only=True)

@pytest.mark.asyncio
async def test_ground_alert_does_not_expose_cached_checkout():
    bot=SimpleNamespace(send_message=AsyncMock())
    assert await notify_price_drop(bot,42,subscription(transport="bus",origin="Москва",destination="Тверь"),
        800,{"checkout_url":"https://bus.tutu.ru/old-checkout"})
    rows=bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
    assert rows[0][0].callback_data=="subtravel:7"
    assert not any(b.url for row in rows for b in row)
