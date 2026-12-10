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


def test_connecting_train_does_not_open_single_car_selector():
    item = train()
    item["legs"][0]["segments"].append(dict(item["legs"][0]["segments"][0]))
    assert rail_seats.rail_selection_refs(item) is None


def test_conflicting_segment_station_rejected():
    item = train()
    item["details_ref"]["departure_geo_point_id"] = 1
    item["legs"][0]["segments"][0]["from_geo_point_id"] = 2
    assert rail_seats.rail_selection_refs(item) is None


@pytest.mark.asyncio
async def test_double_click_opens_only_one_rail_session(monkeypatch):
    import asyncio
    cb = callback()
    other = callback()
    entered, release = asyncio.Event(), asyncio.Event()

    async def open_once(*args):
        entered.set()
        await release.wait()

    opener = AsyncMock(side_effect=open_once)
    monkeypatch.setattr(rail_seats, "_start_rail_selection", opener)
    data = {"meta": meta(), "offers": [train()]}
    task = asyncio.create_task(rail_seats.start_rail_selection(cb, "abc", data, 0))
    await entered.wait()
    try:
        await rail_seats.start_rail_selection(other, "abc", data, 0)
        assert opener.await_count == 1
    finally:
        release.set()
        await task
    assert not rail_seats._opening


@pytest.mark.asyncio
async def test_return_to_train_invalidates_old_seat_session(monkeypatch):
    from bot.services import ticket_presentation
    cache, sessions = SearchResultCache(), SearchResultCache()
    monkeypatch.setattr(travel, "tutu_search_cache", cache)
    monkeypatch.setattr(rail_seats, "sessions", sessions)
    old = sessions.put({"synthetic": True})
    data = {"offers": [train()], "meta": {**meta(), "mode": "railway",
            "selected_rail": True, "page": 1, "message_id": 1, "rail_session_key": old}}
    key = cache.put(data)
    cb = callback(f"groundlist:{key}")
    cb.message.reply_markup = rail_seats.keyboard([[rail_seats.btn("Назад", cb.data)]])
    monkeypatch.setattr(ticket_presentation, "replace_text", AsyncMock(return_value=cb.message))
    await travel.ground_list(cb)
    assert sessions.get(old) is None
    assert "rail_session_key" not in data["meta"]


@pytest.mark.asyncio
async def test_search_redirect_from_selected_seats_is_not_checkout(monkeypatch):
    from bot.services import purchase_followup
    cb = callback()
    state = {"car": {"car_number": "1"}, "selected": ["12"], "fare": "REFUNDABLE",
             "confirmed_price": 1000, "count": 1, "checkout": train()["checkout_ref"]}
    monkeypatch.setattr(rail_seats, "_load_car", AsyncMock(return_value=state["car"]))
    monkeypatch.setattr(rail_seats, "common_fares", lambda *args: {"REFUNDABLE": 1000})
    link = "https://tutu.ru/search"
    monkeypatch.setattr(rail_seats.tutu_mcp, "create_checkout_link",
        AsyncMock(return_value={"kind": "search_redirect", "checkout_url": link}))
    followup = AsyncMock()
    monkeypatch.setattr(purchase_followup, "from_callback", followup)
    show = AsyncMock()
    monkeypatch.setattr(rail_seats, "_show", show)
    await rail_seats._checkout(cb, "abc", state)
    followup.assert_not_awaited()
    show.assert_not_awaited()
    assert "Места не подтверждены" in cb.message.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_rail_profile_launch_failure_does_not_bypass_form(monkeypatch):
    from bot.services import ground_booking, passenger_profile_store
    cb = callback()
    item = train()
    state = {"owner": 7, "origin": "A", "destination": "B", "count": 1,
             "details": item["details_ref"], "checkout": item["checkout_ref"],
             "car": {"car_number": "1"}, "selected": ["12"], "ground_meta": {},
             "message_id": 1}
    monkeypatch.setattr(rail_seats, "common_fares", lambda *args: {"REFUNDABLE": 1000})
    monkeypatch.setattr(ground_booking, "rail_payload", lambda *args: {"synthetic": True})
    monkeypatch.setattr(passenger_profile_store, "create_web_launch", AsyncMock(side_effect=RuntimeError))
    show = AsyncMock()
    monkeypatch.setattr(rail_seats, "_show", show)
    await rail_seats._confirm(cb, "abc", state, "REFUNDABLE")
    assert "предыдущий заказ" in show.await_args.args[2]
    assert all(":confirm:" not in (b.callback_data or "") for row in show.await_args.args[3] for b in row)
