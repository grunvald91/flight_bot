from datetime import date,datetime,timedelta,timezone
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.services.connection_planner import combine,flight_connection_status,search_combined
from bot.handlers import travel

DAY=(date.today()+timedelta(days=7)).isoformat()
START=datetime.fromisoformat(DAY+"T06:00:00+03:00")

def row(mode,dep,arr,src,dst,key="test"):
    ref={"transport":mode,"offer_hash":key,"departure_at":dep.isoformat()}
    if mode=="railway":
        ref.update(train_number="003Б",segment_hash="rail-ref")
    return {"transport":mode,"price":{"amount":1000,"currency":"RUB"},
            "checkout_ref":ref,"departure_at":dep.isoformat(),"arrival_at":arr.isoformat(),
            "legs":[{"segments":[{"from":src,"to":dst,"departure_at":dep.isoformat(),
                "arrival_at":arr.isoformat(),"voyage_no":"TEST"}]}]}

def connected(wait,*,separate=False,different=False,return_trip=False):
    a=row("avia",START,START+timedelta(hours=2),"AER","Москва (SVO)")
    b=row("avia",START+timedelta(hours=2,minutes=wait),START+timedelta(hours=4,minutes=wait),
          "Москва (DME)" if different else "Москва (SVO)","BQT")
    a["legs"].extend(b["legs"])
    if separate: a["checkout_ref"]["checkout_parts"]=[{},{}]
    if return_trip:
        a["checkout_ref"]["return_departure_at"]=b["departure_at"]
    return a

@pytest.mark.parametrize("wait,separate,different,expected",[
    (1085,False,False,"long"),(720,False,False,"ok"),(721,True,False,"long"),
    (179,True,False,"risky"),(180,True,False,"ok"),(359,False,True,"risky"),
    (360,False,True,"ok"),(-1,False,False,"risky")])
def test_flight_connection_policy(wait,separate,different,expected):
    assert flight_connection_status(connected(wait,separate=separate,different=different))==expected

def test_round_trip_stay_is_not_layover():
    assert flight_connection_status(connected(10080,return_trip=True))=="ok"

def test_connection_uses_actual_timezone_offsets():
    r=connected(180,separate=True)
    s=r["legs"][1]["segments"][0]
    s["departure_at"]=datetime.fromisoformat(s["departure_at"]).astimezone(timezone(timedelta(hours=2))).isoformat()
    assert flight_connection_status(r)=="ok"

def test_unknown_connection_time_is_not_recommended():
    r=connected(240,separate=True)
    r["legs"][0]["segments"][0].pop("arrival_at")
    assert flight_connection_status(r)=="unknown"

def legs(gap,reverse=False):
    modes=("railway","avia") if reverse else ("avia","railway")
    a=row(modes[0],START,START+timedelta(hours=2),"A","Москва",key="first")
    dep=START+timedelta(hours=2,minutes=gap)
    b=row(modes[1],dep,dep+timedelta(hours=4),"Москва","B",key="second")
    return a,b,modes,dep.date().isoformat()

@pytest.mark.parametrize("gap,reverse,ok",[(359,False,False),(360,False,True),(720,False,True),
    (721,False,False),(299,True,False),(300,True,True)])
def test_mixed_buffer_and_price(gap,reverse,ok):
    a,b,modes,day2=legs(gap,reverse)
    route=combine(a,b,*modes,"A","Москва","B",DAY,day2)
    assert bool(route)==ok
    if route:
        assert route["price"]=="2000" and route["wait_min"]==gap
        assert route["duration_min"]==gap+360

@pytest.mark.asyncio
async def test_mixed_live_search_only_verified_hub(monkeypatch):
    a,b,_,_=legs(420)
    async def avia(src,dst,d,**kw):
        if src=="A" and dst=="Москва" and d==DAY:
            return {"offers":[a],"meta":{"to":{"geo_id":"2657260"},"has_more":False}}
        return {"offers":[],"meta":{"has_more":False}}
    async def rail(src,dst,d,**kw):
        if src=="Москва" and dst=="B" and d==DAY:
            return {"offers":[b],"meta":{"from":{"geo_id":"2657260"},"has_more":False}}
        return {"offers":[],"meta":{"has_more":False}}
    client=SimpleNamespace(search_avia=AsyncMock(side_effect=avia),search_rail=AsyncMock(side_effect=rail))
    routes,partial=await search_combined(client,"A","B",DAY)
    assert len(routes)==1 and routes[0]["wait_min"]==420
    assert partial  # other queries cannot confirm hub metadata
    assert client.search_avia.await_count+client.search_rail.await_count<=20

def cb(data,owner=42,chat=42):
    return SimpleNamespace(data=data,from_user=SimpleNamespace(id=owner),
        message=SimpleNamespace(chat=SimpleNamespace(type="private",id=chat),
            reply_markup=SimpleNamespace(inline_keyboard=[[SimpleNamespace(callback_data=data)]]),
            answer=AsyncMock()),answer=AsyncMock())

def cached_route():
    a,b,modes,day2=legs(420)
    r=combine(a,b,*modes,"A","Москва","B",DAY,day2)
    return travel.tutu_search_cache.put({"meta":{"kind":"mixed","owner_id":42,"chat_id":42,
        "departure_date":DAY,"origin":"A","destination":"B"},"routes":[r]})

@pytest.mark.asyncio
async def test_mixed_check_blocks_unavailable_leg(monkeypatch):
    from bot.services import travel_checkout
    key=cached_route()
    check=AsyncMock(return_value=None)
    monkeypatch.setattr(travel_checkout,"refresh_offer",check)
    callback=cb(f"mixcheck:{key}:0")
    await travel.cb_mixed_check(callback)
    assert check.await_count==2
    assert "не подтверждается" in callback.message.answer.await_args.args[0]
    assert "reply_markup" not in callback.message.answer.await_args.kwargs

@pytest.mark.asyncio
async def test_mixed_unchecked_or_foreign_route_cannot_start_booking(monkeypatch):
    opener=AsyncMock()
    monkeypatch.setattr(travel,"open_selected_travel_offer",opener)
    key=cached_route()
    await travel.cb_mixed_leg(cb(f"mixleg:{key}:0:0"))
    await travel.cb_mixed_check(cb(f"mixcheck:{key}:0",owner=99,chat=99))
    opener.assert_not_awaited()

@pytest.mark.asyncio
async def test_mixed_recheck_and_separate_checkout(monkeypatch):
    from bot.services import travel_checkout
    key=cached_route()
    async def refresh(client,selected,*args):
        return deepcopy(selected)
    monkeypatch.setattr(travel_checkout,"refresh_offer",AsyncMock(side_effect=refresh))
    callback=cb(f"mixcheck:{key}:0")
    await travel.cb_mixed_check(callback)
    buttons=callback.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
    assert len(buttons)==2
    action=buttons[0][0].callback_data
    opener=AsyncMock()
    monkeypatch.setattr(travel,"open_selected_travel_offer",opener)
    await travel.cb_mixed_leg(cb(action))
    opener.assert_awaited_once()
    assert opener.await_args.args[2]=="avia"
    assert opener.await_args.args[3]["destination"]=="Москва"
