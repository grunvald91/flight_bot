"""Native dated purchase entry points; no real checkout or provider calls."""
from datetime import date,timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.handlers import favorites,history,search,travel
from bot.keyboards.common_kb import favorites_keyboard

DAY=(date.today()+timedelta(days=30)).isoformat()

def cb(data,owner=7,chat=7):
    return SimpleNamespace(data=data,from_user=SimpleNamespace(id=owner),
        answer=AsyncMock(),message=SimpleNamespace(chat=SimpleNamespace(id=chat,type="private"),
            message_id=1,reply_markup=None,answer=AsyncMock()))

def state():
    return SimpleNamespace(clear=AsyncMock())

@pytest.mark.asyncio
async def test_favorite_starts_native_route_calendar(monkeypatch):
    action=favorites_keyboard("MOW","LED").inline_keyboard[0][0]
    assert action.callback_data=="favsearch:MOW:LED"
    assert action.switch_inline_query_current_chat is None
    callback=cb(action.callback_data)
    monkeypatch.setattr(favorites,"get_favorites",AsyncMock(return_value=[SimpleNamespace(origin="MOW",destination="LED")]))
    calendar=AsyncMock()
    monkeypatch.setattr(search,"open_route_calendar",calendar)
    s=state()
    await favorites.cb_search_favorite(callback,s)
    calendar.assert_awaited_once_with(callback.message,s,"MOW","LED")
    s.clear.assert_awaited_once()

@pytest.mark.asyncio
@pytest.mark.parametrize("data,owner,chat,owned",[
    ("favsearch:MOW:LED",7,8,True),("favsearch:MOW:LED",7,7,False),
    ("favsearch:MOW:MOW",7,7,True),("favsearch:MOW:BAD!",7,7,True)])
async def test_favorite_rejects_unowned_invalid_routes(monkeypatch,data,owner,chat,owned):
    monkeypatch.setattr(favorites,"get_favorites",AsyncMock(return_value=[SimpleNamespace(origin="MOW",destination="LED")] if owned else []))
    calendar=AsyncMock()
    monkeypatch.setattr(search,"open_route_calendar",calendar)
    await favorites.cb_search_favorite(cb(data,owner,chat),state())
    calendar.assert_not_awaited()

@pytest.mark.asyncio
@pytest.mark.parametrize("valid",[True,False])
async def test_history_dated_repeat_uses_owned_future_date(monkeypatch,valid):
    day=date.fromisoformat(DAY) if valid else date.today()-timedelta(days=1)
    entry=SimpleNamespace(search_type="route",origin="MOW",destination="LED",depart_date=day,return_date=None)
    monkeypatch.setattr(history,"get_owned_search_entry",AsyncMock(return_value=entry))
    party=AsyncMock()
    monkeypatch.setattr(travel,"start_party_search",party)
    callback=cb("history:dated:12")
    s=state()
    await history.cb_history_repeat(callback,s)
    if valid:
        party.assert_awaited_once_with(callback.message,s,"avia","MOW","LED",DAY,7,edit=True)
    else:
        party.assert_not_awaited()

@pytest.mark.asyncio
async def test_fare_tutu_search_is_new_search_with_party_selection(monkeypatch):
    callback=cb("fare:abcdefghi:tutu:0")
    payload={"options":[{"departure_at":DAY+"T10:00:00+03:00"}],
        "meta":{"kind":"fare","owner_id":7,"chat_id":7,"message_id":1,
            "origin":"MOW","destination":"LED"}}
    monkeypatch.setattr(search,"_load_result",lambda k:payload)
    party=AsyncMock()
    monkeypatch.setattr(travel,"start_party_search",party)
    s=state()
    await search._fare_card_action(callback,s)
    party.assert_awaited_once_with(callback.message,s,"avia","MOW","LED",DAY,7)
    assert "не гарантированы" in callback.message.answer.await_args.args[0]

@pytest.mark.asyncio
async def test_fare_tutu_denies_stale_date(monkeypatch):
    callback=cb("fare:abcdefghi:tutu:0")
    payload={"options":[{"departure_at":(date.today()-timedelta(days=1)).isoformat()+"T10:00:00+03:00"}],
        "meta":{"kind":"fare","owner_id":7,"chat_id":7,"message_id":1,
            "origin":"MOW","destination":"LED"}}
    monkeypatch.setattr(search,"_load_result",lambda k:payload)
    party=AsyncMock()
    monkeypatch.setattr(travel,"start_party_search",party)
    await search._fare_card_action(callback,state())
    party.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_fare_tutu_preserves_direct_only(monkeypatch):
    callback=cb("fare:abcdefghi:tutu:0")
    payload={"options":[{"departure_at":DAY+"T10:00:00+03:00","transfers":0}],
        "meta":{"kind":"fare","owner_id":7,"chat_id":7,"message_id":1,
            "origin":"MOW","destination":"LED"}}
    monkeypatch.setattr(search,"_load_result",lambda k:payload)
    party=AsyncMock()
    monkeypatch.setattr(travel,"start_party_search",party)
    s=state()
    await search._fare_card_action(callback,s)
    party.assert_awaited_once_with(callback.message,s,"avia","MOW","LED",DAY,7,direct_only=True)
