"""Discovery purchase revalidates exact selected offers through the shared gateway."""
from datetime import date,timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.handlers import discover,travel,tutu
from bot.services import travel_checkout
from bot.services.discovery_archive import DiscoveryArchive

DAY=(date.today()+timedelta(days=30)).isoformat()
DEP=DAY+"T10:00:00+03:00"
ARR=DAY+"T12:00:00+03:00"


def offer():
    return {"transport":"avia","offer_id":"synthetic","departure_at":DEP,"arrival_at":ARR,
        "checkout_ref":{"offer_hash":"synthetic","departure_at":DEP},
        "price":{"amount":1000,"currency":"RUB"},
        "_discovery":{"destination_code":"IST","city":"Стамбул"},
        "legs":[{"segments":[{"voyage_no":"TEST-1","departure_at":DEP,"arrival_at":ARR,
            "from":{"code":"SVO"},"to":{"code":"IST"}}]}]}


def payload():
    return {"offers":[offer()],"meta":{"kind":"discover","owner_id":7,"chat_id":7,
            "origin":"MOW","departure_date":DAY}}


def callback(data="discbuy:abc:0",owner=7,chat=7):
    return SimpleNamespace(data=data,from_user=SimpleNamespace(id=owner),answer=AsyncMock(),
        message=SimpleNamespace(chat=SimpleNamespace(id=chat,type="private"),
            message_id=1,reply_markup=SimpleNamespace(inline_keyboard=[[SimpleNamespace(callback_data=data)]]),answer=AsyncMock(),edit_text=AsyncMock()))


@pytest.mark.asyncio
@pytest.mark.parametrize("action,use_profile",[
    ("discbuy",True),("discbook",True),("discsite",False)])
async def test_discovery_uses_common_gateway(monkeypatch,action,use_profile):
    cb=callback(action+":abc:0")
    p=payload()
    monkeypatch.setattr(discover,"tutu_search_cache",SimpleNamespace(get=lambda k:p))
    gateway=AsyncMock()
    monkeypatch.setattr(travel,"open_selected_travel_offer",gateway)
    await discover._open_discovery_checkout(cb,use_profile=use_profile)
    gateway.assert_awaited_once()
    args=gateway.await_args.args
    assert args[:3]==(cb,p["offers"][0],"avia")
    assert args[3]["origin"]=="MOW" and args[3]["destination"]=="IST"
    assert gateway.await_args.kwargs["use_profile"] is use_profile


@pytest.mark.asyncio
@pytest.mark.parametrize("owner,chat,kind",[(8,7,"discover"),(7,8,"discover"),(7,7,"tutu")])
async def test_discovery_cannot_checkout_other_scope(monkeypatch,owner,chat,kind):
    p=payload()
    p["meta"]["kind"]=kind
    monkeypatch.setattr(discover,"tutu_search_cache",SimpleNamespace(get=lambda k:p))
    gateway=AsyncMock()
    monkeypatch.setattr(travel,"open_selected_travel_offer",gateway)
    await discover.discovery_buy_link(callback(owner=owner,chat=chat))
    gateway.assert_not_awaited()


@pytest.mark.asyncio
async def test_archived_discovery_retains_route_and_refreshes_before_checkout(monkeypatch,tmp_path):
    archive=DiscoveryArchive(tmp_path/"discovery.sqlite3")
    archive.put("abc",payload())
    monkeypatch.setattr(discover,"discovery_archive",archive)
    monkeypatch.setattr(discover,"tutu_search_cache",SimpleNamespace(get=lambda k:None))
    refresh=AsyncMock(return_value=offer())
    monkeypatch.setattr(travel_checkout,"refresh_offer",refresh)
    monkeypatch.setattr(tutu,"_supports_saved_checkout",lambda x:True)
    launch=AsyncMock(return_value="https://example.invalid/#token=test")
    monkeypatch.setattr(tutu,"_direct_booking_url",launch)
    cb=callback()
    await discover.discovery_buy_link(cb)
    assert refresh.await_args.args[2:]==("avia","MOW","IST",DAY)
    expected=offer()
    launch.assert_awaited_once()
    actual,owner,chat=launch.await_args.args
    assert (owner,chat)==(7,cb.message.chat)
    assert {k:v for k,v in actual.items() if k!="booking_summary"}==expected
    summary=actual["booking_summary"]
    assert (summary["search_origin"],summary["search_destination"])==("MOW","IST")
    assert summary["departure_at"]==expected["departure_at"]
    assert summary["arrival_at"]==expected["arrival_at"]
    assert summary["price_amount"]==1000
    assert summary["price_currency"]=="RUB"
    assert summary["segments"][0]["flight"]=="TEST-1"


@pytest.mark.asyncio
async def test_legacy_missing_route_only_search_handoff(monkeypatch):
    p=payload()
    p["offers"][0]["_discovery"].pop("destination_code")
    monkeypatch.setattr(discover,"tutu_search_cache",SimpleNamespace(get=lambda k:p))
    gateway=AsyncMock()
    site=AsyncMock()
    monkeypatch.setattr(travel,"open_selected_travel_offer",gateway)
    monkeypatch.setattr(travel,"_travel_site_link",site)
    await discover.discovery_buy_link(callback())
    gateway.assert_not_awaited()
    assert site.await_args.kwargs["verified"] is False


@pytest.mark.asyncio
async def test_discovery_rejects_stale_markup(monkeypatch):
    p=payload()
    monkeypatch.setattr(discover,"tutu_search_cache",SimpleNamespace(get=lambda k:p))
    gateway=AsyncMock()
    monkeypatch.setattr(travel,"open_selected_travel_offer",gateway)
    cb=callback()
    cb.message.reply_markup=SimpleNamespace(inline_keyboard=[[SimpleNamespace(callback_data="discpage:abc:1")]])
    await discover.discovery_buy_link(cb)
    gateway.assert_not_awaited()


@pytest.mark.asyncio
async def test_discovery_without_active_keyboard_cannot_open_checkout(monkeypatch):
    monkeypatch.setattr(discover,"tutu_search_cache",SimpleNamespace(get=lambda k:payload()))
    gateway=AsyncMock()
    monkeypatch.setattr(travel,"open_selected_travel_offer",gateway)
    cb=callback()
    cb.message.reply_markup=None
    await discover.discovery_buy_link(cb)
    gateway.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,index",[("tutu",0),("discover",9),("discover",-1)])
async def test_discovery_navigation_rejects_wrong_kind_or_index(monkeypatch,kind,index):
    p=payload()
    p["meta"]["kind"]=kind
    monkeypatch.setattr(discover,"tutu_search_cache",SimpleNamespace(get=lambda k:p))
    cb=callback(f"discpage:abc:{index}")
    await discover.discovery_page(cb)
    cb.message.edit_text.assert_not_awaited()
