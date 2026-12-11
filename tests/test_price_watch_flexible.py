from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot.services import scheduler


def sub(**kw):
    return SimpleNamespace(**({"origin":"MOW", "destination":"IST", "depart_date":None,
        "return_date":None, "last_price":1000, "max_price":None} | kw))


def test_limit_crosses_once():
    assert scheduler._should_notify(sub(max_price=900), 900, 500)
    assert not scheduler._should_notify(sub(max_price=900, last_price=900), 900, 500)
    assert scheduler._should_notify(sub(), 500, 500)


@pytest.mark.asyncio
async def test_round_trip_exact_dates(monkeypatch):
    mock = AsyncMock(return_value=[
        {"price":100,"departure_at":"2026-12-01","return_at":"2026-12-05"},
        {"price":200,"departure_at":"2026-12-01","return_at":"2026-12-06"},
        {"price":1,"departure_at":"2026-12-02","return_at":"2026-12-06"},
    ])
    monkeypatch.setattr(scheduler.aviasales_api, "search_prices_for_dates", mock)
    result = await scheduler._subscription_tickets(sub(depart_date=date(2026,12,1),
        return_date=date(2026,12,6)), date(2026,11,24), False)
    assert [row["price"] for row in result] == [200]
    assert mock.call_args.kwargs["one_way"] is False
    assert mock.call_args.kwargs["return_date"] == "2026-12-06"


@pytest.mark.asyncio
async def test_window_crosses_month(monkeypatch):
    mock = AsyncMock(return_value=[
        {"price":100,"departure_at":"2026-11-23"},
        {"price":200,"departure_at":"2026-12-01"},
        {"price":300,"departure_at":"2026-12-24"},
    ])
    monkeypatch.setattr(scheduler.aviasales_api, "search_prices_for_dates", mock)
    rows = await scheduler._subscription_tickets(sub(), date(2026,11,24), False)
    assert {row["price"] for row in rows} == {200}
    assert [c.kwargs["depart_date"] for c in mock.call_args_list] == ["2026-11", "2026-12"]


def test_alert_entry_buttons():
    from bot.keyboards.common_kb import persistent_menu_keyboard, more_menu_keyboard, subscription_keyboard, subscriptions_list_keyboard, ticket_keyboard
    from bot.handlers.subscriptions import _subscriptions_header_keyboard, _subscription_manage_keyboard
    def callbacks(markup):
        return {button.callback_data for row in markup.inline_keyboard for button in row}
    assert not any("оповещени" in b.text.lower() for row in persistent_menu_keyboard().keyboard for b in row)
    assert any(b.text == "🔔 Мои оповещения" for row in more_menu_keyboard().keyboard for b in row)
    assert "watch:MOW:IST:2026-12-10:" in callbacks(ticket_keyboard("https://www.aviasales.ru", "MOW", "IST", depart_date="2026-12-10"))
    assert "alertnew:start" in callbacks(_subscriptions_header_keyboard())
    assert "alertnew:start" in callbacks(subscriptions_list_keyboard([(1,"MOW-IST",False,True)],0,8,1))
    assert "alerttest:send" in callbacks(_subscription_manage_keyboard(None))
    assert {"alertlimit:1", "alertcheck:1", "subact:notif:1", "subact:pause:1"} <= callbacks(subscription_keyboard(1))


def test_calendar_options_survive_month_navigation():
    from bot.keyboards.calendar_kb import calendar_keyboard
    for purpose, action in (("alertdep","alertnew:anydate"), ("alertret","alertnew:oneway")):
        markup = calendar_keyboard(purpose, 2027, 1)
        callbacks = {button.callback_data for row in markup.inline_keyboard for button in row}
        assert {action,"sublist:open"} <= callbacks


def test_target_parser():
    from bot.handlers.subscriptions import _target_price
    assert _target_price("15 000") == 15000
    assert _target_price("15\u00a0000") == 15000
    assert _target_price("-15000") is None
    assert _target_price("12.50") is None
    assert _target_price("50000000") is None


@pytest.mark.asyncio
async def test_hourly_and_manual_checks_share_baseline(monkeypatch):
    item = sub(id=7, is_paused=False, last_checked_at=None, min_price_drop=None, notify_enabled=True, last_price=1000)
    monkeypatch.setattr(scheduler, "get_subscription", AsyncMock(return_value=item))
    monkeypatch.setattr(scheduler, "get_user_settings", AsyncMock(return_value=SimpleNamespace(direct_flights_only=False, notifications_enabled=True, min_price_drop=100)))
    monkeypatch.setattr(scheduler, "_subscription_tickets", AsyncMock(return_value=[{"price":800}]))
    send = AsyncMock(return_value=False)
    write = AsyncMock()
    monkeypatch.setattr(scheduler, "notify_price_drop", send)
    monkeypatch.setattr(scheduler, "update_subscription_price", write)
    assert await scheduler.check_subscription(None,7,42,manual=True) == "delivery_failed"
    write.assert_not_awaited()
    send.return_value = True
    assert await scheduler.check_subscription(None,7,42) == "ok"
    write.assert_awaited_once_with(7,800)
    item.last_price = 800
    send.reset_mock()
    assert await scheduler.check_subscription(None,7,42) == "ok"
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_alert_button_flow(monkeypatch):
    from bot.handlers import subscriptions as handler
    class State:
        def __init__(self): self.data = {}; self.current = None
        async def clear(self): self.data.clear(); self.current = None
        async def set_state(self, value): self.current = value
        async def update_data(self, **kwargs): self.data.update(kwargs)
        async def get_data(self): return self.data.copy()
    state = State()
    user = SimpleNamespace(id=42, username="test", first_name="Test")
    message = SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=user, text="", answer=AsyncMock())
    callback = SimpleNamespace(message=message, from_user=user, answer=AsyncMock(), data="")
    monkeypatch.setattr(handler, "_ensure_user", AsyncMock())
    monkeypatch.setattr(handler.city_resolver, "resolve", lambda q: {"Москва":"MOW","Стамбул":"IST"}.get(q))
    monkeypatch.setattr(handler, "_alert_today", lambda: date(2026,11,24))
    monkeypatch.setattr(handler, "get_user_settings", AsyncMock(return_value=None))
    monkeypatch.setattr(handler, "_show_subscriptions_list", AsyncMock())
    add = AsyncMock(return_value=True)
    monkeypatch.setattr(handler, "add_subscription", add)
    await handler.alert_new_start(callback,state)
    assert state.current == handler.NewAlertStates.mode
    callback.data = "alertnew:mode:avia"
    await handler.alert_select_mode(callback,state)
    message.text="Москва"
    await handler.alert_origin(message,state)
    message.text="Стамбул"
    await handler.alert_destination(message,state)
    callback.data="caldate:alertdep:2026-12-01"
    await handler.alert_departure(callback,state)
    callback.data="caldate:alertret:2026-12-06"
    await handler.alert_return_date(callback,state)
    callback.data=f"alertnew:target:{state.data['alert_target_token']}:15000"
    await handler.alert_target_button(callback,state)
    add.assert_awaited_once_with(42,"MOW","IST",max_price=15000,depart_date=date(2026,12,1),return_date=date(2026,12,6))
    assert state.current is None


@pytest.mark.asyncio
async def test_alert_from_ticket_preserves_route_and_dates(monkeypatch):
    from bot.handlers import subscriptions as handler
    from bot.keyboards.common_kb import ticket_keyboard
    class State:
        def __init__(self): self.data = {}; self.current = None
        async def clear(self): self.data.clear(); self.current = None
        async def set_state(self, value): self.current = value
        async def update_data(self, **kwargs): self.data.update(kwargs)
        async def get_data(self): return self.data.copy()
    state = State()
    user = SimpleNamespace(id=42, username="test", first_name="Test")
    message = SimpleNamespace(chat=SimpleNamespace(type="private", id=42), message_id=10, from_user=user,
        answer=AsyncMock(), bot=SimpleNamespace(edit_message_reply_markup=AsyncMock()),
        reply_markup=ticket_keyboard("https://www.aviasales.ru", "MOW", "IST", depart_date="2026-12-10", return_date="2026-12-15"))
    callback = SimpleNamespace(message=message, from_user=user, answer=AsyncMock(), data="watch:MOW:IST:2026-12-10:2026-12-15")
    monkeypatch.setattr(handler, "_ensure_user", AsyncMock())
    monkeypatch.setattr(handler, "_alert_today", lambda: date(2026,12,2))
    monkeypatch.setattr(handler, "get_user_settings", AsyncMock(return_value=None))
    monkeypatch.setattr(handler, "_show_subscriptions_list", AsyncMock())
    add = AsyncMock(return_value=True)
    monkeypatch.setattr(handler, "add_subscription", add)
    await handler.alert_from_ticket(callback,state)
    assert state.current == handler.NewAlertStates.target
    callback.data = f"alertnew:target:{state.data['alert_target_token']}:15000"
    await handler.alert_target_button(callback,state)
    add.assert_awaited_once_with(42,"MOW","IST",max_price=15000,depart_date=date(2026,12,10),return_date=date(2026,12,15))
    markup = message.bot.edit_message_reply_markup.call_args.kwargs["reply_markup"]
    assert any(b.text == "✅ Слежение включено" for row in markup.inline_keyboard for b in row)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["railway", "bus", "etrain"])
async def test_ground_price_checks_do_not_mix_modes_or_dates(monkeypatch, mode):
    wrong = "bus" if mode != "bus" else "etrain"
    def variant(kind, day, amount, currency="RUB"):
        return {"transport": kind, "departure_at": day, "price": {"amount": amount, "currency": currency}}
    mock = AsyncMock(return_value={"variants": [
        variant(mode, "2026-12-10T09:00:00", 500.1),
        variant(wrong, "2026-12-10", 1),
        variant(mode, "2026-12-11", 2),
        variant(mode, "2026-12-10", 3, "USD"),
    ]})
    monkeypatch.setattr(scheduler.tutu_mcp, "search_multitransport", mock)
    aviation = AsyncMock()
    monkeypatch.setattr(scheduler.aviasales_api, "search_prices_for_dates", aviation)
    rows = await scheduler._subscription_tickets(sub(transport=mode, origin="Москва", destination="Тверь", depart_date=date(2026,12,10)), date(2026,12,2), True)
    assert [row["price"] for row in rows] == [501]
    assert mock.call_args.kwargs["modes"] == [mode]
    aviation.assert_not_awaited()


@pytest.mark.asyncio
async def test_ground_alert_from_comparison_is_owner_scoped(monkeypatch):
    from bot.handlers import subscriptions as handler
    from bot.services.tutu_mcp import tutu_search_cache
    class State:
        def __init__(self): self.data = {}; self.current = None
        async def clear(self): self.data.clear(); self.current = None
        async def set_state(self, value): self.current = value
        async def update_data(self, **kwargs): self.data.update(kwargs)
        async def get_data(self): return self.data.copy()
    state = State()
    user = SimpleNamespace(id=42, username="test", first_name="Test")
    message = SimpleNamespace(chat=SimpleNamespace(type="private", id=42), from_user=user, answer=AsyncMock())
    key = tutu_search_cache.put({"meta": {"kind":"multitransport","owner_id":42,"origin":"Москва","destination":"Тверь","departure_date":"2026-12-10","watch_modes":["railway"]}})
    callback = SimpleNamespace(message=message, from_user=SimpleNamespace(id=99), answer=AsyncMock(), data=f"groundwatch:{key}:railway")
    monkeypatch.setattr(handler, "_alert_today", lambda: date(2026,12,2))
    await handler.alert_from_ground(callback,state)
    assert state.current is None
    callback.from_user = user
    await handler.alert_from_ground(callback,state)
    assert state.current == handler.NewAlertStates.target
    monkeypatch.setattr(handler, "_ensure_user", AsyncMock())
    monkeypatch.setattr(handler, "get_user_settings", AsyncMock(return_value=None))
    monkeypatch.setattr(handler, "_show_subscriptions_list", AsyncMock())
    add = AsyncMock(return_value=True)
    monkeypatch.setattr(handler, "add_subscription", add)
    callback.data = f"alertnew:target:{state.data['alert_target_token']}:500"
    await handler.alert_target_button(callback,state)
    add.assert_awaited_once_with(42,"Москва","Тверь",max_price=500,depart_date=date(2026,12,10),return_date=None,transport="railway")


def test_ground_watch_buttons_and_card():
    from bot.handlers.travel import _transport_keyboard
    from bot.keyboards.common_kb import subscription_keyboard
    variants = [{"transport": "railway", "price": {"amount": 100, "currency": "RUB"}}]
    keys = [b.callback_data for row in _transport_keyboard("key", variants, {"bus":{"count":2},"etrain":{"count":1}}).inline_keyboard for b in row]
    assert {"groundwatch:key:railway","groundwatch:key:bus","groundwatch:key:etrain"} <= set(keys)
    card = subscription_keyboard(7,"Москва","Тверь",transport="railway")
    assert any(b.callback_data == "subtravel:7" for row in card.inline_keyboard for b in row)
    assert not any(b.switch_inline_query_current_chat for row in card.inline_keyboard for b in row)


@pytest.mark.asyncio
async def test_ground_notification_uses_tutu_and_route(monkeypatch):
    from bot.services.notifications import notify_price_drop
    bot = SimpleNamespace(send_message=AsyncMock())
    item = sub(id=7,transport="bus",origin="Москва",destination="Тверь",depart_date=date(2026,12,10))
    assert await notify_price_drop(bot,42,item,500,{"search_results_url":"https://bus.tutu.ru/"})
    kw = bot.send_message.call_args.kwargs
    assert "Автобус" in kw["text"] and "Aviasales" not in kw["text"]
    assert kw["reply_markup"].inline_keyboard[0][0].callback_data == "subtravel:7"
    assert kw["reply_markup"].inline_keyboard[1][0].url == "https://bus.tutu.ru/"


@pytest.mark.asyncio
async def test_manual_ground_alert_and_stale_target(monkeypatch):
    from bot.handlers import subscriptions as handler
    from bot.handlers.calendar import _calendar_active
    class State:
        def __init__(self): self.data = {}; self.current = None
        async def clear(self): self.data.clear(); self.current = None
        async def set_state(self, value): self.current = value
        async def get_state(self): return self.current.state if self.current else None
        async def update_data(self, **kwargs): self.data.update(kwargs)
        async def get_data(self): return self.data.copy()
    state = State()
    user = SimpleNamespace(id=42, username="test", first_name="Test")
    message = SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=user, text="", answer=AsyncMock())
    callback = SimpleNamespace(message=message, from_user=user, answer=AsyncMock(), data="")
    monkeypatch.setattr(handler, "_ensure_user", AsyncMock())
    monkeypatch.setattr(handler, "_alert_today", lambda: date(2026,12,2))
    monkeypatch.setattr(handler, "get_user_settings", AsyncMock(return_value=None))
    monkeypatch.setattr(handler, "_show_subscriptions_list", AsyncMock())
    add = AsyncMock(return_value=True)
    monkeypatch.setattr(handler, "add_subscription", add)
    await handler.alert_new_start(callback,state)
    callback.data = "alertnew:mode:etrain"
    await handler.alert_select_mode(callback,state)
    message.text = "Москва"
    await handler.alert_origin(message,state)
    message.text = "Тверь"
    await handler.alert_destination(message,state)
    assert await _calendar_active("alertground", state)
    assert not await _calendar_active("alertdep", state)
    await handler.alert_any_date(callback,state)
    assert state.current == handler.NewAlertStates.departure
    callback.data = "caldate:alertground:2026-12-10"
    await handler.alert_departure(callback,state)
    assert state.current == handler.NewAlertStates.target
    callback.data = "alertnew:target:old:50"
    await handler.alert_target_button(callback,state)
    add.assert_not_awaited()
    callback.data = f"alertnew:target:{state.data['alert_target_token']}:50"
    await handler.alert_target_button(callback,state)
    add.assert_awaited_once_with(42,"Москва","Тверь",max_price=50,depart_date=date(2026,12,10),return_date=None,transport="etrain")


@pytest.mark.asyncio
async def test_shared_ground_quote_per_batch(monkeypatch):
    item = sub(id=1,transport="bus",depart_date=date(2099,12,10),is_paused=False,last_checked_at=None,min_price_drop=None,notify_enabled=True)
    monkeypatch.setattr(scheduler, "get_subscription", AsyncMock(return_value=item))
    monkeypatch.setattr(scheduler, "get_user_settings", AsyncMock(return_value=None))
    quotes = AsyncMock(return_value=[{"price":1000}])
    monkeypatch.setattr(scheduler, "_subscription_tickets", quotes)
    monkeypatch.setattr(scheduler, "update_subscription_price", AsyncMock())
    cache = {}
    assert await scheduler.check_subscription(None,1,42,quote_cache=cache) == "ok"
    assert await scheduler.check_subscription(None,2,43,quote_cache=cache) == "ok"
    quotes.assert_awaited_once()


@pytest.mark.asyncio
async def test_legacy_subscription_schema_migrates_without_losing_rows():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from database.database import _ensure_price_subscriptions_columns
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE price_subscriptions (id INTEGER PRIMARY KEY, origin VARCHAR(10), destination VARCHAR(10))"))
            await conn.execute(text("INSERT INTO price_subscriptions VALUES (1, 'MOW', 'IST')"))
            await _ensure_price_subscriptions_columns(conn)
            await _ensure_price_subscriptions_columns(conn)
            row = (await conn.execute(text("SELECT origin, destination, transport FROM price_subscriptions"))).one()
            assert tuple(row) == ("MOW", "IST", "avia")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_subscription_crud_distinguishes_modes(monkeypatch):
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from database.models import Base, User
    from database import crud
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(crud,"async_session_maker",maker)
        async with maker() as session:
            session.add(User(telegram_id=42))
            await session.commit()
        for mode in ("avia","railway","bus","etrain"):
            assert await crud.add_subscription(42,"MOW","LED",depart_date=date(2099,12,10),transport=mode)
            assert not await crud.add_subscription(42,"MOW","LED",depart_date=date(2099,12,10),transport=mode)
        rows = await crud.get_subscriptions(42)
        assert {r.transport for r in rows} == {"avia","railway","bus","etrain"}
    finally:
        await engine.dispose()
