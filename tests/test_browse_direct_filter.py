import re
from types import SimpleNamespace

import pytest

from bot.handlers import browse
from bot.services.fast_browse import IndicativeResults, visible_options


def _option(index, transfers, price=None):
    return {
        "origin": "MOW",
        "destination": f"D{index:02d}",
        "city": f"Город{index}",
        "country": "Страна",
        "country_code": "TR",
        "price": price if price is not None else 5000 + index,
        "transfers": transfers,
        "departure_at": "2026-10-03T10:00:00+03:00",
    }


def _payload(options, owner_id=42):
    return {
        "options": options,
        "meta": {"kind": "browse", "owner_id": owner_id, "chat_id": owner_id,
                 "origin": "MOW", "departure_date": "2026-10-03", "unresolved": 0},
    }


def _mixed(count=6):
    """Чётные варианты прямые, нечётные с пересадкой."""
    return [_option(i, 0 if i % 2 == 0 else 1) for i in range(count)]


def _buttons(keyboard):
    return [button for row in keyboard.inline_keyboard for button in row]


def _callbacks(keyboard):
    return [b.callback_data for b in _buttons(keyboard) if b.callback_data]


def _ranks(text):
    return [int(m.group(1)) for line in text.splitlines() if (m := re.match(r"^<b>(\d+)\.</b>", line))]


# ── Отбор вариантов ──

def test_visible_options_without_filter_keeps_everything():
    options = _mixed()

    assert [i for i, _ in visible_options(options, False)] == [0, 1, 2, 3, 4, 5]


def test_visible_options_direct_only_keeps_original_indexes():
    options = _mixed()

    assert [i for i, _ in visible_options(options, True)] == [0, 2, 4]


def test_unknown_transfers_are_not_counted_as_direct():
    options = [_option(0, None), _option(1, 0)]

    assert [i for i, _ in visible_options(options, True)] == [1]


# ── Текст и кнопки списка ──

def test_list_without_filter_is_unchanged_and_toggle_is_off():
    payload = _payload(_mixed())

    text = browse._format_page(payload, 0)
    keyboard = browse._page_keyboard("abc", payload, 0)

    assert _ranks(text) == [1, 2, 3, 4, 5, 6]
    assert "Только без пересадок" not in text
    toggle = _buttons(keyboard)[0]
    assert toggle.style is None and toggle.callback_data == "brdirect:abc:1"


def test_list_with_filter_shows_only_direct_and_renumbers():
    payload = _payload(_mixed())

    text = browse._format_page(payload, 0, True)

    assert _ranks(text) == [1, 2, 3]
    assert "Только без пересадок" in text
    assert "Вариантов: <b>3</b> из 6" in text
    assert "Город1" not in text and "Город0" in text and "Город2" in text


def test_filtered_buttons_point_to_the_original_destinations():
    payload = _payload(_mixed())

    keyboard = browse._page_keyboard("abc", payload, 0, True)

    callbacks = _callbacks(keyboard)
    assert [c for c in callbacks if c.startswith("brsel:")] == ["brsel:abc:0:1", "brsel:abc:2:1", "brsel:abc:4:1"]
    labels = [b.text for b in _buttons(keyboard) if (b.callback_data or "").startswith("brsel:")]
    assert labels == ["1", "2", "3"]
    toggle = _buttons(keyboard)[0]
    assert toggle.style == "primary" and toggle.callback_data == "brdirect:abc:0"


def test_filter_with_no_direct_options_explains_and_keeps_toggle():
    payload = _payload([_option(0, 1), _option(1, 2)])

    text = browse._format_page(payload, 0, True)
    keyboard = browse._page_keyboard("abc", payload, 0, True)

    assert "Прямые цены не найдены" in text and "Выключите" in text
    assert "Прямых рейсов нет" not in text
    assert _ranks(text) == []
    assert _buttons(keyboard)[0].callback_data == "brdirect:abc:0"
    assert not [c for c in _callbacks(keyboard) if c.startswith("brsel:")]


def test_paging_is_computed_over_the_filtered_list():
    # 30 прямых и 30 с пересадкой вперемешку: в фильтре 30 вариантов, 3 страницы
    options = [_option(i, 0 if i % 2 == 0 else 1) for i in range(60)]
    payload = _payload(options)

    first = browse._page_keyboard("abc", payload, 0, True)
    last = browse._page_keyboard("abc", payload, 2, True)

    assert "brpage:abc:1:1" in _callbacks(first) and not any(c.startswith("brpage:abc:-") for c in _callbacks(first))
    assert "brpage:abc:1:1" in _callbacks(last) and "brpage:abc:3:1" not in _callbacks(last)
    assert any(b.text == "3/3" for b in _buttons(last))
    assert _ranks(browse._format_page(payload, 2, True)) == list(range(21, 31))


def test_back_to_list_returns_to_the_page_where_the_option_is():
    options = [_option(i, 0 if i % 2 == 0 else 1) for i in range(60)]

    assert browse._back_page(options, 24, False) == 2   # 24-й в полном списке
    assert browse._back_page(options, 24, True) == 1    # 13-й среди прямых
    assert browse._back_page(options, 25, True) == 0    # с пересадкой, в фильтре его нет


def test_selected_card_keeps_the_old_back_button_by_default():
    keyboard = browse._selected_keyboard("abc", 24, _option(24, 0), "2026-10-03")

    assert "brpage:abc:2" in _callbacks(keyboard)


# ── Обработчики ──

class _FakeArchive:
    def __init__(self, payload=None):
        self.payload = payload
        self.saved = {}

    def get(self, key):
        return self.payload

    def put_browse(self, key, payload):
        self.saved[key] = payload


class _FakeMessage:
    def __init__(self):
        self.chat = SimpleNamespace(id=42)
        self.edits = []
        self.answers = []

    async def edit_text(self, text, **kwargs):
        self.edits.append((text, kwargs))

    async def answer(self, text, **kwargs):
        self.answers.append((text, kwargs))
        return self


class _FakeCallback:
    def __init__(self, data, user_id=42):
        self.data = data
        self.from_user = SimpleNamespace(id=user_id, username="u", first_name="U")
        self.message = _FakeMessage()
        self.alerts = []
        self.notices = []

    async def answer(self, text=None, show_alert=False):
        if show_alert:
            self.alerts.append(text)
        elif text:
            self.notices.append(text)


@pytest.fixture
def prefs(monkeypatch):
    store = SimpleNamespace(data={}, fail=False)

    async def load(user_id):
        return store.data.get(user_id, False)

    async def save(user, value):
        if store.fail:
            return False
        store.data[user.id] = value
        return True

    monkeypatch.setattr(browse, "load_direct_only", load)
    monkeypatch.setattr(browse, "save_direct_only", save)
    return store


def _use_archive(monkeypatch, options, owner_id=42):
    archive = _FakeArchive(_payload(options, owner_id))
    monkeypatch.setattr(browse, "discovery_archive", archive)
    return archive


@pytest.mark.asyncio
async def test_toggle_saves_the_choice_and_redraws_the_same_list(monkeypatch, prefs):
    _use_archive(monkeypatch, _mixed())
    callback = _FakeCallback("brdirect:abc:1")

    await browse.browse_direct_toggle(callback)

    assert prefs.data[42] is True
    text, kwargs = callback.message.edits[0]
    assert _ranks(text) == [1, 2, 3]
    assert _buttons(kwargs["reply_markup"])[0].callback_data == "brdirect:abc:0"
    assert callback.notices == []


@pytest.mark.asyncio
async def test_toggle_off_restores_the_full_list(monkeypatch, prefs):
    _use_archive(monkeypatch, _mixed())
    prefs.data[42] = True

    callback = _FakeCallback("brdirect:abc:0")
    await browse.browse_direct_toggle(callback)

    assert prefs.data[42] is False
    assert _ranks(callback.message.edits[0][0]) == [1, 2, 3, 4, 5, 6]


@pytest.mark.asyncio
async def test_toggle_works_even_if_the_choice_cannot_be_saved(monkeypatch, prefs):
    _use_archive(monkeypatch, _mixed())
    prefs.fail = True
    callback = _FakeCallback("brdirect:abc:1")

    await browse.browse_direct_toggle(callback)

    assert _ranks(callback.message.edits[0][0]) == [1, 2, 3]
    assert callback.notices and "запомнить" in callback.notices[0]


@pytest.mark.asyncio
async def test_toggle_is_only_for_the_owner_of_the_search(monkeypatch, prefs):
    _use_archive(monkeypatch, _mixed(), owner_id=42)
    stranger = _FakeCallback("brdirect:abc:1", user_id=99)
    stranger.message.chat = SimpleNamespace(id=555)

    await browse.browse_direct_toggle(stranger)

    assert stranger.alerts and prefs.data == {} and stranger.message.edits == []


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["brdirect:abc", "brdirect:abc:2", "brdirect:abc:x"])
async def test_broken_toggle_button_is_rejected(monkeypatch, prefs, data):
    _use_archive(monkeypatch, _mixed())
    callback = _FakeCallback(data)

    await browse.browse_direct_toggle(callback)

    assert callback.alerts and prefs.data == {} and callback.message.edits == []


@pytest.mark.asyncio
async def test_expired_search_is_reported(monkeypatch, prefs):
    monkeypatch.setattr(browse, "discovery_archive", _FakeArchive(None))
    callback = _FakeCallback("brdirect:abc:1")

    await browse.browse_direct_toggle(callback)

    assert callback.alerts and prefs.data == {}


@pytest.mark.asyncio
async def test_paging_follows_the_saved_choice(monkeypatch, prefs):
    options = [_option(i, 0 if i % 2 == 0 else 1) for i in range(60)]
    _use_archive(monkeypatch, options)
    prefs.data[42] = True

    callback = _FakeCallback("brpage:abc:1")  # кнопка из старого сообщения, без флага
    await browse.browse_page(callback)

    assert _ranks(callback.message.edits[0][0]) == list(range(11, 21))


@pytest.mark.asyncio
async def test_paging_past_the_end_of_the_filtered_list_is_rejected(monkeypatch, prefs):
    options = [_option(i, 0 if i % 2 == 0 else 1) for i in range(60)]
    _use_archive(monkeypatch, options)
    prefs.data[42] = True

    callback = _FakeCallback("brpage:abc:3:1")  # в фильтре страниц только 3 (0..2)
    await browse.browse_page(callback)

    assert callback.alerts and callback.message.edits == []


@pytest.mark.asyncio
async def test_card_back_button_follows_the_filter(monkeypatch, prefs):
    options = [_option(i, 0 if i % 2 == 0 else 1) for i in range(60)]
    _use_archive(monkeypatch, options)
    prefs.data[42] = True

    callback = _FakeCallback("brsel:abc:24:1")
    await browse.browse_select(callback)

    text, kwargs = callback.message.edits[0]
    assert "brpage:abc:1:1" in _callbacks(kwargs["reply_markup"])
    assert "Направление 13 из 30" in text  # номер как в отфильтрованном списке


@pytest.mark.asyncio
async def test_new_search_starts_with_the_saved_choice(monkeypatch, prefs):
    archive = _FakeArchive()
    monkeypatch.setattr(browse, "discovery_archive", archive)

    async def fake_load(origin, departure_date):
        return IndicativeResults(_mixed(), source_rows=6, unresolved=0)

    monkeypatch.setattr(browse, "load_indicative_destinations", fake_load)
    prefs.data[42] = True
    message = _FakeMessage()

    await browse._run_browse(message, "MOW", "2026-10-03", owner_id=42)

    text, kwargs = message.edits[0]
    assert _ranks(text) == [1, 2, 3]
    assert _buttons(kwargs["reply_markup"])[0].callback_data == "brdirect:" + next(iter(archive.saved)) + ":0"
    # В архив уходит полный список: фильтр только скрывает варианты, не удаляет их
    assert len(next(iter(archive.saved.values()))["options"]) == 6


# ── Состояние фильтра живёт в кнопке ──

@pytest.mark.asyncio
async def test_page_button_uses_its_own_filter_not_the_saved_choice(monkeypatch, prefs):
    """Фильтр переключили в другом поиске, а старый список листают: страницы не должны «съезжать»."""
    options = [_option(i, 0 if i % 2 == 0 else 1) for i in range(60)]
    _use_archive(monkeypatch, options)
    prefs.data[42] = True  # сохранённый выбор уже другой

    callback = _FakeCallback("brpage:abc:4:0")  # кнопка из списка без фильтра (страниц 6)
    await browse.browse_page(callback)

    assert callback.alerts == []
    assert _ranks(callback.message.edits[0][0]) == list(range(41, 51))


@pytest.mark.asyncio
async def test_card_opened_from_full_list_returns_to_full_list(monkeypatch, prefs):
    options = [_option(i, 0 if i % 2 == 0 else 1) for i in range(60)]
    _use_archive(monkeypatch, options)
    prefs.data[42] = True

    callback = _FakeCallback("brsel:abc:25:0")
    await browse.browse_select(callback)

    text, kwargs = callback.message.edits[0]
    assert "brpage:abc:2:0" in _callbacks(kwargs["reply_markup"])
    assert "Направление 26 из 60" in text


@pytest.mark.asyncio
async def test_old_card_buttons_without_flag_still_work(monkeypatch, prefs):
    _use_archive(monkeypatch, _mixed())

    callback = _FakeCallback("brsel:abc:3")
    await browse.browse_select(callback)

    assert callback.alerts == [] and callback.message.edits


@pytest.mark.parametrize(
    "data, prefix, expected",
    [
        ("brpage:abc:2:1", "brpage", ("abc", 2, True)),
        ("brpage:abc:2:0", "brpage", ("abc", 2, False)),
        ("brpage:abc:2", "brpage", ("abc", 2, None)),
        ("brsel:k_-9:15", "brsel", ("k_-9", 15, None)),
        ("brpage:abc:-1", "brpage", None),
        ("brpage:abc:²", "brpage", None),
        ("brpage:abc:2:7", "brpage", None),
        ("brpage:abc:2\n", "brpage", None),
        ("brpage:a:b:2", "brpage", None),
        ("brsel:abc:2:1", "brpage", None),
        ("", "brpage", None),
    ],
)
def test_parse_button(data, prefix, expected):
    assert browse._parse_button(data, prefix) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["brpage:abc:x", "brpage:abc:²", "brsel:abc:-1", "brtutu:abc:1:5"])
async def test_forged_list_buttons_are_rejected(monkeypatch, prefs, data):
    _use_archive(monkeypatch, _mixed())
    callback = _FakeCallback(data)

    handler = {"brpage": browse.browse_page, "brsel": browse.browse_select, "brtutu": browse.browse_tutu}[data.split(":")[0]]
    await handler(callback)

    assert callback.alerts and callback.message.edits == []

def test_compact_destination_table_and_buttons():
    payload=_payload(_mixed(30))
    keyboard=browse._page_keyboard("abc",payload,0,False)
    assert len(keyboard.inline_keyboard)==4
    assert [len(row) for row in keyboard.inline_keyboard]==[1,5,5,3]
    assert not any(c.startswith("entry:") for c in _callbacks(keyboard))
    assert keyboard.inline_keyboard[-1][0].disabled is not None
    rich=browse._rich_page(payload,0,False).model_dump(exclude_none=True)
    table=rich["blocks"][2]
    assert table["type"]=="table" and table["is_compact"]
    assert len(table["cells"])==11
    assert table["cells"][1][0]["text"]=="1"
    assert table["cells"][1][1]["text"]=="Город0 · Страна"
    direct=browse._rich_page(payload,0,True).model_dump(exclude_none=True)
    assert len(direct["blocks"][2]["cells"][0])==3
    details=browse._selected_keyboard("abc",0,payload["options"][0],"2026-10-03")
    assert "entry:TR" in _callbacks(details)
    assert len(details.inline_keyboard)==3


@pytest.mark.asyncio
async def test_old_html_environment_never_exposes_widget_warning(monkeypatch,prefs):
    archive=_FakeArchive()
    monkeypatch.setattr(browse,"discovery_archive",archive)
    monkeypatch.setattr(browse,"widget_enabled",lambda:True)
    async def load(origin,departure_date):
        return IndicativeResults(_mixed(),6,0)
    monkeypatch.setattr(browse,"load_indicative_destinations",load)
    message=_FakeMessage()
    await browse._run_browse(message,"MOW","2026-10-03",owner_id=42)
    assert "HTML" not in message.edits[0][0]
    assert "/widgettest" not in message.edits[0][0]

@pytest.mark.asyncio
async def test_calendar_filter_overrides_saved_choice(monkeypatch,prefs):
    archive=_FakeArchive()
    monkeypatch.setattr(browse,"discovery_archive",archive)
    async def load(origin,departure_date):
        return IndicativeResults(_mixed(),6,0)
    monkeypatch.setattr(browse,"load_indicative_destinations",load)
    prefs.data[42]=False
    message=_FakeMessage()
    await browse._run_browse(message,"MOW","2026-10-03",owner_id=42,direct_only=True)
    assert _ranks(message.edits[0][0])==[1,2,3]
    assert prefs.data[42] is False

@pytest.mark.asyncio
async def test_selected_direct_destination_preserves_filter_in_tutu(monkeypatch,prefs):
    from unittest.mock import AsyncMock
    _use_archive(monkeypatch,_mixed())
    cb=_FakeCallback("brtutu:abc:0:1")
    run=AsyncMock()
    monkeypatch.setattr(browse,"_run_tutu_search",run)
    await browse.browse_tutu(cb)
    assert run.await_args.kwargs["direct_only"] is True
    kb=browse._selected_keyboard("abc",0,_mixed()[0],"2026-10-03",direct_only=True)
    assert "brtutu:abc:0:1" in _callbacks(kb)
    run.reset_mock()
    await browse.browse_tutu(_FakeCallback("brtutu:abc:1:1"))
    run.assert_not_awaited()
