from unittest.mock import AsyncMock
from types import SimpleNamespace
import pytest
from bot.keyboards.common_kb import main_menu_keyboard, cheap_menu_keyboard, more_menu_keyboard
from bot.handlers.common import persistent_cheap
from bot.services.tutu_mcp import TutuMCPClient

def labels(markup):
    return [b.text for row in markup.keyboard for b in row]

def test_four_primary_buttons():
    kb = main_menu_keyboard()
    assert [len(row) for row in kb.keyboard] == [2,2]
    assert labels(kb) == ["🔍 Найти билеты","🔥 Дешёвые билеты","🚦 Сравнить транспорт","☰ Ещё"]

def test_discovery_two_choices():
    assert labels(cheap_menu_keyboard()) == ["📅 Цены на месяц","⚡ Дешёвые за границу","⬅️ Назад"]

def test_more_compact_and_retains_functions():
    kb = more_menu_keyboard()
    assert max(map(len,kb.keyboard)) == 2
    assert set(labels(kb)) == {"👤 Пассажиры","🔔 Мои оповещения","🎫 Мои билеты","⭐ Избранное","📜 История поиска",
        "🏨 Найти отель","🧳 Рассчитать поездку","⚙️ Настройки","📖 Помощь","🏠 Главное меню","🤖 Подключить Dot в ChatGPT"}

@pytest.mark.asyncio
async def test_exact_discovery_explanations():
    message = SimpleNamespace(answer=AsyncMock())
    state = SimpleNamespace(clear=AsyncMock())
    await persistent_cheap(message,state)
    text = message.answer.await_args.args[0]
    assert "Знаю направление — ищу дату" in text
    assert "Хочу улететь выгодно — ищу страну или город" in text

REF = {"departure_station_code":"1","arrival_station_code":"2","departure_at":"2027-01-01","train_number":"001"}

@pytest.mark.asyncio
async def test_rail_full_geometry_and_together():
    client = TutuMCPClient()
    client._call = AsyncMock(return_value={})
    await client.get_rail_seatmap(REF,car_number="5",view="full")
    client._call.assert_awaited_once_with("get_rail_seatmap",{"details_ref":REF,"car_number":"5","view":"full"})
    client._call.reset_mock()
    await client.get_rail_seatmap(REF,task="together",seats_together=3)
    client._call.assert_awaited_once_with("get_rail_seatmap",{"details_ref":REF,"view":"compact","task":"together","seats_together":3})

@pytest.mark.asyncio
async def test_rail_bad_input_never_calls_supplier():
    client = TutuMCPClient()
    client._call = AsyncMock()
    with pytest.raises(ValueError):
        await client.get_rail_seatmap({},view="full")
    with pytest.raises(ValueError):
        await client.get_rail_seatmap(REF,task="together",seats_together=7)
    client._call.assert_not_called()
