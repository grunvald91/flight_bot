"""Отдельный поиск: самые дешёвые билеты по направлению на ближайший месяц.

Выдача ранжирована от дешёвых к дорогим, листается страницами, а переключатель
«Без пересадок» живёт прямо под выдачей. Состояние выдачи (направление, переключатель, страница)
хранится в callback_data, поэтому кнопки работают и после перезапуска бота. Последний выбор
переключателя запоминается за пользователем (bot/services/search_prefs.py) и общий с «Дешёвые за границу».
"""
import html
import logging
import math
import re
import secrets
from datetime import date, datetime, timedelta

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.keyboards.common_kb import search_input_keyboard, watch_price_button
from bot.services.aviasales_api import aviasales_api
from bot.services.city_resolver import city_resolver
from bot.services.countries import country_label, resolve_country
from bot.services.country_search import search_cheapest_to_country
from bot.services.discovery_archive import discovery_archive
from bot.services.price_calendar import daily_fares, ranked_days
from bot.services.search_prefs import load_direct_only, save_direct_only
from bot.states.search import MonthSearchStates
from bot.utils.formatters import format_date_short, format_price, format_time, format_transfers

logger = logging.getLogger(__name__)

router = Router()

WINDOW_DAYS = 30
PAGE_SIZE = 10  # размер страницы выдачи; все билеты доступны листанием

# Данные кнопок присылает клиент Telegram, поэтому разбираем их строго:
# ровно три латинские буквы и номер страницы из ASCII-цифр (без «²», переводов строк и т. п.)
_IATA_RE = re.compile(r"[A-Z]{3}")
# Направление: IATA-код города (3 буквы) или код страны (2 буквы, поиск по всем её городам)
_TARGET_RE = re.compile(r"[A-Z]{2,3}")
_PAGE_RE = re.compile(r"[0-9]{1,4}")


# ── Вход и выбор направления ──

@router.message(Command("month"))
async def cmd_month(message: Message, state: FSMContext):
    await _start(message, state)


@router.callback_query(F.data == "menu:month")
async def cb_month_start(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await _start(callback.message, state)


async def _start(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(MonthSearchStates.choosing_origin)
    await message.answer(
        "<b>📅 Дешёвые билеты на месяц</b>\n\n"
        "Покажу все билеты по выбранному направлению на ближайший месяц, "
        "начиная с самых дешёвых. Направление можно задать городом или целой страной.\n\n"
        "Введите город вылета (название или IATA-код), например: <code>Сочи</code>",
        reply_markup=search_input_keyboard(),
    )


@router.message(MonthSearchStates.choosing_origin)
async def month_origin(message: Message, state: FSMContext):
    origin = city_resolver.resolve((message.text or "").strip())
    if not origin:
        await message.answer("Город не найден. Введите название или IATA-код ещё раз:")
        return
    await state.update_data(month_origin=origin)
    await state.set_state(MonthSearchStates.choosing_destination)
    await message.answer(
        f"Вылет из: <b>{html.escape(city_resolver.get_city_name(origin))}</b>\n\n"
        "Теперь город или страна прибытия, например: <code>Стамбул</code> или <code>Турция</code>:"
    )


@router.message(MonthSearchStates.choosing_destination)
async def month_destination(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    # Название страны проверяем первым: «Грузия» или «Турция» — это поиск по всем городам страны
    destination = resolve_country(text) or city_resolver.resolve(text)
    if destination and not _TARGET_RE.fullmatch(destination):
        destination = None
    if destination and len(destination) == 2 and resolve_country(text) != destination:
        destination = None  # двухбуквенный код города нельзя путать с кодом страны
    if not destination:
        await message.answer("Не нашёл такой город или страну. Введите название (или IATA-код города) ещё раз:")
        return
    data = await state.get_data()
    origin = data.get("month_origin")
    if not origin:
        await state.clear()
        await message.answer("Поиск устарел. Нажмите кнопку «📅 Дешёвые на месяц» для нового поиска.")
        return
    await state.clear()

    progress = await message.answer("⏳ Ищу самые дешёвые билеты на ближайший месяц...")
    # Переключатель «Без пересадок» стартует с последнего выбора пользователя
    direct_only = await load_direct_only(message.from_user.id)
    # One private snapshot for calendar, cheapest dates and local filter changes.
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    if message.from_user and type(chat_id) is int and message.from_user.id == chat_id:
        try:
            tickets = await _load_tickets(origin, destination, False)
            key = secrets.token_urlsafe(10)
            payload = {
                "options": tickets,
                "meta": {"kind": "month", "owner_id": message.from_user.id,
                         "chat_id": chat_id, "origin": origin, "destination": destination,
                         "origin_name": city_resolver.get_city_name(origin),
                         "target_name": _target_label(destination),
                         "start": date.today().isoformat(), "days": WINDOW_DAYS},
            }
            discovery_archive.put_month(key, payload)
            text, keyboard = _calendar_view(key, payload, direct_only, "cal", 0)
            await progress.edit_text(text, reply_markup=keyboard, disable_web_page_preview=True)
            return
        except Exception:
            logger.exception("Month calendar unavailable; retaining classic results")
    text, keyboard = await _render(origin, destination, direct_only=direct_only, page=0)
    try:
        await progress.edit_text(text, reply_markup=keyboard, disable_web_page_preview=True)
    except TelegramBadRequest:
        await message.answer(text, reply_markup=keyboard, disable_web_page_preview=True)


# ── Выдача: переключатель и страницы ──

def _callback_data(origin: str, destination: str, direct_only: bool, page: int) -> str:
    return f"mo:{origin}:{destination}:{int(direct_only)}:{page}"


def _parse_callback(data: str) -> tuple[str, str, bool, int] | None:
    parts = (data or "").split(":")
    if len(parts) != 5 or parts[0] != "mo":
        return None
    _, origin, destination, direct, page = parts
    if not _IATA_RE.fullmatch(origin) or not _TARGET_RE.fullmatch(destination):
        return None
    if direct not in ("0", "1") or not _PAGE_RE.fullmatch(page):
        return None
    return origin, destination, direct == "1", int(page)


def _parse_toggle(data: str) -> tuple[str, str, bool] | None:
    """mt:ORIGIN:DEST:{0|1} — переключатель «Без пересадок»; значение — новое состояние."""
    parts = (data or "").split(":")
    if len(parts) != 4 or parts[0] != "mt":
        return None
    _, origin, destination, direct = parts
    if not _IATA_RE.fullmatch(origin) or not _TARGET_RE.fullmatch(destination) or direct not in ("0", "1"):
        return None
    return origin, destination, direct == "1"


@router.callback_query(F.data == "mo:noop")
async def cb_month_noop(callback: CallbackQuery):
    await callback.answer()


async def _redraw(
    callback: CallbackQuery, origin: str, destination: str, direct_only: bool, page: int,
    notice: str | None = None,
):
    text, keyboard = await _render(origin, destination, direct_only=direct_only, page=page)
    try:
        await callback.message.edit_text(text, reply_markup=keyboard, disable_web_page_preview=True)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise
    await callback.answer(notice)


@router.callback_query(F.data.startswith("mo:"))
async def cb_month_view(callback: CallbackQuery):
    parsed = _parse_callback(callback.data)
    if not parsed:
        await callback.answer("Кнопка устарела. Нажмите «📅 Дешёвые на месяц»", show_alert=True)
        return
    origin, destination, direct_only, page = parsed
    await _redraw(callback, origin, destination, direct_only, page)


@router.callback_query(F.data.startswith("mt:"))
async def cb_month_toggle(callback: CallbackQuery):
    parsed = _parse_toggle(callback.data)
    if not parsed:
        await callback.answer("Кнопка устарела. Нажмите «📅 Дешёвые на месяц»", show_alert=True)
        return
    origin, destination, direct_only = parsed

    saved = await save_direct_only(callback.from_user, direct_only)
    # Если запомнить не вышло, переключатель всё равно работает в этой выдаче
    await _redraw(
        callback, origin, destination, direct_only, 0,
        notice=None if saved else "Фильтр применён, но запомнить выбор не удалось",
    )


def _is_country(destination: str) -> bool:
    return len(destination) == 2


def _target_label(destination: str) -> str:
    if _is_country(destination):
        return f"{country_label(destination)} (все города)"
    return city_resolver.get_city_name(destination)


async def _load_tickets(origin: str, destination: str, direct_only: bool) -> list[dict]:
    if _is_country(destination):
        return await search_cheapest_to_country(
            origin, destination, days=WINDOW_DAYS, direct_only=direct_only,
        )
    tickets = await aviasales_api.search_cheapest_in_window(origin, destination, days=WINDOW_DAYS)
    if direct_only:
        tickets = [t for t in tickets if t.get("transfers") == 0]
    return tickets


def _line(rank: int, ticket: dict, origin: str, destination: str) -> str:
    # В поиске по стране у каждого билета свой город прибытия
    if _is_country(destination):
        destination = ticket.get("destination") or destination
        city = f"{html.escape(city_resolver.get_city_name(destination))} · "
    else:
        city = ""
    departure = ticket.get("departure_at", "")
    when = format_date_short(departure)
    time = format_time(departure)
    if time:
        when = f"{when}, {time}"

    airline_code = ticket.get("airline", "")
    airline = html.escape(city_resolver.get_airline_name(airline_code)) if airline_code else "—"
    transfers = ticket.get("transfers")
    transfers_text = ("пересадки не указаны" if type(transfers) is not int or transfers < 0
                      else "прямой" if transfers == 0 else format_transfers(transfers))

    link = html.escape(aviasales_api.build_ticket_link(ticket, origin, destination, None), quote=True)
    return (
        f"{rank}. <b>{format_price(ticket['price'])}</b> · {city}{when} · {airline} · {transfers_text}"
        f" — <a href=\"{link}\">проверить на Aviasales</a>"
    )


def _keyboard(origin: str, destination: str, direct_only: bool, page: int, pages: int) -> InlineKeyboardMarkup:
    toggle_text = "✈️ Без пересадок: ВКЛ ✅" if direct_only else "✈️ Без пересадок: ВЫКЛ"
    rows = [[
        InlineKeyboardButton(
            text=toggle_text,
            callback_data=f"mt:{origin}:{destination}:{int(not direct_only)}",
        )
    ]]

    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(
                text="◀️", callback_data=_callback_data(origin, destination, direct_only, page - 1),
            ))
        nav.append(InlineKeyboardButton(text=f"{page + 1} / {pages}", callback_data="mo:noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(
                text="▶️", callback_data=_callback_data(origin, destination, direct_only, page + 1),
            ))
        rows.append(nav)

    if not _is_country(destination):
        rows.append([watch_price_button(origin, destination, label="🔔 Следить за ценой · 30 дней")])
    rows.append([InlineKeyboardButton(text="🔎 Другое направление", callback_data="menu:month")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _render(origin: str, destination: str, direct_only: bool, page: int) -> tuple[str, InlineKeyboardMarkup]:
    tickets = await _load_tickets(origin, destination, direct_only)

    pages = max(1, -(-len(tickets) // PAGE_SIZE))
    page = min(page, pages - 1)

    today = datetime.now().date()
    period = f"{format_date_short(today.isoformat())} — {format_date_short((today + timedelta(days=WINDOW_DAYS - 1)).isoformat())}"
    header = (
        f"<b>📅 Дешёвые на месяц: {html.escape(city_resolver.get_city_name(origin))}"
        f" → {html.escape(_target_label(destination))}</b>\n"
        f"{period} · от дешёвых к дорогим"
    )
    if direct_only:
        header += "\n✈️ Только без пересадок"

    if not tickets:
        body = (
            "Прямых билетов на ближайший месяц не нашёл. Выключите «Без пересадок», чтобы увидеть все варианты."
            if direct_only
            else "На ближайший месяц билетов по этому направлению не нашёл. Попробуйте другое направление."
            if not _is_country(destination)
            else "На ближайший месяц билетов в эту страну не нашёл. Попробуйте другую страну или город."
        )
        return f"{header}\n\n{body}", _keyboard(origin, destination, direct_only, 0, 1)

    start = page * PAGE_SIZE
    lines = [
        _line(start + i + 1, ticket, origin, destination)
        for i, ticket in enumerate(tickets[start:start + PAGE_SIZE])
    ]
    text = f"{header}\nВсего вариантов: {len(tickets)}\n\n" + "\n".join(lines)
    return text, _keyboard(origin, destination, direct_only, page, pages)


# Native calendar: each button is a date, not a separate provider search.
def _calendar_data(payload, direct):
    meta = payload["meta"]
    options = [row for row in payload["options"] if isinstance(row, dict)
               and row.get("origin") in (None, "", meta["origin"])]
    fares = daily_fares(options, date.fromisoformat(meta["start"]), meta["days"],
                        direct_only=direct)
    return {day: {city: price for city, price in cities.items()
                  if (_is_country(meta["destination"]) and city_resolver.get_country_code(city) == meta["destination"])
                  or city == meta["destination"]}
            for day, cities in fares.items() if day >= date.today()}


def _calendar_view(key, payload, direct, mode, page):
    meta = payload["meta"]
    fares = _calendar_data(payload, direct)
    days = list(fares) if mode == "cal" else ranked_days(fares)
    size = 15 if mode == "cal" else 10
    pages = max(1, (len(days) + size - 1) // size)
    page = max(0, min(page, pages - 1))
    prefix = f"mc:{key}:{int(direct)}"
    best = ranked_days(fares)
    header = (f"<b>📅 {html.escape(meta['origin_name'])} → {html.escape(meta['target_name'])}</b>\n"
              "Цены ориентировочные, за одного взрослого.\n"
              "— нет данных о цене, не означает отсутствие рейсов.")
    if best:
        day = best[0]
        header += f"\n\n<b>От {format_price(math.ceil(min(fares[day].values())))} · {day:%d.%m}</b>"
    else:
        header += "\n\nНет найденных цен для этого фильтра."
    buttons = []
    for day in days[page*size:(page+1)*size]:
        cities = fares[day]
        price = format_price(math.ceil(min(cities.values()))) if cities else "—"
        action = f"{prefix}:day:{day.isoformat()}" if cities or not _is_country(meta["destination"]) else "mo:noop"
        buttons.append(InlineKeyboardButton(text=f"{day:%d.%m} · {price}", callback_data=action))
    width = 3 if mode == "cal" else 1
    rows = [buttons[i:i+width] for i in range(0, len(buttons), width)]
    nav = []
    if page:
        nav.append(InlineKeyboardButton(text="◀", callback_data=f"{prefix}:{mode}:{page-1}"))
    nav.append(InlineKeyboardButton(text=f"{page+1}/{pages}", callback_data="mo:noop"))
    if page+1 < pages:
        nav.append(InlineKeyboardButton(text="▶", callback_data=f"{prefix}:{mode}:{page+1}"))
    rows.append(nav)
    rows.append([
        InlineKeyboardButton(text="По цене" if mode == "cal" else "Календарь",
                             callback_data=f"{prefix}:{'rank' if mode == 'cal' else 'cal'}:0"),
        InlineKeyboardButton(text="Прямые ✓" if direct else "Без пересадок",
                             callback_data=f"{prefix}:toggle:{mode}"),
    ])
    if not _is_country(meta["destination"]):
        rows.append([watch_price_button(meta["origin"], meta["destination"], label="🔔 Следить за ценой · 30 дней")])
    rows.append([InlineKeyboardButton(text="Другое направление", callback_data="menu:month")])
    return header, InlineKeyboardMarkup(inline_keyboard=rows)


def _calendar_cities(key, direct, day, cities, page):
    codes = sorted(cities, key=lambda city: (cities[city], city))
    size = 8
    pages = max(1, (len(codes) + size - 1) // size)
    page = max(0, min(page, pages-1))
    prefix = f"mc:{key}:{int(direct)}"
    rows = [[InlineKeyboardButton(text=f"{city_resolver.get_city_name(city)} · {format_price(math.ceil(cities[city]))}",
                                 callback_data=f"{prefix}:city:{day.isoformat()}:{city}")]
            for city in codes[page*size:(page+1)*size]]
    nav = []
    if page:
        nav.append(InlineKeyboardButton(text="◀", callback_data=f"{prefix}:cities:{day.isoformat()}:{page-1}"))
    if page+1 < pages:
        nav.append(InlineKeyboardButton(text="▶", callback_data=f"{prefix}:cities:{day.isoformat()}:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="‹ Календарь", callback_data=f"{prefix}:cal:0")])
    return (f"<b>{day:%d.%m.%Y} · Выберите город</b>\nПредварительные цены за одного взрослого.",
            InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("mc:"))
async def cb_month_calendar(callback: CallbackQuery, state: FSMContext):
    parts = (callback.data or "").split(":")
    if len(parts) not in (5, 6) or not re.fullmatch(r"[A-Za-z0-9_-]{8,24}", parts[1]) or parts[2] not in ("0", "1"):
        await callback.answer("Кнопка устарела.", show_alert=True)
        return
    _, key, raw_direct, action, arg, *extra = parts
    message = callback.message
    payload = discovery_archive.get(key)
    meta = (payload or {}).get("meta") or {}
    if (not message or message.chat.type != "private" or meta.get("kind") != "month"
            or callback.from_user.id != meta.get("owner_id") or message.chat.id != meta.get("chat_id")):
        await callback.answer("Поиск недоступен. Начните новый.", show_alert=True)
        return
    markup = getattr(message, "reply_markup", None)
    if not markup or not any(b.callback_data == callback.data for row in markup.inline_keyboard for b in row):
        await callback.answer("Карточка уже изменилась.", show_alert=True)
        return
    direct = raw_direct == "1"
    try:
        if action in ("cal", "rank") and not extra and _PAGE_RE.fullmatch(arg):
            text, keyboard = _calendar_view(key, payload, direct, action, int(arg))
        elif action == "toggle" and not extra and arg in ("cal", "rank"):
            direct = not direct
            text, keyboard = _calendar_view(key, payload, direct, arg, 0)
            await save_direct_only(callback.from_user, direct)
        elif action in ("day", "city", "cities"):
            day = date.fromisoformat(arg)
            fares = _calendar_data(payload, direct)
            if day not in fares:
                raise ValueError("Invalid day")
            cities = fares[day]
            if action == "cities" and len(extra) == 1 and _PAGE_RE.fullmatch(extra[0]) and _is_country(meta["destination"]):
                text, keyboard = _calendar_cities(key, direct, day, cities, int(extra[0]))
            elif action == "day" and not extra and _is_country(meta["destination"]) and cities:
                text, keyboard = _calendar_cities(key, direct, day, cities, 0)
            elif ((action == "day" and not extra and not _is_country(meta["destination"]))
                  or (action == "city" and len(extra) == 1 and extra[0] in cities and _is_country(meta["destination"]))):
                city = extra[0] if action == "city" else meta["destination"]
                from bot.handlers.travel import start_party_search
                await callback.answer()
                await state.clear()
                await start_party_search(message, state, "avia", meta["origin"], city, day.isoformat(),
                                         callback.from_user.id, edit=True)
                return
            else:
                raise ValueError("Invalid city selection")
        else:
            raise ValueError("Invalid calendar action")
    except (ValueError, KeyError, TypeError):
        await callback.answer("Дата или направление недоступны.", show_alert=True)
        return
    await callback.answer()
    try:
        await message.edit_text(text, reply_markup=keyboard, disable_web_page_preview=True)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise
