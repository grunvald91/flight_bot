import pytest

from bot.handlers import travel
from bot.services.tutu_mcp import TutuMCPClient


@pytest.mark.asyncio
async def test_multitransport_client_uses_verified_tutu_args(monkeypatch):
    client = TutuMCPClient()
    seen = {}

    async def fake_call(tool_name, arguments):
        seen["tool_name"] = tool_name
        seen["arguments"] = arguments
        return {"variants": []}

    monkeypatch.setattr(client, "_call", fake_call)

    await client.search_multitransport(
        "Москва",
        "Казань",
        "2026-10-15",
        adults=1,
        optimize_for="price",
        page_size=12,
    )

    assert seen["tool_name"] == "search_multitransport"
    assert seen["arguments"] == {
        "origin": "Москва",
        "destination": "Казань",
        "departure_date": "2026-10-15",
        "adults": 1,
        "optimize_for": "price",
        "page": 1,
        "page_size": 12,
        "view": "compact",
    }


@pytest.mark.asyncio
async def test_hotel_client_uses_whole_stay_dates(monkeypatch):
    client = TutuMCPClient()
    seen = {}

    async def fake_call(tool_name, arguments):
        seen["tool_name"] = tool_name
        seen["arguments"] = arguments
        return {"hotels": []}

    monkeypatch.setattr(client, "_call", fake_call)
    await client.search_hotels("Сочи", "2026-10-15", "2026-10-18", adults=1)

    assert seen["tool_name"] == "search_hotels"
    assert seen["arguments"]["city_name"] == "Сочи"
    assert seen["arguments"]["check_in"] == "2026-10-15"
    assert seen["arguments"]["check_out"] == "2026-10-18"
    assert seen["arguments"]["adults"] == 1


def test_hotel_format_does_not_multiply_stay_total():
    hotel = {
        "name": "Тест Отель",
        "stars": 3,
        "rating": 8.5,
        "best_offer": {
            "price": {"amount": 15000, "currency": "RUB"},
            "price_basis": "stay_total",
            "breakfast_included": True,
            "free_cancellation": True,
        },
    }

    text = travel._format_hotels(
        "Казань", "2026-10-15", "2026-10-18", 3, [hotel]
    )

    assert "15 000 ₽" in text
    assert "за всё проживание" in text
    assert "45 000" not in text


def test_trip_total_is_transport_both_ways_plus_whole_stay_hotel():
    outbound = {
        "transport": "railway",
        "price": {"amount": 2500, "currency": "RUB"},
        "duration_min": 600,
    }
    inbound = {
        "transport": "avia",
        "price": {"amount": 6000, "currency": "RUB"},
        "duration_min": 90,
    }
    hotel = {
        "name": "Тест Отель",
        "best_offer": {
            "price": {"amount": 12000, "currency": "RUB"},
            "price_basis": "stay_total",
        },
    }

    text = travel._format_trip(
        "Москва", "Казань", "2026-10-15", "2026-10-18",
        outbound, inbound, hotel,
    )

    assert "20 500 ₽" in text
    assert "три" in text.lower() or "трёх" in text.lower()


def test_merge_variants_deduplicates_same_offer():
    cheap = {
        "offer_id": "same",
        "transport": "railway",
        "price": {"amount": 2500, "currency": "RUB"},
        "duration_min": 600,
    }
    duplicate = dict(cheap)
    fast = {
        "offer_id": "fast",
        "transport": "avia",
        "price": {"amount": 6000, "currency": "RUB"},
        "duration_min": 90,
    }

    merged = travel._merge_variants([
        {"variants": [cheap, fast]},
        {"variants": [duplicate, fast]},
    ])

    assert [item["offer_id"] for item in merged] == ["same", "fast"]



def test_transport_comparison_available_in_both_main_menus():
    from bot.keyboards.common_kb import main_menu_keyboard, persistent_menu_keyboard

    assert any(
        button.text == "🚦 Сравнить транспорт" and button.callback_data == "travel:compare"
        for row in main_menu_keyboard().inline_keyboard for button in row
    )
    assert any(
        button.text == "🚦 Сравнить транспорт"
        for row in persistent_menu_keyboard().keyboard for button in row
    )


@pytest.mark.asyncio
async def test_transport_comparison_entrypoints_reset_and_start_same_state():
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from bot.handlers.common import persistent_compare_transport
    from bot.states.search import MultiTransportStates

    for inline in (False, True):
        message = SimpleNamespace(answer=AsyncMock())
        state = SimpleNamespace(clear=AsyncMock(), set_state=AsyncMock())
        if inline:
            callback = SimpleNamespace(message=message, answer=AsyncMock())
            await travel.cb_compare_start(callback, state)
            callback.answer.assert_awaited_once()
        else:
            await persistent_compare_transport(message, state)
        state.clear.assert_awaited_once()
        state.set_state.assert_awaited_once_with(MultiTransportStates.choosing_origin)
        message.answer.assert_awaited_once()
        assert "электричка" in message.answer.call_args.args[0]


def test_compare_summary_includes_all_four_transport_modes():
    modes = ("avia", "railway", "bus", "etrain")
    meta = {"modes_summary": {mode: {"count": 1, "min_price": 500, "min_duration_min": 60} for mode in modes}}
    result = travel._format_compare("Москва", "Тверь", "2026-12-10", [], meta)
    for mode in modes:
        assert travel.TRANSPORT_LABELS[mode] in result
    assert "нет в полученной выдаче" not in result



def test_user_guide_matches_in_bot_guide_and_is_accessible():
    from pathlib import Path
    from bot.handlers.common import GUIDE_SECTIONS
    from bot.keyboards.common_kb import main_menu_keyboard, persistent_menu_keyboard

    expected = "# Инструкция A_TicketBot\n\n" + "\n".join(
        f"## {heading}\n\n{body}\n" for heading, body in GUIDE_SECTIONS
    )
    assert (Path(__file__).resolve().parents[1] / "USER_GUIDE.md").read_text(encoding="utf-8") == expected
    assert any(button.callback_data == "menu:guide" for row in main_menu_keyboard().inline_keyboard for button in row)
    assert any(button.text == "📖 Инструкция" for row in persistent_menu_keyboard().keyboard for button in row)
    assert all(len(heading) + len(body) < 4000 for heading, body in GUIDE_SECTIONS)


@pytest.mark.asyncio
async def test_home_opens_full_menu():
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from bot.handlers.common import persistent_home

    message = SimpleNamespace(answer=AsyncMock(), from_user=SimpleNamespace(id=1), bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="test_bot"))))
    state = SimpleNamespace(clear=AsyncMock())
    await persistent_home(message, state)
    markup = message.answer.call_args.kwargs["reply_markup"]
    callbacks = {button.callback_data for row in markup.inline_keyboard for button in row}
    assert {"travel:compare", "profile:open", "menu:favorites", "menu:guide", "menu:settings"} <= callbacks
