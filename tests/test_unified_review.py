from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.handlers import month, tutu
from bot.services.discovery_archive import DiscoveryArchive
from bot.services.price_calendar import daily_fares


def test_new_runtime_modules_are_deployed():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/deploy-flight-bot.yml").read_text()
    manifest = next(line for line in workflow.splitlines() if line.strip().startswith("DEPLOY_FILES:"))
    files = set(manifest.split('"')[1].split(","))
    for name in ("unified_search", "search_orchestrator", "price_calendar", "results_controller", "tutu_mcp"):
        path = f"bot/services/{name}.py"
        assert path in files
        assert f'- "{path}"' in workflow


def test_unknown_segments_do_not_become_direct_after_restart(tmp_path):
    archive = DiscoveryArchive(tmp_path / "results.sqlite3")
    invalid = {"price":{"amount":100,"currency":"RUB"}, "_source_index":0,
               "legs":[{"segments":[{"voyage_no":"A1"},None]}]}
    valid = {"price":{"amount":200,"currency":"RUB"}, "_source_index":1,
             "legs":[{"segments":[{"voyage_no":"B2","departure_at":"2027-01-02T10:00:00"}]}]}
    no_legs = {"price":{"amount":50,"currency":"RUB"}, "_source_index":2}
    payload = {"offers":[invalid,valid,no_legs],"meta":{"kind":"tutu","owner_id":42,"chat_id":42}}
    assert "пересадки неизвестны" in tutu._format_offer(no_legs)
    archive.put("testkey",payload)
    saved = archive.get("testkey")
    for mode in ("price","stops"):
        assert [x["_source_index"] for x in tutu._sort_offers(saved["offers"],mode)] == [
            x["_source_index"] for x in tutu._sort_offers(payload["offers"],mode)]
    assert saved["offers"][1]["legs"][0]["segments"][0]["departure_at"] == "2027-01-02T10:00:00"


def test_invalid_price_not_sorted_as_one_ruble():
    assert not tutu._sort_offers([{"price":{"amount":True,"currency":"RUB"}}],"price")


def test_calendar_invalid_currency_return_and_route_not_revived_after_restart(tmp_path):
    archive = DiscoveryArchive(tmp_path / "results.sqlite3")
    day = date.today()+timedelta(days=1)
    row = {"destination":"MOW","origin":"AER","departure_at":day.isoformat(),"transfers":0}
    payload = {"options":[{**row,"price":1000.5},{**row,"price":5,"currency":"USD"},
                          {**row,"price":6,"return_at":day.isoformat()},
                          {**row,"price":7,"origin":"LED"},
                          {**row,"price":8,"departure_at":123}],
               "meta":{"kind":"month","owner_id":42,"chat_id":42,"origin":"AER","destination":"MOW",
                       "origin_name":"Сочи","target_name":"Москва","start":day.isoformat(),"days":30}}
    archive.put_month("testmonth",payload)
    saved = archive.get("testmonth")
    assert month._calendar_data(payload,False) == month._calendar_data(saved,False)
    text, _ = month._calendar_view("testmonth",saved,False,"cal",0)
    assert "1 001" in text


@pytest.mark.asyncio
async def test_invalid_page_cannot_become_different_ticket(monkeypatch):
    payload = {"offers":[{"price":{"amount":500,"currency":"RUB"}}],
               "meta":{"kind":"tutu","owner_id":42,"chat_id":42}}
    monkeypatch.setattr(tutu.tutu_search_cache,"get",lambda key:payload)
    message = SimpleNamespace(chat=SimpleNamespace(type="private",id=42),
                              edit_text=AsyncMock(),reply_markup=None)
    callback = SimpleNamespace(message=message,from_user=SimpleNamespace(id=42),
                               data="tutupage:testkey:9:price",answer=AsyncMock())
    await tutu._show_carousel_page(callback,"testkey",9,"price")
    message.edit_text.assert_not_awaited()
    assert callback.answer.await_args.kwargs["show_alert"] is True
