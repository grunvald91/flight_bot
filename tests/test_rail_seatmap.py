from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from bot.services.rail_seatmap import available_seats,full_car,common_fares,nearby_groups,seatmap_html, load_car_plan
from bot.handlers import rail_seats

def car():
    return {"car_number":"5","car_type":"COMPARTMENT","canvas":{"width":948,"height":160},
        "hints":{"wc":[{"x":50,"y":14,"width":24,"height":24}]},
        "seats":[{"number":"1","type":"LOWER","gender":"NO_GENDER","group_index":0,"position":{"x":133,"y":51},"size":{"width":31,"height":31}},
                 {"number":"2","type":"UPPER","gender":"NO_GENDER","group_index":1,"position":{"x":133,"y":15},"size":{"width":31,"height":31}}],
        "seat_groups":[{"group_index":0,"fares":[{"fare_type":"REFUNDABLE","price":{"amount":1000,"currency":"RUB"}}]},
                       {"group_index":1,"fares":[{"fare_type":"REFUNDABLE","price":{"amount":1100,"currency":"RUB"}},{"fare_type":"NON_REFUNDABLE","price":{"amount":900,"currency":"RUB"}}]}]}

def test_map_preserves_coordinates_and_selected_seat():
    out=seatmap_html(car(),["1"])
    assert 'x="51.0" y="133.0"' in out
    assert 'fill="#238a59"' in out and 'fill="#304d68"' in out
    assert 'WC' in out and 'Полная схема недоступна' in out
    assert '>3</text>' not in out
    c=car()
    c["seats"][0]["position"]["x"]=99999
    with pytest.raises(ValueError):
        seatmap_html(c,[])

def test_common_fare_required_and_no_duplicate_seats():
    c=car()
    assert common_fares(c,["1","2"])=={"REFUNDABLE":Decimal("2100")}
    assert not common_fares(c,["3"])
    c["seats"][1]["gender"]="FEMALE"
    assert not common_fares(c,["1","2"])
    c["seats"].append(c["seats"][0].copy())
    assert "1" not in available_seats(c)

def test_full_car_and_group_contract():
    c=car()
    assert full_car({"seatmap_status":"ok","cars":[c]},"5")==c
    c["seats_omitted_for_pagination"]=True
    with pytest.raises(ValueError):
        full_car({"seatmap_status":"ok","cars":[c]},"5")
    payload={"seatmap_status":"ok","groups_by_car_type":{"COMPARTMENT":[{"car_number":"5","seat_numbers":["1","2"]},{"car_number":"5","seat_numbers":["1","1"]}]}}
    assert [g["seats"] for g in nearby_groups(payload,2)]==[["1","2"]]

@pytest.mark.asyncio
async def test_checkout_rechecks_price_and_never_uses_changed_fare(monkeypatch):
    s={"car":car(),"selected":["1","2"],"count":2,"fare":"REFUNDABLE","confirmed_price":Decimal("2099"),"checkout":{"segment_hash":"test","offer_hash":"test"}}
    cb=SimpleNamespace(message=SimpleNamespace(answer=AsyncMock()))
    monkeypatch.setattr(rail_seats,"_load_car",AsyncMock(return_value=car()))
    monkeypatch.setattr(rail_seats,"_seats",AsyncMock())
    create=AsyncMock()
    monkeypatch.setattr(rail_seats.tutu_mcp,"create_checkout_link",create)
    await rail_seats._checkout(cb,"key",s)
    create.assert_not_awaited()
    rail_seats._seats.assert_awaited_once()

@pytest.mark.asyncio
async def test_checkout_passes_exact_confirmed_selection(monkeypatch):
    s={"car":car(),"selected":["2","1"],"count":2,"fare":"REFUNDABLE","confirmed_price":Decimal("2100"),
       "checkout":{"segment_hash":"test","offer_hash":"test","transport":"railway"}}
    cb=SimpleNamespace(message=SimpleNamespace(answer=AsyncMock()))
    monkeypatch.setattr(rail_seats,"_load_car",AsyncMock(return_value=car()))
    create=AsyncMock(return_value={})
    monkeypatch.setattr(rail_seats.tutu_mcp,"create_checkout_link",create)
    await rail_seats._checkout(cb,"key",s)
    create.assert_awaited_once_with({**s["checkout"],"car_number":"5","seat_numbers":["2","1"],"fare_type":"REFUNDABLE"})


@pytest.mark.asyncio
async def test_failed_screen_update_keeps_previous_seat_selection(monkeypatch):
    s={"car":car(),"selected":["1"],"count":2}
    cb=SimpleNamespace(data="rs:old:seat:1",answer=AsyncMock(),message=SimpleNamespace(answer=AsyncMock()))
    monkeypatch.setattr(rail_seats,"_owned",lambda cb,key:s)
    monkeypatch.setattr(rail_seats,"_seats",AsyncMock(side_effect=RuntimeError("edit failed")))
    await rail_seats.rail_action(cb)
    assert s["selected"]==["1"]
    assert rail_seats._seats.await_args.args[2]["selected"]==["1","2"]
    assert "old" not in rail_seats._active


@pytest.mark.asyncio
async def test_failed_callback_answer_releases_active_lock(monkeypatch):
    s={"car":car(),"selected":[],"count":2}
    cb=SimpleNamespace(data="rs:old:seat:1",answer=AsyncMock(side_effect=RuntimeError("expired callback")),message=SimpleNamespace(answer=AsyncMock()))
    monkeypatch.setattr(rail_seats,"_owned",lambda cb,key:s)
    await rail_seats.rail_action(cb)
    assert "old" not in rail_seats._active
    assert s["selected"]==[]


def provider_rules():
    return [{"passenger_type":"ADULT","max_age":200,"needs_ticket":True,"chargeable":True},
            {"passenger_type":"CHILD","max_age":10,"needs_ticket":True,"chargeable":True},
            {"passenger_type":"BABY","max_age":5,"needs_ticket":True,"chargeable":False}]


def test_ticketed_child_category_uses_provider_rules():
    from bot.services.rail_seatmap import ticketed_category
    rules=provider_rules()
    assert [ticketed_category(a,rules) for a in (0,5,10,11,18)]==["CHILD","CHILD","CHILD","ADULT","ADULT"]
    with pytest.raises(ValueError):
        ticketed_category(5,[])
    with pytest.raises(ValueError):
        ticketed_category(-1,rules)
    with pytest.raises(ValueError):
        ticketed_category(5,rules+[rules[1]])


def test_child_price_depends_on_actual_assigned_seat():
    from bot.services.rail_seatmap import ticketed_fares
    c=car()
    for i,group in enumerate(c["seat_groups"]):
        group["is_gender"]=False
        for fare in group["fares"]:
            fare["child_price"]={"amount":300+i*100,"currency":"RUB"}
    assert ticketed_fares(c,[("1","ADULT"),("2","CHILD")])=={"REFUNDABLE":Decimal("1400")}
    assert ticketed_fares(c,[("1","CHILD"),("2","ADULT")])=={"REFUNDABLE":Decimal("1400")}
    c["seat_groups"][1]["fares"][0]["child_price"]["amount"]=500
    assert ticketed_fares(c,[("1","ADULT"),("2","CHILD")])=={"REFUNDABLE":Decimal("1500")}
    assert ticketed_fares(c,[("1","CHILD"),("2","ADULT")])=={"REFUNDABLE":Decimal("1400")}
    del c["seat_groups"][1]["fares"][0]["child_price"]
    assert not ticketed_fares(c,[("1","ADULT"),("2","CHILD")])
    assert not ticketed_fares(c,[("1","ADULT"),("1","CHILD")])


def test_full_car_plan_uses_correct_rotation_and_keeps_only_live_numbers():
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="948" height="160"><rect width="948" height="160"/></svg>'
    out=seatmap_html(car(),["1"],plan_svg=svg)
    assert 'matrix(0 1 -1 0 160.0 0)' in out
    assert 'x="78.0" y="133.0"' in out
    assert 'data:image/svg+xml;base64,' in out
    assert 'Серые контуры кресел' in out
    assert '>3</text>' not in out
    for bad in [svg.replace(b'948', b'800'), svg.replace(b'</svg>', b'<script/></svg>'),
                b'<!DOCTYPE svg>' + svg, b'not XML']:
        out=seatmap_html(car(),[],plan_svg=bad)
        assert 'Полная схема недоступна' in out
        assert 'data:image/svg+xml;base64,' not in out


@pytest.mark.asyncio
async def test_untrusted_or_missing_car_plan_url_uses_no_network():
    for url in ('https://cdn1.tu-tu.ru.evil.invalid/images2/train/order/car/x.svg',
                'https://cdn1.tu-tu.ru/images2/train/order/car/../x.svg',
                'https://cdn1.tu-tu.ru/images2/train/order/car/x.svg?y=z',
                'http://cdn1.tu-tu.ru/images2/train/order/car/x.svg',
                None):
        c=car()
        c['canvas']['svg_url']=url
        assert await load_car_plan(c) is None
