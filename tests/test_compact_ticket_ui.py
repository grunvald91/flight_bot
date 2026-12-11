"""Keep native booking actions reachable while reducing keyboard rows."""
from datetime import date,timedelta

import pytest

from bot.handlers import travel,tutu,discover

DAY=(date.today()+timedelta(days=5)).isoformat()

def offer(i=0,checkout=True):
    item={"offer_id":f"id-{i}","departure_at":DAY+"T10:00:00+03:00",
        "arrival_at":DAY+"T12:00:00+03:00","price":{"amount":1000+i,"currency":"RUB"},
        "search_results_url":"https://www.tutu.ru/search",
        "legs":[{"segments":[{"from":"A","to":"B","voyage_no":f"TEST{i}",
            "departure_at":DAY+"T10:00:00+03:00","arrival_at":DAY+"T12:00:00+03:00"}]}]}
    if checkout:
        item["checkout_ref"]={"offer_hash":f"hash-{i}"}
    return item

def keys(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]

def test_single_flight_keeps_payment_refresh_and_return():
    kb=tutu._carousel_keyboard("abcdefghij",[offer()],0,"price",
        booking_url="https://example.invalid/#token=test",compare_fares=True)
    cb=keys(kb)
    assert kb.inline_keyboard[0][0].web_app
    assert len(kb.inline_keyboard[0])==1
    assert "tutunew:abcdefghij:0:price" in cb
    assert "tuturet:abcdefghij:start" in cb
    assert "tutufare:abcdefghij" in cb
    assert not any(x.startswith(("tutupage:","tutusort:","tutulist:")) for x in cb)

def test_multiple_flights_keep_sort_navigation_and_list():
    kb=tutu._carousel_keyboard("abcdefghij",[offer(0),offer(1)],0,"price")
    cb=keys(kb)
    assert "tutupage:abcdefghij:1:price" in cb
    assert "tutulist:abcdefghij:price:0" in cb
    assert sum(x.startswith("tutusort:") for x in cb)==3
    assert "tutubuychoice:abcdefghij:0:price" in cb

def test_discovery_single_offer_no_fake_navigation():
    item=offer()
    item["_discovery"]={"country_code":"TR"}
    kb=discover._discovery_keyboard("abcdefghij",[item],0)
    cb=keys(kb)
    assert "discbuy:abcdefghij:0" in cb
    assert "discsite:abcdefghij:0" in cb
    assert "entry:TR" in cb
    assert "calnoop" not in cb
    assert not any(x.startswith("discpage:") for x in cb)
    assert any(len(row)==2 and any(b.url for b in row) for row in kb.inline_keyboard)

@pytest.mark.parametrize("mode",["bus","railway","etrain"])
def test_ground_list_groups_actions_without_losing_offers(mode):
    rows=[offer(i,checkout=i!=4) for i in range(5)]
    meta={"mode":mode,"origin":"A","destination":"B","departure_date":DAY,"page":1,
        "sort":"price_asc","has_next":False,"party":{"adults":1,"children":0,"infants":0}}
    text,kb=travel._ground_card("abcdefghij",{"meta":meta,"offers":rows})
    cb=keys(kb)
    for i in range(5):
        assert f"groundview:abcdefghij:{i}" in cb
        assert f"groundbuy:abcdefghij:{i}" in cb
    assert any(len(row)==5 for row in kb.inline_keyboard)
    assert len(kb.inline_keyboard)<=7
    assert "Подробнее" in text
    assert all(len(x.encode())<=64 for x in cb)

def test_single_ground_result_hides_redundant_sort():
    meta={"mode":"bus","origin":"A","destination":"B","departure_date":DAY,"page":1,
        "sort":"price_asc","has_next":False}
    _,kb=travel._ground_card("abcdefghij",{"meta":meta,"offers":[offer()]})
    cb=keys(kb)
    assert "groundbuy:abcdefghij:0" in cb
    assert "groundview:abcdefghij:0" in cb
    assert not any(x.startswith("groundpage:") for x in cb)
