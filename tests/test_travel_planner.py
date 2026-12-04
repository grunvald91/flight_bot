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
    from aiogram.types import ReplyKeyboardMarkup
    from bot.keyboards.common_kb import main_menu_keyboard, persistent_menu_keyboard

    for factory in (main_menu_keyboard, persistent_menu_keyboard):
        markup = factory()
        assert isinstance(markup, ReplyKeyboardMarkup)
        assert any(button.text == "🚦 Сравнить транспорт" for row in markup.keyboard for button in row)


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
    from bot.keyboards.common_kb import more_menu_keyboard

    expected = "# Инструкция A_TicketBot\n\n" + "\n".join(
        f"## {heading}\n\n{body}\n" for heading, body in GUIDE_SECTIONS
    )
    assert (Path(__file__).resolve().parents[1] / "USER_GUIDE.md").read_text(encoding="utf-8") == expected
    assert any(button.text == "📖 Помощь" for row in more_menu_keyboard().keyboard for button in row)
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
    from aiogram.types import ReplyKeyboardMarkup
    assert isinstance(markup, ReplyKeyboardMarkup)
    labels = {button.text for row in markup.keyboard for button in row}
    assert labels == {"🔍 Найти билеты", "🚦 Сравнить транспорт", "🔥 Дешёвые билеты", "☰ Ещё"}
    assert len(markup.keyboard) == 2


@pytest.mark.asyncio
async def test_find_tickets_starts_chat_search_not_inline():
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from bot.handlers.common import persistent_search, cb_search_from_menu
    from bot.states.search import SearchStates

    for via_callback in (False, True):
        message = SimpleNamespace(answer=AsyncMock(), from_user=SimpleNamespace(id=42), chat=SimpleNamespace(type="private", id=42))
        state = SimpleNamespace(clear=AsyncMock(), set_state=AsyncMock())
        if via_callback:
            callback = SimpleNamespace(message=message, from_user=SimpleNamespace(id=42), answer=AsyncMock())
            await cb_search_from_menu(callback, state)
            callback.answer.assert_awaited_once()
        else:
            await persistent_search(message, state)
        state.clear.assert_awaited_once()
        state.set_state.assert_not_awaited()
        message.answer.assert_awaited_once()
        assert "Выберите вид транспорта" in message.answer.call_args.args[0]
        rows=message.answer.call_args.kwargs["reply_markup"].inline_keyboard
        assert {b.callback_data for row in rows for b in row}=={"transportpick:avia","transportpick:railway","transportpick:bus","transportpick:etrain","travel:compare"}


@pytest.mark.asyncio
async def test_back_to_menu_restores_reply_keyboard():
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from aiogram.types import ReplyKeyboardMarkup
    from bot.handlers.common import cb_back_to_menu

    message = SimpleNamespace(answer=AsyncMock(), edit_reply_markup=AsyncMock(), edit_text=AsyncMock())
    callback = SimpleNamespace(message=message, from_user=SimpleNamespace(id=1), bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="test_bot"))), answer=AsyncMock())
    state = SimpleNamespace(clear=AsyncMock())
    await cb_back_to_menu(callback, state)
    state.clear.assert_awaited_once()
    callback.answer.assert_awaited_once()
    message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    message.edit_text.assert_not_awaited()
    assert isinstance(message.answer.call_args.kwargs["reply_markup"], ReplyKeyboardMarkup)


def test_menu_uses_only_reply_buttons_and_keeps_admin_private(monkeypatch):
    from aiogram.types import KeyboardButton, ReplyKeyboardMarkup
    from bot.handlers import admin
    from bot.keyboards.common_kb import main_menu_keyboard, persistent_menu_keyboard, more_menu_keyboard
    monkeypatch.setattr(admin, "ADMIN_IDS", {42})
    for factory in (main_menu_keyboard, persistent_menu_keyboard):
        normal = factory(user_id=1)
        assert isinstance(normal, ReplyKeyboardMarkup)
        assert normal.is_persistent
        assert all(isinstance(button, KeyboardButton) for row in normal.keyboard for button in row)
        assert "🛠 Админка" not in {button.text for row in normal.keyboard for button in row}
        assert "🛠 Админка" not in {button.text for row in factory(user_id=42).keyboard for button in row}
    assert "🛠 Админка" in {button.text for row in more_menu_keyboard(42).keyboard for button in row}
    assert "🛠 Админка" not in {button.text for row in more_menu_keyboard(1).keyboard for button in row}


@pytest.mark.asyncio
async def test_back_keeps_entered_data():
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from bot.handlers.common import persistent_back
    from bot.states.search import SearchStates
    state = SimpleNamespace(get_state=AsyncMock(return_value=SearchStates.choosing_date.state),
        get_data=AsyncMock(return_value={}), set_state=AsyncMock(), clear=AsyncMock())
    message = SimpleNamespace(answer=AsyncMock())
    await persistent_back(message, state)
    state.set_state.assert_awaited_once_with(SearchStates.choosing_destination)
    state.clear.assert_not_awaited()


def test_section_keyboards_are_compact():
    from bot.keyboards.common_kb import cheap_menu_keyboard, trip_menu_keyboard, more_menu_keyboard, search_input_keyboard
    assert len(cheap_menu_keyboard().keyboard) == 3
    assert len(trip_menu_keyboard().keyboard) == 2
    assert len(more_menu_keyboard().keyboard) == 6
    assert max(map(len, more_menu_keyboard().keyboard)) == 2
    assert len(search_input_keyboard().keyboard) == 1


def test_compare_merges_summary_from_both_searches():
    rail = {"transport":"railway","offer_id":"same","price":{"amount":100,"currency":"RUB"},"duration_min":60}
    bus = {"transport":"bus","offer_id":"same","price":{"amount":80,"currency":"RUB"},"duration_min":90}
    first = {"variants":[rail],"meta":{"modes_summary":{"railway":{"count":1,"min_price":100}}}}
    second = {"variants":[bus],"meta":{"modes_summary":{"bus":{"count":1,"min_price":80},"etrain":{"count":1,"min_price":50}}}}
    variants = travel._merge_variants([first,second])
    assert len(variants) == 2
    summary = travel._compare_meta([first,second], variants)["modes_summary"]
    assert summary["bus"]["min_price"] == 80 and summary["railway"]["min_price"] == 100
    assert summary["etrain"]["min_price"] == 50


@pytest.mark.asyncio
async def test_stale_calendar_cannot_change_search():
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from bot.handlers.calendar import StaleCalendarFilter, calendar_cancel
    from bot.states.search import SearchStates
    state = SimpleNamespace(get_state=AsyncMock(return_value=SearchStates.choosing_destination.state), clear=AsyncMock())
    callback = SimpleNamespace(data="caldate:search:2099-12-10", answer=AsyncMock())
    assert await StaleCalendarFilter()(callback,state)
    callback.data = "calcancel:search"
    await calendar_cancel(callback,state)
    state.clear.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,method",[("railway","search_rail"),("bus","search_bus"),("etrain","search_etrain")])
async def test_ground_search_uses_dedicated_provider_and_one_card(monkeypatch,mode,method):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from datetime import date,timedelta
    day=(date.today()+timedelta(days=1)).isoformat()
    offer={"price":{"amount":123,"currency":"RUB"},"legs":[{"segments":[{"from":"Город — станция А","to":"Город — станция Б","departure_at":day+"T10:00:00+03:00","arrival_at":day+"T11:00:00+03:00","voyage_no":"123","carrier":"Тест"}]}],"checkout_url":"https://www.tutu.ru/example"}
    fn=AsyncMock(return_value={"offers":[offer]})
    monkeypatch.setattr(travel.tutu_mcp,method,fn)
    save=AsyncMock()
    monkeypatch.setattr(travel,"save_ground_route",save)
    card=SimpleNamespace(edit_text=AsyncMock())
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),answer=AsyncMock(return_value=card))
    await travel.run_ground(message,mode,"Москва","Казань",day,42)
    counts={"passengers":1} if mode=="railway" else {"adults":1,"children":0} if mode=="bus" else {}
    fn.assert_awaited_once_with("Москва","Казань",day,page=1,page_size=5,sort="price_asc",**counts)
    save.assert_awaited_once_with(42,mode,"Москва","Казань")
    message.answer.assert_awaited_once()
    card.edit_text.assert_awaited_once()
    assert "станция А" in card.edit_text.call_args.args[0]
    assert "123 ₽" in card.edit_text.call_args.args[0]
    assert any(b.callback_data.startswith("groundbuy:") for row in card.edit_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row if b.callback_data)


@pytest.mark.asyncio
async def test_ground_routes_are_owner_and_mode_scoped(monkeypatch):
    from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker
    from database.models import Base
    from database import crud
    engine=create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn: await conn.run_sync(Base.metadata.create_all)
        monkeypatch.setattr(crud,"async_session_maker",async_sessionmaker(engine,expire_on_commit=False))
        for dest in ["Казань","Тула","Тверь","Рязань","Коломна","Владимир","Казань"]:
            await crud.save_ground_route(42,"railway","Москва",dest)
        await crud.save_ground_route(42,"bus","Москва","Тула")
        await crud.save_ground_route(99,"railway","Москва","Пермь")
        assert await crud.get_ground_routes(42,"railway")==[("Москва",d) for d in ["Казань","Владимир","Коломна","Рязань","Тверь"]]
        assert await crud.get_ground_routes(42,"railway",offset=5)==[("Москва","Тула")]
        assert await crud.get_ground_routes(42,"bus")==[("Москва","Тула")]
    finally: await engine.dispose()


def test_ground_links_reject_untrusted_domains():
    assert travel._ground_url("https://bus.tutu.ru/seats")
    for value in ("https://tutu.ru.evil.example/","http://tutu.ru/","https://tutu.ru@evil.example/","https://tutu.ru:444/"):
        assert travel._ground_url(value) is None


def test_party_counts_mode_limits():
    assert travel._party_valid("avia",{"adults":2,"children":3,"infants":1})
    assert not travel._party_valid("avia",{"adults":1,"children":0,"infants":2})
    assert not travel._party_valid("bus",{"adults":2,"children":7,"infants":0})
    assert travel._party_valid("bus",{"adults":2,"children":6,"infants":0})
    assert not travel._party_valid("railway",{"adults":2,"children":1,"infants":0})
    assert travel._party_valid("railway",{"adults":3,"children":0,"infants":0})
    assert not travel._party_valid("avia",{"adults":True,"children":0,"infants":0})


@pytest.mark.asyncio
async def test_party_selection_is_owned_and_bus_group_counts_survive_paging(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from datetime import date,timedelta
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.fsm.storage.base import StorageKey
    state=FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=1,chat_id=42,user_id=42))
    day=(date.today()+timedelta(days=1)).isoformat()
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),message_id=123,edit_text=AsyncMock())
    await travel.start_party_search(message,state,"bus","Москва","Казань",day,42,edit=True)
    data=await state.get_data()
    callback=SimpleNamespace(message=message,from_user=SimpleNamespace(id=99),answer=AsyncMock(),data=f"party:{data['party_nonce']}:children:plus")
    await travel.change_party(callback,state)
    assert (await state.get_data())["party_counts"]["children"]==0
    callback.from_user.id=42
    await travel.change_party(callback,state)
    assert (await state.get_data())["party_counts"]["children"]==1
    run=AsyncMock()
    monkeypatch.setattr(travel,"run_ground",run)
    callback.data=f"party:{data['party_nonce']}:go"
    await travel.change_party(callback,state)
    party={"adults":1,"children":1,"infants":0}
    run.assert_awaited_once_with(message,"bus","Москва","Казань",day,42,edit=True,party=party)
    key=travel.tutu_search_cache.put({"offers":[],"meta":{"mode":"bus","owner_id":42,"chat_id":42,"origin":"Москва","destination":"Казань","departure_date":day,"page":1,"sort":"price_asc","has_next":True,"party":party}})
    callback.data=f"groundpage:{key}:next"
    await travel.ground_page(callback)
    run.assert_awaited_with(message,"bus","Москва","Казань",day,42,edit=True,page=2,sort="price_asc",save=False,party=party)


@pytest.mark.asyncio
async def test_provider_avia_and_bus_receive_group_counts(monkeypatch):
    from unittest.mock import AsyncMock
    client=TutuMCPClient()
    call=AsyncMock(return_value={"offers":[],"meta":{"has_more":False}})
    monkeypatch.setattr(client,"_call",call)
    await client.search_avia_all("Москва","Казань","2090-01-01",adults=2,children=2,infants=1)
    args=call.call_args.args[1]
    assert (args["adults"],args["children"],args["infants"])==(2,2,1)
    await client.search_bus("Москва","Казань","2090-01-01",adults=2,children=2)
    assert call.call_args.args[1]["children"]==2


@pytest.mark.asyncio
async def test_tutu_group_search_preserves_airport_names(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from datetime import date,timedelta
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.fsm.storage.base import StorageKey
    from bot.handlers import tutu
    state=FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=1,chat_id=42,user_id=42))
    day=(date.today()+timedelta(days=1)).isoformat()
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),message_id=123,edit_text=AsyncMock())
    await travel.start_party_search(message,state,"avia","Шереметьево","Стамбул",day,42,edit=True,source="tutu")
    data=await state.get_data()
    run=AsyncMock(return_value=True)
    monkeypatch.setattr(tutu,"_run_tutu_search",run)
    callback=SimpleNamespace(message=message,from_user=SimpleNamespace(id=42),answer=AsyncMock(),data=f"party:{data['party_nonce']}:go")
    await travel.change_party(callback,state)
    run.assert_awaited_once_with(message,"Шереметьево","Стамбул",day,owner_id=42,progress_message=message,party={"adults":1,"children":0,"infants":0})


@pytest.mark.asyncio
async def test_old_calendar_cannot_cancel_or_navigate_current_route():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from bot.handlers.calendar import StaleCalendarFilter,calendar_cancel,calendar_navigate
    from bot.states.search import GroundSearchStates
    state=SimpleNamespace(get_state=AsyncMock(return_value=GroundSearchStates.choosing_date.state),
                          get_data=AsyncMock(return_value={"ground_calendar_id":123}),clear=AsyncMock())
    message=SimpleNamespace(message_id=99,edit_text=AsyncMock(),edit_reply_markup=AsyncMock())
    callback=SimpleNamespace(data="caldate:ground:2099-12-10",message=message,answer=AsyncMock())
    assert await StaleCalendarFilter()(callback,state)
    callback.data="calcancel:ground"
    await calendar_cancel(callback,state)
    state.clear.assert_not_awaited()
    callback.data="calnav:ground:2099-12"
    await calendar_navigate(callback,state)
    message.edit_reply_markup.assert_not_awaited()


@pytest.mark.asyncio
async def test_ground_page_invalidates_old_result_buttons(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from datetime import date,timedelta
    day=(date.today()+timedelta(days=1)).isoformat()
    key=travel.tutu_search_cache.put({"offers":[],"meta":{"mode":"bus","owner_id":42,"chat_id":42,"message_id":123,
        "origin":"Москва","destination":"Казань","departure_date":day,"page":1,"sort":"price_asc","has_next":True}})
    callback=SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),message_id=99),
        from_user=SimpleNamespace(id=42),answer=AsyncMock(),data=f"groundpage:{key}:next")
    run=AsyncMock()
    monkeypatch.setattr(travel,"run_ground",run)
    await travel.ground_page(callback)
    run.assert_not_awaited()
    callback.message.message_id=123
    await travel.ground_page(callback)
    run.assert_awaited_once()
    assert travel.tutu_search_cache.get(key) is None
    await travel.ground_page(callback)
    assert run.await_count==1


@pytest.mark.asyncio
async def test_party_counts_preserved_when_changing_date():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from datetime import date,timedelta
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.fsm.storage.base import StorageKey
    state=FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=1,chat_id=42,user_id=42))
    day=date.today()+timedelta(days=1)
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),message_id=123,edit_text=AsyncMock())
    await travel.start_party_search(message,state,"avia","AER","MOW",day.isoformat(),42,edit=True)
    party={"adults":2,"children":1,"infants":1}
    await state.update_data(party_counts=party)
    await travel.party_back(message,state,edit=True)
    await travel.start_party_search(message,state,"avia","AER","MOW",(day+timedelta(days=1)).isoformat(),42,edit=True)
    assert (await state.get_data())["party_counts"]==party
    await travel.start_party_search(message,state,"avia","AER","LED",day.isoformat(),42,edit=True)
    assert (await state.get_data())["party_counts"]=={"adults":1,"children":0,"infants":0}


def test_ground_datetime_shows_arrival_day_and_keeps_provider_local_time():
    assert travel._ground_datetime("2090-10-02T03:05:00+05:00")=="02.10 03:05"
    assert travel._ground_datetime(None)=="время не указано"


@pytest.mark.asyncio
async def test_saved_party_selection_passes_only_counts(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from datetime import date,timedelta
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.fsm.storage.base import StorageKey
    from bot.services import passenger_profile_store as store
    state=FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=1,chat_id=42,user_id=42))
    day=(date.today()+timedelta(days=1)).isoformat()
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),message_id=123,edit_text=AsyncMock())
    await travel.start_party_search(message,state,"avia","AER","MOW",day,42,edit=True)
    data=await state.get_data()
    monkeypatch.setattr(store,"has_passenger_profile",AsyncMock(return_value=True))
    monkeypatch.setattr(store,"create_web_launch",AsyncMock(return_value="synthetic-token"))
    counts={"adults":2,"children":1,"infants":0}
    consume=AsyncMock(return_value=counts)
    monkeypatch.setattr(store,"consume_party_counts",consume)
    callback=SimpleNamespace(message=message,from_user=SimpleNamespace(id=42),answer=AsyncMock(),data=f"party:{data['party_nonce']}:saved")
    await travel.change_party(callback,state)
    assert (await state.get_data())["party_token"]=="synthetic-token"
    callback.data=f"party:{data['party_nonce']}:go"
    search=AsyncMock()
    monkeypatch.setattr("bot.handlers.search._do_search",search)
    await travel.change_party(callback,state)
    search.assert_not_awaited()
    assert (await state.get_data())["party_token"]=="synthetic-token"
    callback.data=f"party:{data['party_nonce']}:apply"
    callback.from_user.id=99
    await travel.change_party(callback,state)
    consume.assert_not_awaited()
    callback.from_user.id=42
    await travel.change_party(callback,state)
    consume.assert_awaited_once_with(42,"synthetic-token","avia",day)
    data=await state.get_data()
    assert data["party_counts"]==counts and data["party_token"] is None


@pytest.mark.asyncio
async def test_cancel_pending_saved_party_retains_date_warning(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from datetime import date,timedelta
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.fsm.storage.base import StorageKey
    from bot.services import passenger_profile_store as store
    state=FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=1,chat_id=42,user_id=42))
    day=date.today()+timedelta(days=1)
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),message_id=123,edit_text=AsyncMock())
    await travel.start_party_search(message,state,"avia","AER","MOW",day.isoformat(),42,edit=True)
    await state.update_data(party_applied=True,party_counts={"adults":1,"children":1,"infants":0})
    data=await state.get_data()
    monkeypatch.setattr(store,"has_passenger_profile",AsyncMock(return_value=True))
    monkeypatch.setattr(store,"create_web_launch",AsyncMock(return_value="synthetic-token"))
    cb=SimpleNamespace(message=message,from_user=SimpleNamespace(id=42),answer=AsyncMock(),data=f"party:{data['party_nonce']}:saved")
    await travel.change_party(cb,state)
    cb.data=f"party:{data['party_nonce']}:manual"
    await travel.change_party(cb,state)
    assert (await state.get_data())["party_applied"] is True
    assert (await state.get_data())["party_token"] is None
    await travel.start_party_search(message,state,"avia","AER","MOW",(day+timedelta(days=1)).isoformat(),42,edit=True)
    assert (await state.get_data())["party_date_changed"] is True


def test_comparison_checkout_links_are_https_and_tutu_only():
    assert travel._item_url({"checkout_url": "https://evil.example/", "search_results_url": "https://www.tutu.ru/search"}) == "https://www.tutu.ru/search"
    for value in ("http://tutu.ru/", "https://tutu.ru.evil.example/", "https://evil.example/", "https://tutu.ru/\\@evil.example", "https://tutu.ru/ a"):
        assert travel._item_url({"checkout_url": value}) is None

def test_native_transport_comparison_keeps_all_modes_and_independent_minima():
    meta={"modes_summary":{"avia":{"count":2,"min_price":500,"min_duration_min":60}}}
    rich=travel._rich_compare("Москва","Тверь","2026-12-10",[],meta)
    blocks=rich.model_dump(exclude_none=True)["blocks"]
    table=next(b for b in blocks if b["type"]=="table")
    assert table["is_compact"] is True and len(table["cells"])==5
    assert table["cells"][1][1]["text"]!="—"
    assert table["cells"][2][1]["text"]=="—"
    assert "разным рейсам" in str(blocks)
