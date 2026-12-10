"""Regression coverage for travel comparison checkout; no live bookings."""
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.services.travel_checkout import choose_exact, refresh_offer, unwrap, valid_date


DAY = (date.today() + timedelta(days=30)).isoformat()
DEP = DAY + "T10:00:00+03:00"
ARR = DAY + "T12:00:00+03:00"


def offer(*, hash="a", number="SU123", price=1000, departure=DEP, arrival=ARR,
          mode="avia", origin="SVO", destination="LED"):
    return {"transport": mode, "departure_at": departure, "arrival_at": arrival,
            "checkout_ref": {"offer_hash": hash, "departure_at": departure},
            "price": {"amount": price, "currency": "RUB"},
            "legs": [{"segments": [{"voyage_no": number, "departure_at": departure,
                                    "arrival_at": arrival, "from": {"code": origin},
                                    "to": {"code": destination}}]}]}


def test_exact_hash_precedes_other_tariffs_and_price_can_change():
    selected = offer()
    fresh = offer(price=1200)
    assert choose_exact(selected, [offer(hash="other"), fresh], "avia", DAY) == fresh


def test_unique_full_itinerary_can_refresh_changed_hash():
    selected = offer()
    fresh = offer(hash="new")
    assert choose_exact(selected, [offer(hash="other", number="SU456"), fresh], "avia", DAY) == fresh


@pytest.mark.parametrize("changes", [
    {"number": "SU999"}, {"origin": "VKO"}, {"destination": "PKV"},
    {"departure": DAY + "T11:00:00+03:00"},
    {"arrival": DAY + "T13:00:00+03:00"}, {"mode": "bus"},
])
def test_same_reference_never_overrides_incompatible_itinerary(changes):
    assert choose_exact(offer(), [offer(**changes)], "avia", DAY) is None


def test_two_fares_for_same_itinerary_are_not_silently_substituted():
    assert choose_exact(offer(), [offer(hash="b"), offer(hash="c")], "avia", DAY) is None


def test_compact_reference_and_wrapper():
    raw = {"transport": "avia", "best_offer": {"checkout_ref": {"offer_hash": "a",
           "departure_at": DEP}, "departure_at": DEP}}
    assert choose_exact(raw, [offer()], "avia", DAY) == offer()
    wrapped = {"offer_id": "outer", "checkout_ref": {"offer_hash": "wrong"},
               "best_offer": {"offer_id": "other", "departure_at": DEP}}
    assert "checkout_ref" not in unwrap(wrapped)


def test_past_departure_rejected():
    past = (date.today() - timedelta(days=1)).isoformat()
    assert not valid_date(offer(departure=past + "T10:00:00+03:00"), past)


@pytest.mark.asyncio
async def test_partial_avia_result_only_allows_stable_reference():
    search = AsyncMock(return_value={"offers": [offer(hash="new")], "meta": {"complete": False}})
    client = SimpleNamespace(search_avia_all=search)
    assert await refresh_offer(client, offer(), "avia", "A", "B", DAY) is None
    search.return_value["offers"] = [offer()]
    assert await refresh_offer(client, offer(), "avia", "A", "B", DAY) == offer()
    search.assert_awaited_with("A", "B", DAY)


@pytest.mark.asyncio
async def test_ground_search_paginates_and_preserves_mode():
    selected = offer(mode="bus")
    search = AsyncMock(side_effect=[
        {"offers": [offer(mode="bus", hash="other", number="OTHER")], "meta": {"has_more": True}},
        {"offers": [selected], "meta": {"has_more": False}},
    ])
    client = SimpleNamespace(search_bus=search)
    assert await refresh_offer(client, selected, "bus", "A", "B", DAY) == selected
    assert search.await_count == 2


def callback(data="travelbuy:abc:0", owner=7, chat_id=7):
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=owner),
        answer=AsyncMock(), message=SimpleNamespace(
            chat=SimpleNamespace(type="private", id=chat_id),
            message_id=1, reply_markup=None, answer=AsyncMock()))


@pytest.mark.asyncio
async def test_compare_opens_existing_secure_avia_checkout(monkeypatch):
    from bot.handlers import travel, tutu
    from bot.services import travel_checkout
    cb = callback()
    selected, fresh = offer(), offer(price=1200)
    cache = SimpleNamespace(get=lambda key: {"offers": [selected], "meta": {
        "kind": "multitransport", "owner_id": 7, "chat_id": 7,
        "origin": "A", "destination": "B", "departure_date": DAY}})
    monkeypatch.setattr(travel, "tutu_search_cache", cache)
    refresh = AsyncMock(return_value=fresh)
    monkeypatch.setattr(travel_checkout, "refresh_offer", refresh)
    monkeypatch.setattr(tutu, "_supports_saved_checkout", lambda x: True)
    launch = AsyncMock(return_value="https://example.invalid/#token=test")
    monkeypatch.setattr(tutu, "_direct_booking_url", launch)
    site = AsyncMock()
    monkeypatch.setattr(travel, "_travel_site_link", site)
    await travel.cb_travel_buy(cb)
    launch.assert_awaited_once_with(fresh, 7, cb.message.chat)
    site.assert_not_awaited()
    assert cb.message.answer.await_count == 2
    assert "Цена изменилась" in cb.message.answer.await_args_list[0].args[0]
    assert cb.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].web_app


@pytest.mark.asyncio
async def test_return_leg_reverses_route_and_uses_return_date(monkeypatch):
    from bot.handlers import travel
    from bot.services import travel_checkout
    cb = callback("travelbuy:abc:1")
    selected = offer(mode="bus")
    monkeypatch.setattr(travel, "tutu_search_cache", SimpleNamespace(get=lambda key: {
        "trip_components": [None, selected, None],
        "meta": {"kind": "trip", "owner_id": 7, "chat_id": 7,
                 "origin": "A", "destination": "B", "departure_date": (date.today()+timedelta(days=20)).isoformat(),
                 "return_date": DAY}}))
    refresh = AsyncMock(return_value=None)
    monkeypatch.setattr(travel_checkout, "refresh_offer", refresh)
    site = AsyncMock()
    monkeypatch.setattr(travel, "_travel_site_link", site)
    await travel.cb_travel_buy(cb)
    refresh.assert_awaited_once_with(travel.tutu_mcp, selected, "bus", "B", "A", DAY)
    assert site.await_args.kwargs["verified"] is False


@pytest.mark.asyncio
async def test_compare_denies_other_chat_before_search(monkeypatch):
    from bot.handlers import travel
    from bot.services import travel_checkout
    cb = callback(chat_id=8)
    monkeypatch.setattr(travel, "tutu_search_cache", SimpleNamespace(get=lambda key: {
        "offers": [offer()], "meta": {"owner_id": 7, "chat_id": 7}}))
    refresh = AsyncMock()
    monkeypatch.setattr(travel_checkout, "refresh_offer", refresh)
    await travel.cb_travel_buy(cb)
    refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_ground_search_redirect_does_not_schedule_purchase(monkeypatch):
    from bot.handlers import travel
    from bot.services import purchase_followup
    cb = callback()
    link = "https://www.tutu.ru/synthetic"
    monkeypatch.setattr(travel.tutu_mcp, "create_checkout_link",
        AsyncMock(return_value={"kind": "search_redirect", "checkout_url": link}))
    followup = AsyncMock()
    monkeypatch.setattr(purchase_followup, "from_callback", followup)
    await travel._travel_site_link(cb, offer(mode="bus"), "bus", {})
    followup.assert_not_awaited()
    assert "не оплата" in cb.message.answer.await_args.args[0]
    assert cb.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url == link
