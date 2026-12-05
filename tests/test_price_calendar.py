from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from bot.services.price_calendar import daily_fares, ranked_days
from bot.handlers import month, travel

def test_calendar_minimum_per_city_and_day():
    start = date(2027,1,1)
    rows = [
        {"destination":"MOW","departure_at":"2027-01-01T10:00","price":1500,"transfers":1},
        {"destination":"MOW","departure_at":"2027-01-01T11:00","price":2000,"transfers":0},
        {"destination":"LED","departure_at":"2027-01-02","price":1000,"transfers":None},
        {"destination":"MOW","departure_at":"2027-01-05","price":1,"transfers":0},
        {"destination":"MOW","departure_at":"2027-01-03","price":"NaN"},
        {"destination":"MOW","departure_at":"2027-01-03","price":True},
    ]
    fares = daily_fares(rows,start,3)
    assert fares[start] == {"MOW":Decimal("1500")}
    assert fares[start+timedelta(days=2)] == {}
    assert ranked_days(fares) == [start+timedelta(days=1),start]
    direct = daily_fares(rows,start,3,direct_only=True)
    assert direct[start] == {"MOW":Decimal("2000")}
    assert ranked_days(direct) == [start]

def payload():
    day = date.today() + timedelta(days=1)
    return {"options":[{"destination":"MOW","departure_at":day.isoformat(),"price":1234,"transfers":0}],
            "meta":{"kind":"month","owner_id":42,"chat_id":42,"origin":"AER","destination":"MOW",
                    "origin_name":"Сочи","target_name":"Москва","start":day.isoformat(),"days":30}}

def test_calendar_and_ranked_view_use_same_snapshot():
    data = payload()
    text, kb = month._calendar_view("calendar123",data,False,"cal",0)
    assert "ориентировочные" in text
    assert "1 234" in text
    assert sum((b.callback_data or "").startswith("mc:calendar123:0:day:") for row in kb.inline_keyboard for b in row) == 15
    _, rank = month._calendar_view("calendar123",data,False,"rank",0)
    assert sum((b.callback_data or "").startswith("mc:calendar123:0:day:") for row in rank.inline_keyboard for b in row) == 1

@pytest.mark.asyncio
async def test_selected_date_opens_party_flow_without_search(monkeypatch):
    data = payload()
    day = data["meta"]["start"]
    _, kb = month._calendar_view("calendar123",data,False,"cal",0)
    msg = SimpleNamespace(chat=SimpleNamespace(type="private",id=42),reply_markup=kb)
    cb = SimpleNamespace(data=f"mc:calendar123:0:day:{day}",message=msg,from_user=SimpleNamespace(id=42),answer=AsyncMock())
    state = SimpleNamespace(clear=AsyncMock())
    monkeypatch.setattr(month.discovery_archive,"get",lambda key:data)
    start = AsyncMock()
    monkeypatch.setattr(travel,"start_party_search",start)
    await month.cb_month_calendar(cb,state)
    start.assert_awaited_once_with(msg,state,"avia","AER","MOW",day,42,edit=True)
    cb.from_user.id = 99
    start.reset_mock()
    await month.cb_month_calendar(cb,state)
    start.assert_not_awaited()

def test_sparse_month_shows_known_dates_first_and_all_dates_remain_selectable():
    data=payload()
    text,markup=month._calendar_view("calendar123",data,True,"rank",0)
    assert "1/30 дат с ценой" in text and "1 234" in text
    assert len(markup.inline_keyboard)==3
    assert len(markup.inline_keyboard[0])==1
    text,markup=month._calendar_view("calendar123",data,True,"cal",0)
    assert len(markup.inline_keyboard)<=6
    assert len(markup.inline_keyboard[0])==5
    assert all("₽" not in b.text for row in markup.inline_keyboard for b in row)
    native=month._calendar_rich(data,True,"rank",0).model_dump(exclude_none=True)
    assert native["blocks"][2]["type"]=="table"

def test_calendar_failure_warning_survives_archive(tmp_path):
    from bot.services.discovery_archive import DiscoveryArchive
    data=payload()
    data["meta"].update(all_checked=True,direct_checked=False)
    archive=DiscoveryArchive(tmp_path/"month.sqlite3")
    archive.put_month("calendar123",data)
    restored=archive.get("calendar123")
    text,_=month._calendar_view("calendar123",restored,True,"rank",0)
    assert "Данные могут быть неполными" in text
    rich=month._calendar_rich(restored,False,"rank",0).model_dump_json()
    assert "Данные могут быть неполными" in rich


def test_country_city_list_has_compact_numbered_buttons():
    day=date.today()+timedelta(days=1)
    cities={code:Decimal("1234") for code in ("AAA","BBB","CCC","DDD","EEE","FFF","GGG","HHH")}
    text,markup=month._calendar_cities("calendar123",False,day,cities,0)
    assert len(markup.inline_keyboard)==3
    assert [b.text for b in markup.inline_keyboard[0]]==["1","2","3","4"]
    assert "1 234" in text

@pytest.mark.asyncio
async def test_direct_calendar_passes_filter_to_party_search(monkeypatch):
    data=payload()
    day=data["meta"]["start"]
    _,kb=month._calendar_view("calendar123",data,True,"rank",0)
    msg=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),reply_markup=kb)
    cb=SimpleNamespace(data=f"mc:calendar123:1:day:{day}",message=msg,from_user=SimpleNamespace(id=42),answer=AsyncMock())
    state=SimpleNamespace(clear=AsyncMock())
    monkeypatch.setattr(month.discovery_archive,"get",lambda key:data)
    start=AsyncMock()
    monkeypatch.setattr(travel,"start_party_search",start)
    await month.cb_month_calendar(cb,state)
    start.assert_awaited_once_with(msg,state,"avia","AER","MOW",day,42,edit=True,direct_only=True)
