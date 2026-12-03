from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from bot.services.results_controller import order_results, result_page
from bot.services.search_orchestrator import ticket_context, nearby_flight_prices
from bot.handlers import tutu, search

def test_result_order_keeps_original_indexes():
    rows = [{"price":10},{"price":5},{"price":5},{"price":1}]
    ranked = order_results(rows, include=lambda r:r["price"]>1,key=lambda r:(r["price"],))
    assert [i for i,r in ranked]==[1,2,0]
    assert result_page(ranked,9,2).items == ((0,rows[0]),)
    assert result_page([],2,2).page==0

@pytest.mark.asyncio
async def test_adjacent_prices_include_connections_and_validate_day():
    day=date.today()+timedelta(days=2)
    async def get(**kwargs):
        d=kwargs["depart_date"]
        return [{"price":7000,"departure_at":d,"transfers":0},
                {"price":3000,"departure_at":d,"transfers":1},
                {"price":1,"departure_at":day.isoformat()},
                {"price":2,"departure_at":d,"destination":"LED"}]
    api=SimpleNamespace(search_prices_for_dates=AsyncMock(side_effect=get))
    ctx=ticket_context(42,42,"avia","AER","MOW",day.isoformat())
    rows=await nearby_flight_prices(ctx,api)
    assert [r["price"] for r in rows]==["3000","3000"]
    assert api.search_prices_for_dates.await_count==2
    assert all(not call.kwargs["direct"] for call in api.search_prices_for_dates.await_args_list)

@pytest.mark.asyncio
async def test_group_not_shown_single_estimate_and_past_not_requested():
    today=date.today()
    api=SimpleNamespace(search_prices_for_dates=AsyncMock(return_value=[]))
    group=ticket_context(42,42,"avia","AER","MOW",today.isoformat(),{"adults":2,"children":0,"infants":0})
    assert await nearby_flight_prices(group,api)==[]
    api.search_prices_for_dates.assert_not_called()
    solo=ticket_context(42,42,"avia","AER","MOW",today.isoformat())
    assert await nearby_flight_prices(solo,api)==[{"day":(today+timedelta(days=1)).isoformat(),"price":None}]

def payload():
    day=date.today()+timedelta(days=2)
    return {"meta":{"kind":"tutu","owner_id":42,"chat_id":42,"origin":"AER","destination":"MOW","departure_date":day.isoformat(),
                    "party":{"adults":1,"children":0,"infants":0},"nearby":[{"day":(day+timedelta(days=1)).isoformat(),"price":"4000"}]},
            "offers":[{"price":{"amount":5000-i,"currency":"RUB"},"departure_at":day.isoformat()+"T09:00:00","_source_index":i} for i in range(10)]}

def test_live_list_preserves_sorted_card_index():
    data=payload()
    text,markup=tutu._tutu_list_card("key12345",data,"price",0)
    assert "Все рейсы · 10" in text
    assert "ориентировочные цены" in text
    assert markup.inline_keyboard[0][0].callback_data=="tutupage:key12345:0:price"
    assert tutu._sort_offers(data["offers"],"price")[0]["_source_index"]==9

@pytest.mark.asyncio
async def test_adjacent_date_opens_live_search_and_checks_owner(monkeypatch):
    data=payload()
    _,kb=tutu._tutu_list_card("key12345",data,"price",0)
    day=data["meta"]["nearby"][0]["day"]
    msg=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),reply_markup=kb)
    cb=SimpleNamespace(data=f"tutudate:key12345:{day}",message=msg,from_user=SimpleNamespace(id=42),answer=AsyncMock())
    state=SimpleNamespace(clear=AsyncMock())
    monkeypatch.setattr(tutu.tutu_search_cache,"get",lambda key:data)
    run=AsyncMock()
    monkeypatch.setattr(search,"_do_search",run)
    await tutu.cb_tutu_date(cb,state)
    run.assert_awaited_once_with(msg,"AER","MOW",day,owner_id=42,replace=True,prefer_tutu=True,party={"adults":1,"children":0,"infants":0})
    cb.from_user.id=99
    run.reset_mock()
    await tutu.cb_tutu_date(cb,state)
    run.assert_not_called()
