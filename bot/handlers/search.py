import logging
import asyncio
import html
import math
import re
from datetime import date
from secrets import token_urlsafe
from collections import OrderedDict
from aiogram.exceptions import TelegramBadRequest

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext

from bot.states.search import SearchStates
from bot.services.aviasales_api import aviasales_api
from bot.services.city_resolver import city_resolver
from bot.utils.formatters import (
    format_ticket_inline_title,
    format_ticket_message,
    format_price,
    format_transfers,
    format_date_short,
    format_date_full,
)
from bot.keyboards.common_kb import watch_price_button, search_input_keyboard
from bot.services.discovery_archive import discovery_archive
from bot.utils.formatters import format_time
from bot.keyboards.calendar_kb import calendar_keyboard

logger = logging.getLogger(__name__)

router = Router()


@router.message(Command("search"))
async def cmd_search(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(SearchStates.choosing_origin)
    await message.answer(
        "<b>Поиск авиабилетов</b>\n\n"
        "Введите город вылета (название или IATA код):\n"
        "Например: <code>Москва</code> или <code>MOW</code>",
        reply_markup=search_input_keyboard(),
    )


@router.message(SearchStates.choosing_origin)
async def process_origin(message: Message, state: FSMContext):
    origin = city_resolver.resolve(message.text)
    if not origin:
        await message.answer(
            f"Город «{message.text}» не найден.\n"
            "Попробуйте ещё раз или используйте IATA код (MOW, LED, IST...):"
        )
        return

    origin_name = city_resolver.get_city_name(origin)
    await state.update_data(origin=origin, origin_name=origin_name)
    await state.set_state(SearchStates.choosing_destination)

    await message.answer(
        f"Вылет из: <b>{origin_name} ({origin})</b>\n\n"
        "Введите город прибытия:"
    )


@router.message(SearchStates.choosing_destination)
async def process_destination(message: Message, state: FSMContext):
    destination = city_resolver.resolve(message.text)
    if not destination:
        await message.answer(
            f"Город «{message.text}» не найден.\nПопробуйте ещё раз:"
        )
        return

    dest_name = city_resolver.get_city_name(destination)
    await state.update_data(destination=destination, dest_name=dest_name)
    await state.set_state(SearchStates.choosing_date)

    data = await state.get_data()
    await message.answer(
        f"Маршрут: <b>{data['origin_name']} -> {dest_name}</b>\n\n"
        "Выберите дату вылета в календаре. При желании дату можно ввести вручную:",
        reply_markup=calendar_keyboard("search", include_no_date=True),
    )


@router.callback_query(F.data.startswith("caldate:search:"))
async def cb_search_calendar_date(callback: CallbackQuery, state: FSMContext):
    date_str = (callback.data or "").split(":", 2)[2]
    data = await state.get_data()
    origin = data.get("origin")
    destination = data.get("destination")
    if not origin or not destination:
        await callback.answer("Поиск устарел. Начните заново.", show_alert=True)
        return
    await state.clear()
    await callback.message.edit_text(f"Выбрана дата: <b>{format_date_full(date_str)}</b>")
    await callback.answer()
    await _do_search(callback.message, origin, destination, date_str, owner_id=callback.from_user.id)


@router.callback_query(F.data == "search:nodate")
async def cb_search_nodate(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    data = await state.get_data()
    await state.clear()
    await _do_search(callback.message, data["origin"], data["destination"], None, owner_id=callback.from_user.id)


@router.callback_query(F.data == "search:cancel")
async def cb_search_cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("Поиск отменён")
    await callback.message.edit_text("Поиск отменён.")


@router.message(SearchStates.choosing_date)
async def process_date(message: Message, state: FSMContext):
    from bot.utils.parsers import _parse_date
    date_str = _parse_date(message.text.strip())

    if not date_str:
        await message.answer("Не удалось распознать дату. Формат: ДД.ММ (например, 15.03)")
        return

    data = await state.get_data()
    await state.clear()
    await _do_search(message, data["origin"], data["destination"], date_str)



# The result card uses native Telegram callbacks; no HTML widget support is needed.
PAGE_SIZE = 4
_FALLBACK = OrderedDict()
_IATA = re.compile(r"[A-Z]{3}")
_KEY = re.compile(r"[A-Za-z0-9_-]{8,24}")


def _fare(row):
    raw = row.get("price", row.get("value"))
    if isinstance(raw, bool):
        return None
    try:
        n = float(raw)
        return math.ceil(n) if math.isfinite(n) and 0 < n <= 10_000_000 else None
    except (ValueError, TypeError, OverflowError):
        return None


def _stops(row):
    raw = row.get("transfers", row.get("number_of_changes"))
    return raw if type(raw) is int and raw >= 0 else None


def _day(value):
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return None


def _normalize(rows, origin, destination, selected_day=None):
    seen = set()
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        price = _fare(row)
        departure = str(row.get("departure_at") or row.get("depart_date") or "")
        day = _day(departure)
        if price is None or day is None or day < date.today().isoformat() or (selected_day and day != selected_day):
            continue
        if row.get("origin") not in (None, "", origin) or row.get("destination") not in (None, "", destination):
            continue
        if row.get("return_at") or row.get("return_date"):
            continue
        stops = _stops(row)
        # Keep distinct flights at the same time and fare when flight number differs.
        key = (departure[:16], str(row.get("airline") or ""), str(row.get("flight_number") or ""), price, stops)
        if key in seen:
            continue
        seen.add(key)
        result.append({**row, "origin": origin, "destination": destination, "price": price,
            "departure_at": departure, "transfers": stops})
    return result


def _safe(value):
    return html.escape(str(value or "—"))


def _carrier(row):
    code = str(row.get("airline") or "")
    return _safe(city_resolver.get_airline_name(code) if code else "Перевозчик не указан")


def _money(value):
    return f"{value:,}".replace(",", " ") + " ₽"


def _stop_label(row):
    value = _stops(row)
    return ("Без пересадок" if value == 0 else f"{value} пер." if value is not None else "Пересадки неизвестны")


def _btn(text, callback=None, *, url=None, style=None):
    kwargs = {"text": text}
    if url is not None:
        kwargs["url"] = url
    else:
        kwargs["callback_data"] = callback
    if style:
        kwargs["style"] = style
    return InlineKeyboardButton(**kwargs)


def _list_card(key, payload, mode="a", sort="p", page=0):
    meta = payload["meta"]
    tickets = payload["options"]
    visible = [(i, r) for i, r in enumerate(tickets)
        if mode == "a" or (mode == "d" and _stops(r) == 0)
        or (mode == "c" and _stops(r) is not None and _stops(r) > 0)]
    visible.sort(key=lambda pair: ((pair[1]["departure_at"], pair[1]["price"], pair[0])
        if sort == "t" else (pair[1]["price"], pair[1]["departure_at"], pair[0])))
    pages = max(1, (len(visible) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    route = f"{_safe(meta['origin_name'])} → {_safe(meta['target_name'])}"
    day = format_date_full(meta["departure_date"]) if meta.get("departure_date") else "Любая дата"
    lines = [f"✈️ <b>{route}</b>", f"📅 {day} · {len(visible)} вар."]
    if visible:
        lines.append(f"От <b>{_money(min(r['price'] for _, r in visible))}</b> · цены Aviasales")
    lines.append("")
    page_rows = visible[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    for pos, (index, row) in enumerate(page_rows, page * PAGE_SIZE + 1):
        departure = format_time(row["departure_at"]) or "Время неизвестно"
        when = departure if meta.get("departure_date") else f"{format_date_short(row['departure_at'])} · {departure}"
        lines.append(f"<b>{pos}. {_money(row['price'])}</b> · {when}")
        lines.append(f"    {_carrier(row)} · {_stop_label(row)}")
    if not page_rows:
        lines.append("По этому фильтру вариантов нет.")
    else:
        lines.append("\nВыберите номер рейса для подробностей.")
    if meta.get("nearby"):
        parts = [f"{format_date_short(x['day'])}: {_money(x['price'])}" for x in meta["nearby"]]
        lines.append("\nСоседние даты: " + " · ".join(parts))
    lines.append("\n<i>Цена ориентировочная; наличие проверяется у продавца.</i>")
    prefix = f"fare:{key}"
    rows = [[_btn(("✓ " if mode == m else "") + label, f"{prefix}:l:{m}:{sort}:0",
                  style="primary" if mode == m else None)
             for m, label in (("a","Все"),("d","Прямые"),("c","Пересадки"))],
            [_btn(("✓ " if sort == v else "") + label, f"{prefix}:l:{mode}:{v}:0",
                  style="primary" if sort == v else None)
             for v, label in (("p","По цене"),("t","По времени"))]]
    if page_rows:
        rows.append([_btn(str(pos), f"{prefix}:d:{index}:{mode}:{sort}:{page}")
            for pos, (index, _) in enumerate(page_rows, page * PAGE_SIZE + 1)])
    if pages > 1:
        rows.append([_btn("‹", f"{prefix}:l:{mode}:{sort}:{page-1}" if page else f"{prefix}:noop"),
                     _btn(f"{page+1}/{pages}", f"{prefix}:noop"),
                     _btn("›", f"{prefix}:l:{mode}:{sort}:{page+1}" if page+1<pages else f"{prefix}:noop")])
    if meta.get("nearby"):
        rows.append([_btn(format_date_short(x["day"]), f"{prefix}:date:{x['day']}") for x in meta["nearby"]])
    rows.append([_btn("🔄 Новый поиск", "menu:search")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _detail_card(key, payload, index, mode, sort, page):
    row = payload["options"][index]
    meta = payload["meta"]
    origin, destination = meta["origin"], meta["destination"]
    departure = _day(row["departure_at"])
    link = aviasales_api.build_ticket_link(row, origin, destination, departure)
    lines = [f"✈️ <b>{_safe(meta['origin_name'])} → {_safe(meta['target_name'])}</b>",
             f"💳 <b>{_money(row['price'])}</b>",
             "", f"📅 {format_date_full(departure)}",
             f"🛫 Вылет: {format_time(row['departure_at']) or 'не указан'}",
             f"✈️ {_carrier(row)} · {_stop_label(row)}"]
    if row.get("flight_number"):
        lines.append(f"Рейс: {_safe(row['flight_number'])}")
    if row.get("arrival_at"):
        lines.append(f"🛬 Прилёт: {format_date_short(row['arrival_at'])} {format_time(row['arrival_at'])}")
    duration = row.get("duration")
    if type(duration) is int and 0 < duration < 10000:
        lines.append(f"⏱ В пути: {duration//60} ч {duration%60} мин")
    lines.extend(["", "<i>Цена из Aviasales. Проверьте наличие, тариф и багаж перед покупкой.</i>"])
    rows = [[_btn("Проверить и купить", url=link, style="success")],
            [watch_price_button(origin,destination,departure,label="🔔 Следить за ценой"),
             _btn("⭐ Избранное", f"fav:{origin}:{destination}")],
            [_btn("‹ К списку рейсов", f"fare:{key}:l:{mode}:{sort}:{page}")]]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _store_result(key, payload):
    try:
        discovery_archive.put_fares(key, payload)
    except Exception:
        logger.exception("Could not archive flight search")
        _FALLBACK[key] = payload
        while len(_FALLBACK) > 128:
            _FALLBACK.popitem(last=False)


def _load_result(key):
    try:
        return discovery_archive.get(key) or _FALLBACK.get(key)
    except Exception:
        logger.exception("Could not read flight search archive")
        return _FALLBACK.get(key)


async def _do_search(message: Message, origin: str, destination: str, depart_date: str | None,
                     *, owner_id=None, replace=False):
    """One result message, regardless of how many fares were found."""
    owner_id = owner_id or message.from_user.id
    origin_name = city_resolver.get_city_name(origin)
    dest_name = city_resolver.get_city_name(destination)
    header = f"🔎 Ищу билеты {_safe(origin_name)} → {_safe(dest_name)}…"
    if replace:
        status = message
        await status.edit_text(header, reply_markup=None)
    else:
        status = await message.answer(header)
    try:
        nearby = []
        if depart_date:
            direct, all_rows, adjacent = await asyncio.gather(
                aviasales_api.search_direct_on_date(origin,destination,depart_date),
                aviasales_api.search_prices_for_dates(origin=origin,destination=destination,depart_date=depart_date,direct=False,limit=50),
                aviasales_api.get_nearby_cheapest(origin,destination,depart_date,days=1),
                return_exceptions=True)
            rows = (direct if isinstance(direct,list) else []) + (all_rows if isinstance(all_rows,list) else [])
            for day, ticket in (adjacent if isinstance(adjacent,list) else []):
                if _day(day) and day >= date.today().isoformat() and day != depart_date and isinstance(ticket,dict) and _fare(ticket):
                    nearby.append({"day":day,"price":_fare(ticket)})
            nearby = sorted({x["day"]:x for x in nearby}.values(),key=lambda x:x["day"])[:2]
        else:
            rows = await aviasales_api.search_all_options(origin=origin,destination=destination,depart_date=None)
        tickets = _normalize(rows,origin,destination,depart_date)
        key = token_urlsafe(9)
        payload = {"meta":{"kind":"fare","owner_id":owner_id,"chat_id":message.chat.id,
            "origin":origin,"destination":destination,"origin_name":origin_name,"target_name":dest_name,
            "departure_date":depart_date,"nearby":nearby},"options":tickets}
        _store_result(key,payload)
        text, markup = _list_card(key,payload)
        await status.edit_text(text,reply_markup=markup,disable_web_page_preview=True)
    except Exception:
        logger.exception("Flight search failed")
        await status.edit_text("Не удалось получить билеты. Попробуйте снова.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_btn("Новый поиск","menu:search")]]))


@router.callback_query(F.data.startswith("fare:"))
async def fare_card_action(callback: CallbackQuery):
    parts = (callback.data or "").split(":")
    if len(parts)<3 or not _KEY.fullmatch(parts[1]) or not callback.message:
        await callback.answer("Неверная карточка",show_alert=True)
        return
    _,key,action,*args = parts
    payload = _load_result(key)
    meta = (payload or {}).get("meta") or {}
    if (meta.get("kind")!="fare" or meta.get("owner_id")!=callback.from_user.id
            or meta.get("chat_id")!=callback.message.chat.id):
        await callback.answer("Поиск недоступен. Начните новый.",show_alert=True)
        return
    if action=="noop":
        await callback.answer()
        return
    if action=="date" and len(args)==1:
        day=args[0]
        if day not in {x["day"] for x in meta.get("nearby",[])} or day < date.today().isoformat():
            await callback.answer("Дата недоступна",show_alert=True)
            return
        await callback.answer()
        await _do_search(callback.message,meta["origin"],meta["destination"],day,
            owner_id=callback.from_user.id,replace=True)
        return
    try:
        if action=="l" and len(args)==3:
            mode,sort,raw_page=args
            if mode not in ("a","d","c") or sort not in ("p","t") or not raw_page.isdecimal():
                raise ValueError
            text,markup=_list_card(key,payload,mode,sort,int(raw_page))
        elif action=="d" and len(args)==4:
            raw_index,mode,sort,raw_page=args
            if mode not in ("a","d","c") or sort not in ("p","t") or not raw_index.isdecimal() or not raw_page.isdecimal():
                raise ValueError
            index=int(raw_index)
            if not 0<=index<len(payload["options"]):
                raise ValueError
            if _day(payload["options"][index]["departure_at"]) < date.today().isoformat():
                await callback.answer("Дата рейса прошла. Выполните новый поиск.",show_alert=True)
                return
            text,markup=_detail_card(key,payload,index,mode,sort,int(raw_page))
        else:
            raise ValueError
    except (ValueError,TypeError,IndexError,KeyError):
        await callback.answer("Действие недоступно",show_alert=True)
        return
    await callback.answer()
    try:
        await callback.message.edit_text(text,reply_markup=markup,disable_web_page_preview=True)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
