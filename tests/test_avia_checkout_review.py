"""Single-passenger price revalidation and ownerless legacy callbacks."""
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from bot.handlers import tutu,profile
from bot import passenger_web as web

def avia():
    dep=(datetime.now(timezone.utc)+timedelta(days=5)).replace(microsecond=0)
    arr=dep+timedelta(hours=2)
    ref={"offer_hash":"synthetic","departure_geo_city_id":1,"arrival_geo_city_id":2,
        "departure_at":dep.isoformat(),"passengers_full":1,"passengers_child":0,
        "passengers_infant":0,"service_class":"Y"}
    return {"checkout_ref":ref,"price":{"amount":1000,"currency":"RUB"},
        "departure_at":dep.isoformat(),"arrival_at":arr.isoformat(),
        "legs":[{"segments":[{"from":"MOW","to":"IST","voyage_no":"TEST-1",
            "departure_at":dep.isoformat(),"arrival_at":arr.isoformat()}]}]}

@pytest.mark.asyncio
async def test_new_single_avia_launch_requires_live_price(monkeypatch):
    item=avia()
    launch=AsyncMock(return_value="synthetic")
    monkeypatch.setattr(tutu,"create_web_launch",launch)
    assert await tutu._direct_booking_url(item,42,SimpleNamespace(type="private",id=42))
    payload=launch.await_args.kwargs["payload"]
    assert payload["require_live_avia"] is True
    snapshot=web._booking_snapshot({"passenger":{},"customer":{}},payload)
    assert snapshot["live_avia"] is True

@pytest.mark.asyncio
@pytest.mark.parametrize("change",["none","price","currency","expired","rotated_partial"])
async def test_single_live_recheck_refuses_changed_fares(monkeypatch,change):
    item=avia()
    summary=tutu._booking_summary(item)
    snapshot={"offer":dict(item["checkout_ref"]),"summary":summary,"live_avia":True}
    if change=="price":
        item["price"]["amount"]=1100
    if change=="currency":
        item["price"]["currency"]="USD"
    if change=="expired":
        snapshot["offer"]["departure_at"]=(datetime.now(timezone.utc)-timedelta(days=1)).isoformat()
    if change=="rotated_partial":
        item["checkout_ref"]["offer_hash"]="changed"
        summary["fare_conditions"]={"refundable":True}
    search=AsyncMock(return_value={"offers":[item],"meta":{"complete":change!="rotated_partial"}})
    monkeypatch.setattr(web.tutu_mcp,"search_avia_all",search)
    if change=="none":
        result=await web._recheck_group_avia(snapshot)
        assert result["offer_hash"]=="synthetic"
    else:
        with pytest.raises(HTTPException) as exc:
            await web._recheck_group_avia(snapshot)
        assert exc.value.status_code==409
    if change=="expired":
        search.assert_not_awaited()

@pytest.mark.asyncio
async def test_ownerless_legacy_callbacks_cannot_issue_checkout(monkeypatch):
    send=AsyncMock()
    book=AsyncMock()
    monkeypatch.setattr(tutu,"_send_checkout_link",send)
    monkeypatch.setattr(profile,"_book_with_profile",book)
    cb=SimpleNamespace(data="tutubuy:old",answer=AsyncMock())
    await tutu.cb_tutu_buy(cb)
    cb.data="tutubook:old"
    await profile.cb_book_with_profile(cb)
    send.assert_not_awaited()
    book.assert_not_awaited()
    assert cb.answer.await_count==2

@pytest.mark.asyncio
async def test_saved_avia_callback_requires_active_keyboard():
    cb=SimpleNamespace(data="tutubuychoice:abcdefghij:0:price",
        message=SimpleNamespace(reply_markup=None),answer=AsyncMock())
    assert await tutu._selected_saved_tutu_offer(cb) is None
    cb.answer.assert_awaited_once()
