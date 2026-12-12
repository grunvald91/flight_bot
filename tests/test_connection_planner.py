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

@pytest.mark.parametrize("gap,reverse,ok",[(419,False,False),(420,False,True),(720,False,True),
    (721,False,False),(359,True,False),(360,True,True)])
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


def bus_row(dep,arr,src,dst,key="bus"):
    r=row("bus",dep,arr,src,dst,key)
    ref=r["checkout_ref"]
    ref.update(departure_id="route-dep",arrival_id="route-arr",passengers=1,passengers_adult=1,passengers_child=0,
               departure_stop_id="11",arrival_stop_id="22")
    seg=r["legs"][0]["segments"][0]
    seg.update(voyage_no=None,carrier="TEST-BUS",from_geo_point_id=11,to_geo_point_id=22)
    return r

@pytest.mark.parametrize("first,second,gap,ok",[
    ("avia","bus",419,False),("avia","bus",420,True),("bus","avia",359,False),("bus","avia",360,True),
    ("railway","bus",239,False),("railway","bus",240,True),("bus","railway",240,True),
    ("bus","railway",721,False)])
def test_bus_combinations_and_buffer(first,second,gap,ok):
    dep=START+timedelta(hours=2,minutes=gap)
    a=bus_row(START,START+timedelta(hours=2),"A","Москва") if first=="bus" else row(first,START,START+timedelta(hours=2),"A","Москва")
    b=bus_row(dep,dep+timedelta(hours=4),"Москва","B") if second=="bus" else row(second,dep,dep+timedelta(hours=4),"Москва","B")
    route=combine(a,b,first,second,"A","Москва","B",DAY,dep.date().isoformat())
    assert bool(route)==ok
    if route:
        assert route["price"]=="2000"
        assert "Автобус" in travel._mixed_text(route)
        assert "TEST-BUS" in travel._mixed_text(route)

@pytest.mark.parametrize("bad",["party","stop","carrier"])
def test_bus_leg_with_unconfirmed_identity_is_rejected(bad):
    # Use a valid connection window so only the malformed bus identity can fail.
    dep=START+timedelta(hours=9)
    a=row("avia",START,START+timedelta(hours=2),"A","Москва")
    b=bus_row(dep,dep+timedelta(hours=4),"Москва","B")
    if bad=="party":
        b["checkout_ref"].update(passengers=2,passengers_adult=1,passengers_child=1)
    elif bad=="stop":
        b["checkout_ref"]["departure_stop_id"]="other"
    else:
        b["legs"][0]["segments"][0].pop("carrier")
    assert combine(a,b,"avia","bus","A","Москва","B",DAY,dep.date().isoformat()) is None

@pytest.mark.asyncio
async def test_four_hubs_cached_bus_search_and_request_budget():
    from bot.services.connection_planner import HUBS,MAX_SEARCH_CALLS
    dep=START+timedelta(hours=9)
    a=row("avia",START,START+timedelta(hours=2),"A","Казань")
    b=bus_row(dep,dep+timedelta(hours=4),"Казань","B")
    ids={name:hid for name,hid,_ in HUBS}
    calls=[]
    async def lookup(mode,src,dst,d,**kw):
        calls.append((mode,src,dst,d))
        meta={"has_more":False,"from":{"geo_id":ids.get(src,"origin")},"to":{"geo_id":ids.get(dst,"destination")}}
        items=[a] if (mode,src,dst,d)==("avia","A","Казань",DAY) else [b] if (mode,src,dst,d)==("bus","Казань","B",DAY) else []
        return {"offers":items,"meta":meta}
    client=SimpleNamespace(search_avia=lambda *a,**kw:lookup("avia",*a,**kw),
        search_rail=lambda *a,**kw:lookup("railway",*a,**kw),
        search_bus=lambda *a,**kw:lookup("bus",*a,**kw))
    routes,partial=await search_combined(client,"A","B",DAY)
    assert len(routes)==1 and routes[0]["hub"]=="Казань"
    assert routes[0]["legs"][1]["mode"]=="bus"
    assert not partial
    assert len(calls)==len(set(calls))<=MAX_SEARCH_CALLS


@pytest.mark.parametrize("airport,mode,terminal,minutes,minimum",[
    ("SVO","railway","Москва — Белорусский вокзал (2000006)",51,360),
    ("DME","railway","Москва — Белорусский вокзал (2000006)",67,367),
    ("SVO","railway","Москва — Курский вокзал (2000001)",61,361),
    ("DME","bus","Автовокзал Котельники",88,388),
    ("SVO","bus","Международный автовокзал Северные Ворота",54,360),
    ("VKO","railway","Москва — Белорусский вокзал (2000006)",None,420),
])
def test_node_specific_transfer_budget(airport,mode,terminal,minutes,minimum):
    from bot.services.transfer_times import transfer_budget
    r=transfer_budget("Москва","avia",mode,{"to":f"Москва ({airport}), терм. B"},{"from":terminal})
    assert r["minutes"]==minutes and r["minimum"]==minimum
    assert bool(r["source"])==(minutes is not None)

def test_unknown_and_reverse_directions_not_fabricated():
    from bot.services.transfer_times import transfer_budget
    a={"to":"Москва (SVO)"}
    b={"from":"Москва — Белорусский вокзал (2000006)"}
    assert transfer_budget("Минск","avia","railway",a,b)["minutes"] is None
    assert transfer_budget("Москва","railway","avia",{"to":b["from"]},{"from":a["to"]})=={
        "minutes":None,"minimum":360,"source":None,"kind":"unverified"}
    assert transfer_budget("Москва","avia","railway",a,{"from":"Другой Белорусский вокзал"})["minutes"] is None

@pytest.mark.parametrize("wait,accepted",[(366,False),(367,True)])
def test_specific_transfer_increases_required_wait(wait,accepted):
    a,b,modes,day2=legs(wait)
    a["legs"][0]["segments"][0]["to"]="Москва — Домодедово (DME)"
    b["legs"][0]["segments"][0]["from"]="Москва — Белорусский вокзал (2000006)"
    route=combine(a,b,*modes,"A","Москва","B",DAY,day2)
    assert bool(route)==accepted
    if route:
        assert route["transfer_min"]==67
        assert route["minimum_wait_min"]==367
        assert route["extra_reserve_min"]==0
        text=travel._mixed_text(route)
        assert "справочное время" in text
        assert "Запас времени с учётом дороги: ≈ 5 ч" in text
        assert "Минимум по правилам бота" not in text
        assert "ожидание транспорта" in text
        assert route["transfer_source"] in text

def test_missing_transfer_eta_explicit_in_card():
    a,b,modes,day2=legs(450)
    route=combine(a,b,*modes,"A","Москва","B",DAY,day2)
    assert route["transfer_min"] is None
    assert route["minimum_wait_min"]==420
    assert route["extra_reserve_min"]==30
    assert "Время дороги неизвестно" in travel._mixed_text(route)
    assert "Запас времени с учётом дороги" not in travel._mixed_text(route)


@pytest.mark.parametrize("m1,m2,a,b,minimum",[
    ("avia","bus",{"to":"Минск, MSQ"},{"from":"Автовокзал Центральный"},360),
    ("bus","avia",{"to":"Автовокзал Центральный"},{"from":"Минск, MSQ"},300),
])
def test_minsk_airport_reference(m1,m2,a,b,minimum):
    from bot.services.transfer_times import transfer_budget
    r=transfer_budget("Минск",m1,m2,a,b)
    assert r["minutes"]==60 and r["minimum"]==minimum
    assert r["source"]=="https://minskairport.com/transportation/"

def test_kazan_reference_only_correct_station_and_direction():
    from bot.services.transfer_times import transfer_budget
    r=transfer_budget("Казань","railway","avia",{"to":"Казань — Казань Пасс (2060500)"},{"from":"Казань, KZN"})
    assert r["minutes"]==30 and r["minimum"]==300
    assert transfer_budget("Казань","railway","avia",{"to":"Казань-2"},{"from":"Казань, KZN"})["minutes"] is None


@pytest.mark.asyncio
async def test_connection_watch_requires_explicit_owner_and_checked_route(monkeypatch):
    from bot.services import connection_watch,flight_status
    monkeypatch.setattr(flight_status,"enabled",lambda:True)
    activation=AsyncMock(return_value="a"*32)
    monkeypatch.setattr(connection_watch,"activate_watch",activation)
    key=cached_route()
    await travel.cb_mixed_watch(cb(f"mixwatch:{key}:0"))
    activation.assert_not_awaited()
    data=travel.tutu_search_cache.get(key)
    checked=travel.tutu_search_cache.put({**data,"checked":True})
    await travel.cb_mixed_watch(cb(f"mixwatch:{checked}:0",owner=99,chat=99))
    activation.assert_not_awaited()
    callback=cb(f"mixwatch:{checked}:0")
    await travel.cb_mixed_watch(callback)
    activation.assert_awaited_once_with(42,data["routes"][0])
    assert "по вашему подтверждению" in callback.message.answer.await_args.args[0]
    assert callback.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data=="mixstop:"+"a"*32

@pytest.mark.asyncio
async def test_connection_watch_stop_is_owner_scoped(monkeypatch):
    from bot.services import connection_watch
    stop=AsyncMock(return_value=True)
    monkeypatch.setattr(connection_watch,"stop_watch",stop)
    key="b"*32
    callback=cb(f"mixstop:{key}",owner=42,chat=99)
    await travel.cb_mixed_stop(callback)
    stop.assert_not_awaited()
    await travel.cb_mixed_stop(cb(f"mixstop:{key}"))
    stop.assert_awaited_once_with(42,key)


@pytest.mark.parametrize("change",["carrier","stop","route"])
def test_bus_refresh_never_substitutes_another_departure(change):
    from bot.services.travel_checkout import choose_exact
    dep=START+timedelta(hours=2)
    a=bus_row(dep,dep+timedelta(hours=4),"A","B")
    b=deepcopy(a)
    if change=="carrier":
        b["legs"][0]["segments"][0]["carrier"]="other"
    elif change=="stop":
        b["checkout_ref"]["departure_stop_id"]="33"
        b["legs"][0]["segments"][0]["from_geo_point_id"]=33
    else:
        b["checkout_ref"]["departure_id"]="different"
    assert choose_exact(a,[b],"bus",DAY) is None

@pytest.mark.asyncio
async def test_bus_without_service_number_can_refresh_only_unique_complete_identity():
    from bot.services.travel_checkout import refresh_offer
    dep=START+timedelta(hours=2)
    a=bus_row(dep,dep+timedelta(hours=4),"A","B")
    b=deepcopy(a)
    b["checkout_ref"]["offer_hash"]="fresh"
    client=SimpleNamespace(search_bus=AsyncMock(return_value={"offers":[b],"meta":{"has_more":False,"total_matched_exact":True}}))
    assert await refresh_offer(client,a,"bus","A","B",DAY)==b
    client.search_bus.return_value["meta"]["total_matched_exact"]=False
    assert await refresh_offer(client,a,"bus","A","B",DAY) is None


def test_long_flights_not_recommended_in_trip_planner():
    long=connected(1085)
    short=connected(180)
    assert travel._uncomfortable_avia(long)
    assert not travel._uncomfortable_avia(short)
    assert travel._priced_variants({"variants":[long,short]})==[short]


@pytest.mark.parametrize("hub,expected",[
    ("Москва","Пересадка в Москве"),("Минск","Пересадка в Минске"),
    ("Санкт-Петербург","Пересадка в Санкт-Петербурге"),("Казань","Пересадка в Казани"),
    ("Другой город","Пересадка: Другой город"),
])
def test_transfer_heading(hub,expected):
    from bot.services.transfer_times import hub_heading
    assert hub_heading(hub)==expected


def svo_b_route():
    a,b,modes,day2=legs(377)
    a["legs"][0]["segments"][0]["to"]="Москва — Шереметьево (SVO), терм. B"
    b["legs"][0]["segments"][0]["from"]="Москва — Белорусский вокзал (2000006)"
    return combine(a,b,*modes,"A","Москва","B",DAY,day2)


def test_card_actual_spare_time_and_prefilled_public_transport_route():
    from urllib.parse import urlparse,parse_qs
    from bot.services.transfer_times import transfer_navigation
    route=svo_b_route()
    assert route["minimum_wait_min"]==360
    assert route["extra_reserve_min"]==17
    nav=transfer_navigation(route)
    assert nav["full_route"]
    assert nav["from"]=="Шереметьево, терминал B"
    assert nav["to"]=="Белорусский вокзал"
    url=urlparse(nav["url"])
    assert url.scheme=="https" and url.netloc=="yandex.ru"
    assert parse_qs(url.query)=={"mode":["routes"],"rtext":["55.9816621,37.4130607~55.776882,37.581352"],"rtt":["mt"]}
    card=travel._mixed_text(route)
    assert "Пересадка в Москве — 6 ч 17 мин" in card
    assert "Дорога: ≈ 51 мин" in card
    assert "Запас времени с учётом дороги: ≈ 5 ч 26 мин" in card
    assert "2000006" not in card
    assert "Минимум по правилам бота" not in card
    assert "Рекомендуемое время пересадки" not in card
    assert "Переезд" not in card
    assert "Как добраться · Яндекс Карты" in card
    assert "ru.yandex.metro" in card
    assert "id392589075" in card


@pytest.mark.parametrize("terminal",["",", терм. X"])
def test_unknown_svo_terminal_never_guesses_coordinates(terminal):
    from urllib.parse import urlparse,parse_qs
    from bot.services.transfer_times import transfer_navigation
    route=svo_b_route()
    route["legs"][0]["offer"]["legs"][0]["segments"][0]["to"]="Москва (SVO)"+terminal
    nav=transfer_navigation(route)
    assert not nav["full_route"]
    assert nav["label"]=="Следующий пункт на Яндекс Картах"
    assert parse_qs(urlparse(nav["url"]).query)=={"text":["Москва, Белорусский вокзал"]}


def test_unknown_destination_uses_no_misleading_navigation_link():
    from bot.services.transfer_times import transfer_navigation
    a,b,modes,day2=legs(450)
    route=combine(a,b,*modes,"A","Москва","B",DAY,day2)
    assert transfer_navigation(route)["url"] is None


def test_transfer_card_structured_names_are_escaped():
    from bot.services.transfer_times import transfer_navigation
    route=svo_b_route()
    route["legs"][1]["offer"]["legs"][0]["segments"][0]["from"]={"name":"Москва — <Вокзал & зал> (12345)"}
    nav=transfer_navigation(route)
    assert not nav["full_route"]
    assert nav["to"]=="<Вокзал & зал>"
    card=travel._mixed_text(route)
    assert "&lt;Вокзал &amp; зал&gt;" in card
    assert "<Вокзал" not in card and "12345" not in card
    assert "text=" in nav["url"] and "%3C" in nav["url"]


@pytest.mark.parametrize("place,metadata",[
    ({"name":"Москва — Шереметьево","iata":"SVO","terminal":"B"},{}),
    ("Москва — Шереметьево",{"arr_iata":"SVO","arrival_terminal":"B"}),
    ("Москва (SVO)",{"arr_terminal":"В"}),
    ({"name":"Москва (SVO)","code":"SVO"},{"arr_terminal":"терминал B"}),
])
def test_navigation_accepts_structured_airport_terminal(place,metadata):
    from bot.services.transfer_times import transfer_navigation
    route=svo_b_route()
    seg=route["legs"][0]["offer"]["legs"][0]["segments"][0]
    seg.update(to=place,**metadata)
    nav=transfer_navigation(route)
    assert nav["full_route"]
    assert nav["from"]=="Шереметьево, терминал B"
    assert nav["to"]=="Белорусский вокзал"


@pytest.mark.parametrize("metadata",[
    {"arr_iata":"DME"},
    {"arr_terminal":"D"},
    {"arrival_terminal":"терминал неизвестен"},
])
def test_conflicting_airport_or_terminal_never_selects_wrong_pin_or_short_budget(metadata):
    from bot.services.transfer_times import transfer_navigation,transfer_budget
    route=svo_b_route()
    a=route["legs"][0]["offer"]["legs"][0]["segments"][0]
    b=route["legs"][1]["offer"]["legs"][0]["segments"][0]
    a.update(metadata)
    nav=transfer_navigation(route)
    assert not nav["full_route"]
    assert nav["label"]=="Следующий пункт на Яндекс Картах"
    assert transfer_budget("Москва","avia","railway",a,b)=={
        "minutes":None,"minimum":420,"source":None,"kind":"unverified"}


def test_conflicting_destination_airport_omits_navigation():
    from bot.services.transfer_times import transfer_navigation
    a,b,modes,day2=legs(450,reverse=True)
    a["legs"][0]["segments"][0]["to"]="Москва — Белорусский вокзал (2000006)"
    b["legs"][0]["segments"][0]["from"]="Москва (SVO), терм. B"
    route=combine(a,b,*modes,"A","Москва","B",DAY,day2)
    assert transfer_navigation(route)["full_route"]
    b["legs"][0]["segments"][0]["dep_iata"]="DME"
    assert transfer_navigation(route)["url"] is None


def test_comma_city_prefix_and_station_id_cleanup():
    from bot.services.transfer_times import transfer_navigation,place_label
    route=svo_b_route()
    route["legs"][1]["offer"]["legs"][0]["segments"][0]["from"]="Москва, Белорусский вокзал (2000006)"
    assert transfer_navigation(route)["full_route"]
    assert place_label("Пулково, терминал (1)")=="Пулково, терминал (1)"
    assert place_label({"name":123,"station_name":"Белорусский вокзал (2000006)"})=="Белорусский вокзал"


def test_card_no_duplicate_city_or_misleading_waiting_time():
    a,b,modes,day2=legs(450)
    route=combine(a,b,*modes,"A","Москва","B",DAY,day2)
    assert "Москва → Москва" not in travel._mixed_text(route)
    assert "уточните точные пункты пересадки" in travel._mixed_text(route)
    assert "справочное время</a>, без ожидания" in travel._mixed_text(svo_b_route())
