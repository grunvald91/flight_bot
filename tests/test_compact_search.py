from datetime import date,timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock
import pytest
from bot.handlers import search
from bot.services.discovery_archive import DiscoveryArchive

DAY=(date.today()+timedelta(days=2)).isoformat()

def sample(n=10):
    rows=[{"origin":"AER","destination":"MOW","price":2000+i*100,"departure_at":f"{DAY}T{i:02}:00:00","airline":"DP","transfers":i%2,"flight_number":str(i)} for i in range(n)]
    return {"meta":{"kind":"fare","owner_id":42,"chat_id":42,"origin":"AER","destination":"MOW","origin_name":"Сочи","target_name":"Москва","departure_date":DAY,"nearby":[]},"options":rows}

def test_list_pages_reach_every_ticket():
    payload=sample()
    indices=[]
    for page in range(3):
        text,kb=search._list_card("abcdefghij",payload,page=page)
        assert len(text)<4096
        for row in kb.inline_keyboard:
            for b in row:
                if b.callback_data and b.callback_data.startswith("fare:") and b.callback_data.split(":")[2] == "d":
                    indices.append(int(b.callback_data.split(":")[3]))
                assert not b.callback_data or len(b.callback_data.encode())<=64
                assert not b.switch_inline_query_current_chat
    assert indices==list(range(10))

def test_filters_and_detail():
    payload=sample()
    text,kb=search._list_card("abcdefghij",payload,mode="d",sort="t")
    assert "5 вар." in text
    assert "Пересадки неизвестны" not in text
    text,kb=search._detail_card("abcdefghij",payload,3,"a","p",0)
    assert "2 300 ₽" in text
    assert len(kb.inline_keyboard)==3
    assert kb.inline_keyboard[0][0].style=="success"
    assert kb.inline_keyboard[1][0].callback_data==f"watch:AER:MOW:{DAY}:"
    assert kb.inline_keyboard[-1][0].callback_data=="fare:abcdefghij:l:a:p:0"

def test_archive_restart_safe(tmp_path):
    archive=DiscoveryArchive(tmp_path/"fares.sqlite3")
    payload=sample()
    payload["options"][0]["private"]="must not persist"
    archive.put_fares("abcdefghij",payload)
    loaded=archive.get("abcdefghij")
    assert len(loaded["options"])==10
    assert "private" not in loaded["options"][0]
    assert loaded["meta"]["owner_id"]==42

@pytest.mark.asyncio
async def test_ten_flights_edit_one_message(monkeypatch,tmp_path):
    payload=sample()
    monkeypatch.setattr(search,"discovery_archive",DiscoveryArchive(tmp_path/"fares.sqlite3"))
    monkeypatch.setattr(search.aviasales_api,"search_direct_on_date",AsyncMock(return_value=[]))
    monkeypatch.setattr(search.aviasales_api,"search_prices_for_dates",AsyncMock(return_value=payload["options"]))
    monkeypatch.setattr(search.aviasales_api,"get_nearby_cheapest",AsyncMock(return_value=[]))
    status=SimpleNamespace(edit_text=AsyncMock())
    message=SimpleNamespace(chat=SimpleNamespace(id=42),from_user=SimpleNamespace(id=42),answer=AsyncMock(return_value=status))
    await search._do_search(message,"AER","MOW",DAY)
    message.answer.assert_awaited_once()
    status.edit_text.assert_awaited_once()
    assert "10 вар." in status.edit_text.call_args.args[0]
    markup=status.edit_text.call_args.kwargs["reply_markup"]
    cb_data=next(b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data and b.callback_data.startswith("fare:") and b.callback_data.split(":")[2] == "d")
    callback=SimpleNamespace(data=cb_data,from_user=SimpleNamespace(id=99),message=SimpleNamespace(chat=SimpleNamespace(id=42),edit_text=AsyncMock()),answer=AsyncMock())
    await search.fare_card_action(callback)
    callback.message.edit_text.assert_not_awaited()
    callback.from_user.id=42
    await search.fare_card_action(callback)
    callback.message.edit_text.assert_awaited_once()

@pytest.mark.asyncio
async def test_no_date_also_uses_one_result(monkeypatch,tmp_path):
    monkeypatch.setattr(search,"discovery_archive",DiscoveryArchive(tmp_path/"fares.sqlite3"))
    monkeypatch.setattr(search.aviasales_api,"search_all_options",AsyncMock(return_value=sample()["options"]))
    status=SimpleNamespace(edit_text=AsyncMock())
    message=SimpleNamespace(chat=SimpleNamespace(id=42),from_user=SimpleNamespace(id=42),answer=AsyncMock(return_value=status))
    await search._do_search(message,"AER","MOW",None)
    message.answer.assert_awaited_once()
    status.edit_text.assert_awaited_once()
    assert "10 вар." in status.edit_text.call_args.args[0]

def test_normalization_keeps_distinct_flights_and_rejects_wrong_date():
    first=sample(1)["options"][0]
    other=dict(first,flight_number="different")
    wrong=dict(first,departure_at=(date.today()+timedelta(days=3)).isoformat())
    assert len(search._normalize([first,first,other,wrong],"AER","MOW",DAY))==2
