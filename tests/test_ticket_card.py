from datetime import datetime, date, timezone
from bot.services.ticket_card import build_html, EXAMPLES
from bot.services.ticket_card_adapter import to_card
from bot.services.search_orchestrator import ticket_context
import pytest

@pytest.mark.parametrize("mode",["avia","railway","bus","etrain"])
def test_adapter_four_modes(mode):
    ctx = ticket_context(42,42,mode,"Москва","Казань","2027-01-10")
    row = {"price":{"amount":1234.5,"currency":"RUB"},
           "departure_at":"2027-01-10T23:10:00+03:00","arrival_at":"2027-01-11T06:10:00+03:00",
           "legs":[{"segments":[{"voyage_no":"TEST","from":{"name":"Москва"},"to":{"name":"Казань"}}]}]}
    data = to_card(row,ctx,0,fetched_at=datetime.now(timezone.utc))
    assert data["price"] == 1235
    assert data["arr_offset"] == "+1"
    assert data["dep_time"] == "23:10"
    assert data["perks"] == []
    assert "Прямой" in build_html(data)

def test_unknown_stops_and_html_escape():
    card = dict(EXAMPLES["plane"],transfers=None,carrier="<script>alert(1)</script>")
    html = build_html(card)
    assert "Не указано" in html and "Прямой" not in html
    assert "<script>" not in html

def test_cached_fare_is_marked_and_missing_time_is_unknown():
    ctx = ticket_context(42,42,"avia","AER","MOW",None)
    row = {"price":1000,"departure_at":"2027-01-10"}
    card=to_card(row,ctx,0,fetched_at=datetime.now(timezone.utc),provider="aviasales")
    assert card["badge"]=="Цена ориентировочная"
    assert card["dep_time"]=="—" and card["arr_time"]=="—"
    assert card["transfers"] is None
