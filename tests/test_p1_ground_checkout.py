"""P1: reuse existing rail seat selection for a verified comparison result."""
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.handlers import travel, rail_seats
from bot.services import travel_checkout
from bot.services.tutu_mcp import SearchResultCache


DAY = (date.today() + timedelta(days=30)).isoformat()
DEP, ARR = DAY + "T10:00:00+03:00", DAY + "T12:00:00+03:00"


def train():
    details = {"departure_station_code": "1", "arrival_station_code": "2",
               "departure_at": DEP, "train_number": "TEST-1"}
    return {"transport": "railway", "offer_id": "test", "departure_at": DEP,
            "arrival_at": ARR, "price": {"amount": 1000, "currency": "RUB"},
            "details_ref": details, "checkout_ref": {**details, "offer_hash": "test", "segment_hash": "test"},
            "legs": [{"segments": [{"from": "A", "to": "B", "train_number": "TEST-1",
                                    "departure_at": DEP, "arrival_at": ARR}]}]}


def meta():
    return {"owner_id": 7, "chat_id": 7, "origin": "A", "destination": "B",
            "departure_date": DAY, "party": {"adults": 1, "children": 0, "infants": 0}}


def callback(data="travelbuy:abc:0"):
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=7), answer=AsyncMock(),
        message=SimpleNamespace(chat=SimpleNamespace(type="private", id=7),
            message_id=1, reply_markup=None,
            answer=AsyncMock(return_value=SimpleNamespace(message_id=2))))


@pytest.mark.parametrize("field,value", [
    ("train_number", "OTHER"), ("departure_station_code", "3"),
    ("arrival_station_code", "4"), ("departure_at", DAY + "T11:00:00+03:00"),
    ("transport", "bus"),
])
def test_conflicting_rail_checkout_reference_rejected(field, value):
    item = train()
    item["checkout_ref"][field] = value
    assert rail_seats.rail_selection_refs(item) is None


@pytest.mark.asyncio
async def test_selected_train_card_keeps_exact_train_and_usable_back_navigation(monkeypatch):
    cache = SearchResultCache()
    monkeypatch.setattr(travel, "tutu_search_cache", cache)
    cb, item = callback(), train()
    assert await travel._open_rail_checkout(cb, item, meta())
    markup = cb.message.answer.await_args.kwargs["reply_markup"]
    rows = [b for row in markup.inline_keyboard for b in row]
    assert len(rows) == 2
    assert rows[0].text == "Выбрать вагон и места"
    _, key, raw = rows[0].callback_data.split(":")
    data = cache.get(key)
    assert raw == "0" and data["offers"] == [item]
    assert data["meta"]["message_id"] == 2
    assert data["meta"]["selected_rail"] is True
    assert rows[1].callback_data == f"groundsite:{key}:0"
    cb.data = rows[0].callback_data
    cb.message.message_id = 2
    cb.message.reply_markup = markup
    start = AsyncMock()
    monkeypatch.setattr(rail_seats, "start_rail_selection", start)
    await travel.open_rail_seats(cb)
    start.assert_awaited_once_with(cb, key, data, 0)
    cb.message.message_id = 3
    await travel.open_rail_seats(cb)
    assert start.await_count == 1


@pytest.mark.asyncio
async def test_compare_rail_uses_existing_seat_flow_before_site(monkeypatch):
    cache = SearchResultCache()
    cb, item = callback(), train()
    key = cache.put({"offers": [item], "meta": {**meta(), "kind": "multitransport"}})
    cb.data = f"travelbuy:{key}:0"
    monkeypatch.setattr(travel, "tutu_search_cache", cache)
    monkeypatch.setattr(travel_checkout, "refresh_offer", AsyncMock(return_value=item))
    site = AsyncMock()
    monkeypatch.setattr(travel, "_travel_site_link", site)
    await travel.cb_travel_buy(cb)
    site.assert_not_awaited()
    assert cb.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.startswith("railopen:")


@pytest.mark.asyncio
async def test_selected_train_missing_details_does_not_invent_seat_reference():
    item = train()
    item.pop("details_ref")
    cb = callback()
    assert not await travel._open_rail_checkout(cb, item, meta())
    cb.message.answer.assert_not_awaited()


def test_electric_train_is_schedule_not_payment():
    item = {"transport": "etrain", "price": {"amount": 100, "currency": "RUB"},
            "departure_at": DEP, "checkout_ref": {"departure_etrain_id": 1}}
    text, markup = travel._ground_card("abc", {"offers": [item], "meta": {
        **meta(), "mode": "etrain", "page": 1, "has_next": False}})
    assert "не к оплате" in text
    assert any("Расписание" in b.text for row in markup.inline_keyboard for b in row)
