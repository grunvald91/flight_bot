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
    assert len(kb.inline_keyboard)==4
    assert kb.inline_keyboard[0][0].style=="success"
    assert kb.inline_keyboard[0][0].callback_data=="fare:abcdefghij:tutu:3"
    assert kb.inline_keyboard[2][0].callback_data==f"watch:AER:MOW:{DAY}:"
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


def test_old_flights_are_removed_and_adjacent_dates_expire():
    payload=sample(2)
    old=(date.today()-timedelta(days=1)).isoformat()
    payload["options"][0]["departure_at"]=old
    payload["meta"]["nearby"]=[{"day":old,"price":100}]
    text,kb=search._list_card("abcdefghij",payload)
    assert "1 вар." in text
    assert "Соседние даты" not in text
    assert not any(":date:" in (b.callback_data or "") for row in kb.inline_keyboard for b in row)


@pytest.mark.asyncio
async def test_archive_keeps_provider_link_for_selected_flight(tmp_path,monkeypatch):
    payload=sample(1)
    payload["options"][0]["link"]="/search/AER0312MOW1?flight=DP123"
    archive=DiscoveryArchive(tmp_path/"fares.sqlite3")
    archive.put_fares("abcdefghij",payload)
    text,kb=search._detail_card("abcdefghij",archive.get("abcdefghij"),0,"a","p",0)
    assert kb.inline_keyboard[0][0].callback_data=="fare:abcdefghij:tutu:0"
    assert kb.inline_keyboard[1][0].callback_data=="fare:abcdefghij:buy:0"
    monkeypatch.setattr(search,"_load_result",lambda key:archive.get(key))
    from bot.services import purchase_followup
    schedule=AsyncMock()
    monkeypatch.setattr(purchase_followup,"safe_schedule",schedule)
    message=SimpleNamespace(chat=SimpleNamespace(id=42,type="private"),reply_markup=kb,answer=AsyncMock())
    cb=SimpleNamespace(data=kb.inline_keyboard[1][0].callback_data,from_user=SimpleNamespace(id=42),message=message,answer=AsyncMock())
    await search.fare_card_action(cb)
    link=message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url
    assert "flight=DP123" in link
    schedule.assert_awaited_once()
    assert schedule.await_args.args[0:2]==(42,"avia")
    assert schedule.await_args.args[2]["from"]=="Сочи"
    cb.from_user.id=43
    await search.fare_card_action(cb)
    schedule.assert_awaited_once()
    payload["options"][0]["link"]="//malicious.example"
    text,kb=search._detail_card("abcdefghij",payload,0,"a","p",0)
    assert kb.inline_keyboard[0][0].callback_data=="fare:abcdefghij:tutu:0"
    assert kb.inline_keyboard[1][0].url.startswith("https://www.aviasales.ru/")
    assert kb.inline_keyboard[1][0].text=="Проверить рейсы на Aviasales"


@pytest.mark.asyncio
async def test_calendar_search_reuses_message(monkeypatch):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.fsm.storage.base import StorageKey
    from bot.handlers import travel
    run=AsyncMock()
    monkeypatch.setattr(search,"_do_search",run)
    state=FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=1,chat_id=42,user_id=42))
    await state.set_state(search.SearchStates.choosing_date)
    await state.update_data(origin="AER",destination="MOW",search_calendar_id=123)
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),message_id=123,edit_text=AsyncMock())
    callback=SimpleNamespace(data=f"caldate:search:{DAY}",message=message,from_user=SimpleNamespace(id=42),answer=AsyncMock())
    await search.cb_search_calendar_date(callback,state)
    run.assert_not_awaited()
    data=await state.get_data()
    assert await state.get_state()==travel.PartySearchStates.choosing_party.state
    assert data["party_day"]==DAY
    callback.data=f"party:{data['party_nonce']}:go"
    await travel.change_party(callback,state)
    run.assert_awaited_once_with(message,"AER","MOW",DAY,owner_id=42,replace=True,prefer_tutu=True,party={"adults":1,"children":0,"infants":0})


@pytest.mark.asyncio
async def test_concurrent_card_callback_does_not_duplicate_search(monkeypatch):
    import asyncio
    started,release=asyncio.Event(),asyncio.Event()
    async def hold(callback,state=None):
        started.set()
        await release.wait()
    monkeypatch.setattr(search,"_fare_card_action",hold)
    callback=SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=42),message_id=123),answer=AsyncMock())
    task=asyncio.create_task(search.fare_card_action(callback))
    try:
        # Surface an early task exception instead of waiting indefinitely
        # for a signal from a callback that never started.
        await asyncio.wait_for(started.wait(),timeout=3)
        await asyncio.wait_for(search.fare_card_action(callback),timeout=3)
        callback.answer.assert_awaited_once()
    finally:
        release.set()
        await asyncio.wait_for(task,timeout=3)
    assert not search._ACTIVE_CARDS


@pytest.mark.asyncio
async def test_stale_button_on_current_message_is_rejected(monkeypatch):
    payload=sample(1)
    monkeypatch.setattr(search,"_load_result",lambda key:payload)
    _,markup=search._list_card("abcdefghij",payload)
    callback=SimpleNamespace(data="fare:abcdefghij:l:c:p:99",from_user=SimpleNamespace(id=42),message=SimpleNamespace(chat=SimpleNamespace(id=42),message_id=1,reply_markup=markup,edit_text=AsyncMock()),answer=AsyncMock())
    await search.fare_card_action(callback)
    callback.message.edit_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("outcome", ["found", "empty", "error"])
async def test_primary_search_keeps_one_card_on_tutu_and_fallback(monkeypatch, tmp_path, replace, outcome):
    from bot.handlers import tutu
    status = SimpleNamespace(edit_text=AsyncMock(), message_id=123)
    message = SimpleNamespace(chat=SimpleNamespace(type="private", id=42),
                              from_user=SimpleNamespace(id=42),
                              answer=AsyncMock(return_value=status),
                              edit_text=AsyncMock(), message_id=123)
    card = message if replace else status

    async def provider(*args, **kwargs):
        assert kwargs["progress_message"] is card
        assert kwargs["owner_id"] == 42
        assert kwargs["compare_url"] is True
        if outcome == "error":
            raise RuntimeError("synthetic upstream failure")
        if outcome == "found":
            await card.edit_text("Tutu result")
            return True
        return False

    primary = AsyncMock(side_effect=provider)
    monkeypatch.setattr(tutu, "_run_tutu_search", primary)
    monkeypatch.setattr(search, "discovery_archive", DiscoveryArchive(tmp_path/"fares.sqlite3"))
    fallback = AsyncMock(return_value=[])
    monkeypatch.setattr(search.aviasales_api, "search_direct_on_date", fallback)
    monkeypatch.setattr(search.aviasales_api, "search_prices_for_dates", AsyncMock(return_value=sample(1)["options"]))
    monkeypatch.setattr(search.aviasales_api, "get_nearby_cheapest", AsyncMock(return_value=[]))
    await search._do_search(message, "AER", "MOW", DAY, owner_id=42, replace=replace, prefer_tutu=True)
    primary.assert_awaited_once()
    assert message.answer.await_count == (0 if replace else 1)
    assert card.edit_text.await_count == (2 if replace else 1)
    if outcome == "found":
        fallback.assert_not_awaited()
        assert card.edit_text.call_args.args[0] == "Tutu result"
    else:
        fallback.assert_awaited_once()
        assert "1 вар." in card.edit_text.call_args.args[0]


@pytest.mark.asyncio
async def test_recent_route_picker_deduplicates_and_skips_origin_destination(monkeypatch):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.fsm.storage.base import StorageKey
    state=FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=1,chat_id=42,user_id=42))
    monkeypatch.setattr(search,"get_recent_air_routes",AsyncMock(return_value=[("AER","MOW"),("AER","MOW"),("MOW","AER"),("bad","MOW"),("MOW","MOW")]))
    monkeypatch.setattr(search.discovery_archive,"recent_air_routes",Mock(return_value=[("AER","MOW"),("LED","MOW")]))
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),from_user=SimpleNamespace(id=42),answer=AsyncMock(),edit_text=AsyncMock())
    await search.cmd_search(message,state)
    markup=message.answer.call_args.kwargs["reply_markup"]
    assert len(markup.inline_keyboard)==4
    first=markup.inline_keyboard[0][0]
    assert "AER" in first.text and "MOW" in first.text
    callback=SimpleNamespace(data=first.callback_data,from_user=SimpleNamespace(id=42),message=message,answer=AsyncMock())
    await search.cb_recent_route(callback,state)
    data=await state.get_data()
    assert data["origin"]=="AER" and data["destination"]=="MOW"
    assert await state.get_state()==search.SearchStates.choosing_date.state
    assert "календаре" in message.edit_text.call_args.args[0]
    assert any(b.callback_data=="search:nodate" for row in message.edit_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row)
    await search.cb_recent_route(callback,state)
    assert message.edit_text.await_count==1


@pytest.mark.asyncio
async def test_recent_route_private_scope_and_new_route(monkeypatch):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.fsm.storage.base import StorageKey
    state=FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=1,chat_id=42,user_id=42))
    lookup=AsyncMock(return_value=[("AER","MOW")])
    monkeypatch.setattr(search,"get_recent_air_routes",lookup)
    monkeypatch.setattr(search.discovery_archive,"recent_air_routes",Mock(return_value=[]))
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),from_user=SimpleNamespace(id=999),answer=AsyncMock(),edit_text=AsyncMock())
    await search.cmd_search(message,state,owner_id=42)
    lookup.assert_awaited_once_with(42,limit=15)
    button=message.answer.call_args.kwargs["reply_markup"].inline_keyboard[-1][0]
    callback=SimpleNamespace(data=button.callback_data,from_user=SimpleNamespace(id=99),message=message,answer=AsyncMock())
    await search.cb_recent_route(callback,state)
    message.edit_text.assert_not_awaited()
    callback.from_user.id=42
    await search.cb_recent_route(callback,state)
    assert await state.get_state()==search.SearchStates.choosing_origin.state
    assert (await state.get_data())["recent_picker"] is None
    assert "Введите город вылета" in message.edit_text.call_args.args[0]
    message.chat.type="group"
    await search.cmd_search(message,state,owner_id=42)
    assert lookup.await_count==1
    assert "Введите город вылета" in message.answer.call_args.args[0]


def test_archive_recent_routes_scoped_to_private_owner(tmp_path):
    archive=DiscoveryArchive(tmp_path/"recent.sqlite3")
    first=sample(1)
    archive.put_fares("abcdefghij",first)
    archive.put("abcdefghik",{"meta":{"kind":"tutu","owner_id":42,"chat_id":42,"origin":"MOW","destination":"AER"},"offers":[]})
    archive.put("abcdefghil",{"meta":{"kind":"tutu","owner_id":99,"chat_id":99,"origin":"LED","destination":"MOW"},"offers":[]})
    archive.put("abcdefghim",{"meta":{"kind":"tutu","owner_id":42,"chat_id":-100,"origin":"LED","destination":"AER"},"offers":[]})
    assert archive.recent_air_routes(42)==[("MOW","AER"),("AER","MOW")]
    assert archive.recent_air_routes(99)==[("LED","MOW")]


@pytest.mark.asyncio
async def test_recent_picker_hard_limit_and_history_hint(monkeypatch):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.fsm.storage.base import StorageKey
    state=FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=1,chat_id=42,user_id=42))
    routes=[("AER", "A"+chr(65+i//26)+chr(65+i%26)) for i in range(100)]
    monkeypatch.setattr(search,"get_recent_air_routes",AsyncMock(return_value=routes))
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),from_user=SimpleNamespace(id=42),answer=AsyncMock())
    await search.cmd_search(message,state)
    markup=message.answer.call_args.kwargs["reply_markup"]
    assert len(markup.inline_keyboard)==6
    assert (await state.get_data())["recent_routes"]==[list(r) for r in routes[:5]]
    assert "📜 История" in message.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_history_pages_are_compact_and_keep_repeat_buttons(monkeypatch):
    from datetime import datetime
    from bot.handlers import history
    entries=[SimpleNamespace(id=i+1,origin="AER",destination="MOW",search_type="route",depart_date=date.today(),created_at=datetime.now(),results_count=i) for i in range(6)]
    load=AsyncMock(return_value=entries)
    monkeypatch.setattr(history,"get_search_history",load)
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),answer=AsyncMock(),edit_text=AsyncMock())
    await history._show_history(message)
    load.assert_awaited_once_with(42,limit=6,offset=0)
    message.answer.assert_awaited_once()
    rows=message.answer.call_args.kwargs["reply_markup"].inline_keyboard
    assert len(rows)==13
    assert [row[0].callback_data for row in rows[:10:2]]==[f"history:dated:{i}" for i in range(1,6)]
    assert [row[0].callback_data for row in rows[1:10:2]]==[f"history:repeat:{i}" for i in range(1,6)]
    callback=SimpleNamespace(data="history:page:1",message=message,from_user=SimpleNamespace(id=99),answer=AsyncMock())
    state=SimpleNamespace(clear=AsyncMock())
    await history.cb_history_page(callback,state)
    message.edit_text.assert_not_awaited()
    callback.from_user.id=42
    load.return_value=entries[:1]
    await history.cb_history_page(callback,state)
    load.assert_awaited_with(42,limit=6,offset=5)
    message.edit_text.assert_awaited_once()
    assert "Страница 2" in message.edit_text.call_args.args[0]


@pytest.mark.asyncio
async def test_history_repeat_opens_fresh_calendar_and_rejects_foreign_entry(monkeypatch):
    from bot.handlers import history
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.fsm.storage.base import StorageKey
    state=FSMContext(storage=MemoryStorage(),key=StorageKey(bot_id=1,chat_id=42,user_id=42))
    entry=SimpleNamespace(origin="AER",destination="MOW",search_type="route",return_date=None,depart_date=date(2020,1,1))
    owned=AsyncMock(return_value=None)
    monkeypatch.setattr(history,"get_owned_search_entry",owned)
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),message_id=123,edit_text=AsyncMock())
    callback=SimpleNamespace(data="history:repeat:7",message=message,from_user=SimpleNamespace(id=42),answer=AsyncMock())
    await history.cb_history_repeat(callback,state)
    owned.assert_awaited_once_with(42,7)
    message.edit_text.assert_not_awaited()
    owned.return_value=entry
    await history.cb_history_repeat(callback,state)
    assert await state.get_state()==search.SearchStates.choosing_date.state
    assert (await state.get_data())["search_calendar_id"]==123
    run=AsyncMock()
    monkeypatch.setattr(search,"_do_search",run)
    old=SimpleNamespace(data=f"caldate:search:{DAY}",message=SimpleNamespace(message_id=100),from_user=callback.from_user,answer=AsyncMock())
    await search.cb_search_calendar_date(old,state)
    run.assert_not_awaited()
    callback.data=f"caldate:search:{DAY}"
    await search.cb_search_calendar_date(callback,state)
    run.assert_not_awaited()
    from bot.handlers import travel
    data=await state.get_data()
    assert await state.get_state()==travel.PartySearchStates.choosing_party.state
    callback.data=f"party:{data['party_nonce']}:go"
    await travel.change_party(callback,state)
    run.assert_awaited_once_with(message,"AER","MOW",DAY,owner_id=42,replace=True,prefer_tutu=True,party={"adults":1,"children":0,"infants":0})


@pytest.mark.asyncio
async def test_route_history_database_order_limit_and_ownership(monkeypatch):
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from database.models import Base
    from database import crud
    engine=create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        monkeypatch.setattr(crud,"async_session_maker",async_sessionmaker(engine,expire_on_commit=False))
        for dest in ("MOW","LED","IST","KZN","UFA","SVX","MOW"):
            await crud.save_air_route_search(42,"AER",dest,DAY,2)
        await crud.save_air_route_search(99,"LED","MOW",DAY,3)
        assert await crud.get_recent_air_routes(42)==[("AER",d) for d in ("MOW","SVX","UFA","KZN","IST")]
        first=await crud.get_search_history(42,limit=5)
        second=await crud.get_search_history(42,limit=5,offset=5)
        assert len(first)==5 and len(second)==2
        assert {e.id for e in first}.isdisjoint(e.id for e in second)
        assert await crud.get_owned_search_entry(99,first[0].id) is None
        assert (await crud.get_owned_search_entry(42,first[0].id)).destination=="MOW"
    finally:
        await engine.dispose()


def test_archive_recent_routes_not_starved_by_duplicate_searches(tmp_path):
    archive=DiscoveryArchive(tmp_path/"many.sqlite3")
    archive.put("older",{"meta":{"kind":"tutu","owner_id":42,"chat_id":42,"origin":"LED","destination":"MOW"},"offers":[]})
    for i in range(110):
        archive.put_fares(f"same{i}",sample(1))
    assert archive.recent_air_routes(42)==[("AER","MOW"),("LED","MOW")]


@pytest.mark.asyncio
async def test_group_search_does_not_fall_back_to_single_fare(monkeypatch):
    from bot.handlers import tutu
    status=SimpleNamespace(edit_text=AsyncMock())
    message=SimpleNamespace(chat=SimpleNamespace(type="private",id=42),from_user=SimpleNamespace(id=42),answer=AsyncMock(return_value=status))
    primary=AsyncMock(return_value=False)
    monkeypatch.setattr(tutu,"_run_tutu_search",primary)
    fallback=AsyncMock()
    monkeypatch.setattr(search.aviasales_api,"search_direct_on_date",fallback)
    await search._do_search(message,"AER","MOW",DAY,prefer_tutu=True,party={"adults":2,"children":1,"infants":0})
    fallback.assert_not_awaited()
    assert primary.call_args.kwargs["compare_url"] is False
    assert "выбранную группу" in status.edit_text.call_args.args[0]

def test_native_aviasales_table_uses_the_same_sorted_page_and_callbacks():
    payload=sample()
    native, keyboard=search._list_card("abcdefghij",payload,mode="d",sort="t",rich=True)
    plain, fallback=search._list_card("abcdefghij",payload,mode="d",sort="t")
    assert keyboard==fallback and "5 вар." in plain
    table=next(b for b in native.model_dump(exclude_none=True)["blocks"] if b["type"]=="table")
    assert table["is_compact"] is True
    assert [row[1]["text"] for row in table["cells"][1:]]==["00:00","02:00","04:00","06:00"]
    second,_=search._list_card("abcdefghij",payload,mode="d",sort="t",page=1,rich=True)
    table2=next(b for b in second.model_dump(exclude_none=True)["blocks"] if b["type"]=="table")
    assert [row[1]["text"] for row in table2["cells"][1:]]==["08:00"]
    assert table["cells"][1][3]["text"]=="2 000 ₽"
