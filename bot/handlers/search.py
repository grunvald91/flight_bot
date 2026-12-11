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
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, DisabledButton, InputRichMessage
from aiogram.fsm.context import FSMContext

from bot.states.search import SearchStates
from bot.services.aviasales_api import aviasales_api
from bot.services.city_resolver import city_resolver
from bot.utils.formatters import format_date_short, format_date_full, format_time
from bot.keyboards.common_kb import watch_price_button, search_input_keyboard
from bot.services.discovery_archive import discovery_archive
from bot.keyboards.calendar_kb import calendar_keyboard
from database.crud import get_recent_air_routes, save_air_route_search

logger = logging.getLogger(__name__)

router = Router()


RECENT_ROUTE_LIMIT = 5


async def _recent_routes(owner_id: int) -> list[tuple[str, str]]:
    routes = []
    try:
        routes.extend(await get_recent_air_routes(owner_id, limit=RECENT_ROUTE_LIMIT * 3))
    except Exception:
        logger.warning("Could not read recent routes; details suppressed")
    def distinct(items):
        unique = []
        for origin, destination in items:
            if not all(isinstance(code, str) and _IATA.fullmatch(code) for code in (origin, destination)) or origin == destination:
                continue
            if (origin, destination) not in unique:
                unique.append((origin, destination))
            if len(unique) >= RECENT_ROUTE_LIMIT:
                break
        return unique
    unique = distinct(routes)
    if len(unique) < RECENT_ROUTE_LIMIT:
        try:
            archived = await asyncio.to_thread(discovery_archive.recent_air_routes, owner_id, RECENT_ROUTE_LIMIT)
            unique = distinct(unique + archived)
        except Exception:
            logger.warning("Could not read archived routes; details suppressed")
    return unique


def _origin_prompt() -> str:
    return ("<b>Поиск авиабилетов</b>\n\n"
            "Введите город вылета (название или IATA код):\n"
            "Например: <code>Москва</code> или <code>MOW</code>")


@router.message(Command("search"))
async def cmd_search(message: Message, state: FSMContext, *, owner_id: int | None = None):
    await state.clear()
    await state.set_state(SearchStates.choosing_origin)
    owner = owner_id if owner_id is not None else getattr(message.from_user, "id", None)
    if getattr(message.chat, "type", None) == "private" and owner == message.chat.id:
        routes = await _recent_routes(owner)
        if routes:
            nonce = token_urlsafe(8)
            await state.update_data(recent_picker=nonce, recent_owner=owner,
                                    recent_routes=[list(route) for route in routes])
            rows = [[InlineKeyboardButton(
                text=f"{city_resolver.get_city_name(origin)} ({origin}) → {city_resolver.get_city_name(destination)} ({destination})",
                callback_data=f"recentroute:{nonce}:{index}")]
                for index, (origin, destination) in enumerate(routes)]
            rows.append([InlineKeyboardButton(text="➕ Новый маршрут", callback_data=f"recentroute:{nonce}:new")])
            await message.answer("<b>Поиск авиабилетов</b>\n\nВыберите недавний маршрут или введите новый город вылета.\n\n<i>Остальные поиски — в «☰ Ещё» → «📜 История». Там можно повторить поиск.</i>",
                                 reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
            return
    await message.answer(_origin_prompt(), reply_markup=search_input_keyboard())


@router.callback_query(F.data.startswith("recentroute:"))
async def cb_recent_route(callback: CallbackQuery, state: FSMContext):
    parts = (callback.data or "").split(":")
    data = await state.get_data()
    if (len(parts) != 3 or await state.get_state() != SearchStates.choosing_origin.state
            or not data.get("recent_picker") or parts[1] != data["recent_picker"]
            or not callback.message or callback.message.chat.type != "private"
            or callback.message.chat.id != callback.from_user.id
            or data.get("recent_owner") != callback.from_user.id):
        await callback.answer("Этот выбор маршрута устарел. Начните новый поиск.", show_alert=True)
        return
    if parts[2] == "new":
        await state.update_data(recent_picker=None, recent_routes=[], recent_owner=None)
        await callback.answer()
        await callback.message.edit_text(_origin_prompt(), reply_markup=None)
        return
    routes = data.get("recent_routes") or []
    if not parts[2].isascii() or not parts[2].isdigit() or len(parts[2]) > 2 or int(parts[2]) >= len(routes):
        await callback.answer("Маршрут недоступен. Начните новый поиск.", show_alert=True)
        return
    origin, destination = routes[int(parts[2])]
    if not _IATA.fullmatch(origin) or not _IATA.fullmatch(destination) or origin == destination:
        await callback.answer("Маршрут недоступен. Начните новый поиск.", show_alert=True)
        return
    await callback.answer()
    await open_route_calendar(callback.message, state, origin, destination)


async def open_route_calendar(message: Message, state: FSMContext, origin: str, destination: str, *, direct_only=False, source="search"):
    """Start a new dated search for a known directed route, editing the existing card."""
    origin_name = city_resolver.get_city_name(origin)
    dest_name = city_resolver.get_city_name(destination)
    await state.update_data(origin=origin, origin_name=origin_name, destination=destination,
                            dest_name=dest_name, recent_picker=None, recent_routes=[], recent_owner=None,
                            from_recent_route=True, search_calendar_id=getattr(message, "message_id", None),
                            search_direct_only=bool(direct_only), search_source=source)
    await state.set_state(SearchStates.choosing_date)
    await message.edit_text(
        f"Маршрут: <b>{html.escape(origin_name)} ({origin}) → {html.escape(dest_name)} ({destination})</b>\n\n"
        "Выберите дату вылета в календаре или введите её вручную:",
        reply_markup=calendar_keyboard("search", include_no_date=source!="alert"),
    )


@router.message(SearchStates.choosing_origin, F.text)
async def process_origin(message: Message, state: FSMContext):
    origin = city_resolver.resolve(message.text)
    if not origin or not _IATA.fullmatch(origin):
        await message.answer(
            f"Город «{html.escape(message.text)}» не найден.\n"
            "Попробуйте ещё раз или используйте IATA код (MOW, LED, IST...):"
        )
        return

    origin_name = city_resolver.get_city_name(origin)
    await state.update_data(origin=origin, origin_name=origin_name, recent_picker=None,
                            recent_routes=[], recent_owner=None, from_recent_route=False)
    await state.set_state(SearchStates.choosing_destination)

    await message.answer(
        f"Вылет из: <b>{origin_name} ({origin})</b>\n\n"
        "Введите город прибытия:"
    )


@router.message(SearchStates.choosing_destination, F.text)
async def process_destination(message: Message, state: FSMContext):
    destination = city_resolver.resolve(message.text)
    if not destination or not _IATA.fullmatch(destination):
        await message.answer(
            f"Город «{html.escape(message.text)}» не найден.\nПопробуйте ещё раз:"
        )
        return

    data = await state.get_data()
    if destination == data.get("origin"):
        await message.answer("Город назначения должен отличаться от города отправления.")
        return
    dest_name = city_resolver.get_city_name(destination)
    await state.update_data(destination=destination, dest_name=dest_name)
    await state.set_state(SearchStates.choosing_date)

    data = await state.get_data()
    calendar_message = await message.answer(
        f"Маршрут: <b>{html.escape(data['origin_name'])} → {html.escape(dest_name)}</b>\n\n"
        "Выберите дату вылета в календаре. При желании дату можно ввести вручную:",
        reply_markup=calendar_keyboard("search", include_no_date=True),
    )
    await state.update_data(search_calendar_id=getattr(calendar_message, "message_id", None))


@router.callback_query(F.data.startswith("caldate:search:"))
async def cb_search_calendar_date(callback: CallbackQuery, state: FSMContext):
    date_str = (callback.data or "").split(":", 2)[2]
    data = await state.get_data()
    origin = data.get("origin")
    destination = data.get("destination")
    if (data.get("search_calendar_id") is not None and
            data["search_calendar_id"] != getattr(callback.message, "message_id", None)):
        await callback.answer("Этот календарь устарел. Используйте последний шаг поиска.", show_alert=True)
        return
    if not origin or not destination:
        await callback.answer("Поиск устарел. Начните заново.", show_alert=True)
        return
    if _day(date_str) != date_str or date_str < date.today().isoformat():
        await callback.answer("Выберите действительную будущую дату.", show_alert=True)
        return
    await callback.answer()
    if getattr(getattr(callback.message,"chat",None),"type",None)=="private" and callback.message.chat.id==callback.from_user.id:
        from bot.handlers.travel import start_party_search
        await start_party_search(callback.message,state,"avia",origin,destination,date_str,callback.from_user.id,edit=True,
            **({"source":"alert","direct_only":bool(data.get("search_direct_only"))} if data.get("search_source")=="alert" else {}))
        return
    await state.clear()
    await _do_search(callback.message, origin, destination, date_str, owner_id=callback.from_user.id, replace=True, prefer_tutu=True)


@router.callback_query(F.data == "search:nodate")
async def cb_search_nodate(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if (data.get("search_calendar_id") is not None and
            data["search_calendar_id"] != getattr(callback.message, "message_id", None)):
        await callback.answer("Этот календарь устарел. Используйте последний шаг поиска.", show_alert=True)
        return
    if not data.get("origin") or not data.get("destination") or data.get("search_source")=="alert":
        await callback.answer("Выберите дату в календаре.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    await _do_search(callback.message, data["origin"], data["destination"], None, owner_id=callback.from_user.id, replace=True)


@router.callback_query(F.data == "search:cancel")
async def cb_search_cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("Поиск отменён")
    await callback.message.edit_text("Поиск отменён.")


@router.message(SearchStates.choosing_date, F.text)
async def process_date(message: Message, state: FSMContext):
    from bot.utils.parsers import _parse_date
    date_str = _parse_date(message.text.strip())

    if not date_str or _day(date_str) != date_str or date_str < date.today().isoformat():
        await message.answer("Введите действительную дату не раньше сегодняшней, например 15.03.")
        return

    data = await state.get_data()
    if getattr(message.chat,"type",None)=="private" and message.chat.id==message.from_user.id:
        from bot.handlers.travel import start_party_search
        await start_party_search(message,state,"avia",data["origin"],data["destination"],date_str,message.from_user.id,
            **({"source":"alert","direct_only":bool(data.get("search_direct_only"))} if data.get("search_source")=="alert" else {}))
        return
    await state.clear()
    await _do_search(message, data["origin"], data["destination"], date_str, prefer_tutu=True)



# The result card uses native Telegram callbacks; no HTML widget support is needed.
PAGE_SIZE = 4
_FALLBACK = OrderedDict()
# Only one callback per result message at a time; released on completion.
_ACTIVE_CARDS = set()
_IATA = re.compile(r"[A-Z]{3}")
_KEY = re.compile(r"[A-Za-z0-9_-]{8,24}")


def _fare(row):
    if str(row.get("currency") or "RUB").upper() != "RUB" or row.get("return_at") or row.get("return_date"):
        return None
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
    return html.escape(str(value or "—")[:180])


def _carrier(row):
    code = str(row.get("airline") or "")
    return _safe(city_resolver.get_airline_name(code) if code else "Перевозчик не указан")


def _money(value):
    return f"{value:,}".replace(",", " ") + " ₽"


def _stop_label(row):
    value = _stops(row)
    return ("Без пересадок" if value == 0 else f"{value} пер." if value is not None else "Пересадки неизвестны")


def _btn(text, callback=None, *, url=None, style=None, disabled=False):
    kwargs = {"text": text}
    if disabled:
        kwargs["disabled"] = DisabledButton()
    elif url is not None:
        kwargs["url"] = url
    else:
        kwargs["callback_data"] = callback
    if style:
        kwargs["style"] = style
    return InlineKeyboardButton(**kwargs)


def _list_card(key, payload, mode="a", sort="p", page=0, *, rich=False):
    meta = payload["meta"]
    tickets = payload["options"]
    today = date.today().isoformat()
    from bot.services.results_controller import order_results, result_page
    visible = order_results(tickets,
        include=lambda r: (_day(r.get("departure_at")) or "") >= today
            and (mode == "a" or (mode == "d" and _stops(r) == 0)
                 or (mode == "c" and _stops(r) is not None and _stops(r) > 0)),
        key=lambda r: (r["departure_at"], r["price"]) if sort == "t" else (r["price"], r["departure_at"]))
    page_view = result_page(visible, page, PAGE_SIZE)
    page, pages = page_view.page, page_view.pages
    route = f"{_safe(meta['origin_name'])} → {_safe(meta['target_name'])}"
    day = format_date_full(meta["departure_date"]) if meta.get("departure_date") else "Любая дата"
    lines = [f"✈️ <b>{route}</b>", f"📅 {day} · {len(visible)} вар."]
    if visible:
        lines.append(f"От <b>{_money(min(r['price'] for _, r in visible))}</b> · цены Aviasales")
    lines.append("")
    page_rows = page_view.items
    for pos, (index, row) in enumerate(page_rows, page * PAGE_SIZE + 1):
        departure = format_time(row["departure_at"]) or "Время неизвестно"
        when = departure if meta.get("departure_date") else f"{format_date_short(row['departure_at'])} · {departure}"
        lines.append(f"<b>{pos}. {_money(row['price'])}</b> · {when}")
        lines.append(f"    {_carrier(row)} · {_stop_label(row)}")
    if not page_rows:
        lines.append("По этому фильтру вариантов нет." if tickets else
                     "В полученной выдаче билетов нет. Проверьте другую дату.")
    else:
        lines.append("\nВыберите номер рейса для подробностей.")
    nearby = [x for x in meta.get("nearby",[]) if x["day"] >= today]
    if nearby:
        parts = [f"{format_date_short(x['day'])}: {_money(x['price'])}" for x in nearby]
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
        rows.append([_btn("‹", f"{prefix}:l:{mode}:{sort}:{page-1}", disabled=not page),
                     _btn(f"{page+1}/{pages}", disabled=True),
                     _btn("›", f"{prefix}:l:{mode}:{sort}:{page+1}", disabled=page+1>=pages)])
    if nearby:
        rows.append([_btn(format_date_short(x["day"]), f"{prefix}:date:{x['day']}") for x in nearby])
    rows.append([_btn("🔄 Новый поиск", "menu:search")])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    if rich and page_rows:
        from bot.services.results_controller import compact_table_block
        table = []
        for pos, (_, row) in enumerate(page_rows, page * PAGE_SIZE + 1):
            departure = format_time(row["departure_at"]) or "—"
            if not meta.get("departure_date"):
                departure = f"{format_date_short(row['departure_at'])} {departure}"
            count = _stops(row)
            table.append((pos, departure, str(count) if count is not None else "—", _money(row["price"])))
        blocks = [
            {"type":"heading","size":3,"text":html.unescape(route)},
            {"type":"paragraph","text":f"{day} · {len(visible)} вар. · Aviasales"},
            compact_table_block(("№","Вылет","Пер.","Цена"), table, right=(3,)),
        ]
        if nearby:
            blocks.append({"type":"paragraph","text":"Соседние даты: " + " · ".join(f"{format_date_short(x['day'])}: {_money(x['price'])}" for x in nearby)})
        blocks.append({"type":"footer","text":"Выберите номер рейса. Цена ориентировочная; наличие проверяется у продавца."})
        return InputRichMessage(blocks=blocks, skip_entity_detection=True), markup
    return "\n".join(lines), markup


def _detail_card(key, payload, index, mode, sort, page):
    row = payload["options"][index]
    meta = payload["meta"]
    origin, destination = meta["origin"], meta["destination"]
    departure = _day(row["departure_at"])
    link = aviasales_api.build_ticket_link(row, origin, destination)
    specific = bool(aviasales_api._trusted_ticket_link(row))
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
    tutu_label="Найти прямые рейсы на Туту" if type(row.get("transfers")) is int and row["transfers"]==0 else "Найти рейсы на Туту"
    rows = [[_btn(tutu_label, f"fare:{key}:tutu:{index}", style="success")],
            [_btn("Проверить на Aviasales", f"fare:{key}:buy:{index}") if specific else _btn("Проверить рейсы на Aviasales", url=link)],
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
                     *, owner_id=None, replace=False, prefer_tutu=False, party=None, direct_only=False):
    """One result message, regardless of how many fares were found."""
    owner_id = owner_id or message.from_user.id
    if not _IATA.fullmatch(origin) or not _IATA.fullmatch(destination) or origin == destination:
        await message.answer("Маршрут недоступен. Начните новый поиск.")
        return
    origin_name = city_resolver.get_city_name(origin)
    dest_name = city_resolver.get_city_name(destination)
    header = f"🔎 Ищу билеты {_safe(origin_name)} → {_safe(dest_name)}…"
    if replace:
        from bot.services.ticket_presentation import replace_text
        status = await replace_text(message, header, reply_markup=None)
    else:
        status = await message.answer(header)
    group=party is not None and sum(party.values())>1
    if prefer_tutu and depart_date and message.chat.type == "private":
        from bot.handlers.tutu import _run_tutu_search
        try:
            if await _run_tutu_search(message, origin, destination, depart_date,
                                      owner_id=owner_id, compare_url=not group and not direct_only,
                                      progress_message=status, **({"party":party} if party is not None else {}),
                                      **({"direct_only":True} if direct_only else {})):
                return
        except Exception:
            logger.warning("Tutu primary search failed")
    if group:
        await status.edit_text("Туту не вернул предложения на выбранную группу. Повторите поиск позже или измените состав. Цена одного взрослого вместо групповой не показана.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔍 Новый поиск",callback_data="menu:search")]]))
        return
    try:
        from bot.services.search_orchestrator import ticket_context, indicative_flights
        ctx = ticket_context(owner_id, message.chat.id, "avia", origin, destination, depart_date, party)
        rows, adjacent = await indicative_flights(ctx, aviasales_api, allow_dated=bool(depart_date))
        nearby = []
        for item in adjacent:
            if not isinstance(item,(tuple,list)) or len(item)!=2:
                continue
            day,ticket=item
            if _day(day)==day and day >= date.today().isoformat() and day != depart_date and isinstance(ticket,dict) and _fare(ticket):
                nearby.append({"day":day,"price":_fare(ticket)})
        nearby = [] if direct_only else sorted({x["day"]:x for x in sorted(nearby,key=lambda x:-x["price"])}.values(),key=lambda x:x["day"])[:2]
        tickets = _normalize(rows,origin,destination,depart_date)
        key = token_urlsafe(9)
        payload = {"meta":{"kind":"fare","owner_id":owner_id,"chat_id":message.chat.id,
            "message_id":getattr(status,"message_id",None),
            "origin":origin,"destination":destination,"origin_name":origin_name,"target_name":dest_name,
            "departure_date":depart_date,"nearby":nearby},"options":tickets}
        _store_result(key,payload)
        initial_mode="d" if direct_only else "a"
        text, markup = _list_card(key,payload,mode=initial_mode)
        rendered = False
        if isinstance(status, Message):
            from bot.services.ticket_presentation import replace_rich
            try:
                native, _ = _list_card(key, payload, mode=initial_mode, rich=True)
                if isinstance(native, InputRichMessage):
                    rendered = await replace_rich(status, native, markup)
            except (ValueError, TypeError, AttributeError):
                logger.warning("Native Aviasales table unavailable")
        if not rendered:
            from bot.services.ticket_presentation import replace_text
            rendered = await replace_text(status,text,reply_markup=markup,disable_web_page_preview=True)
        new_id=getattr(rendered,"message_id",None)
        if isinstance(new_id,int) and new_id!=payload["meta"]["message_id"]:
            payload["meta"]["message_id"]=new_id
            _store_result(key,payload)
        if getattr(message.chat, "type", None) == "private" and message.chat.id == owner_id:
            try:
                await save_air_route_search(owner_id, origin, destination, depart_date, len(tickets))
            except Exception:
                logger.warning("Could not save search history; results retained")
    except Exception:
        logger.exception("Flight search failed")
        await status.edit_text("Не удалось получить билеты. Попробуйте снова.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_btn("Новый поиск","menu:search")]]))


@router.callback_query(F.data.startswith("fare:"))
async def fare_card_action(callback: CallbackQuery, state: FSMContext = None):
    if not callback.message:
        await callback.answer("Карточка недоступна",show_alert=True)
        return
    lock = (callback.message.chat.id,getattr(callback.message,"message_id",None))
    if lock in _ACTIVE_CARDS:
        await callback.answer("Карточка обновляется…")
        return
    _ACTIVE_CARDS.add(lock)
    try:
        await _fare_card_action(callback,state)
    finally:
        _ACTIVE_CARDS.discard(lock)


async def _fare_card_action(callback: CallbackQuery, state: FSMContext = None):
    parts = (callback.data or "").split(":")
    if len(parts)<3 or not _KEY.fullmatch(parts[1]) or not callback.message:
        await callback.answer("Неверная карточка",show_alert=True)
        return
    _,key,action,*args = parts
    payload = _load_result(key)
    meta = (payload or {}).get("meta") or {}
    if (meta.get("kind")!="fare" or meta.get("owner_id")!=callback.from_user.id
            or meta.get("chat_id")!=callback.message.chat.id
            or (meta.get("message_id") is not None and meta["message_id"]!=getattr(callback.message,"message_id",None))):
        await callback.answer("Поиск недоступен. Начните новый.",show_alert=True)
        return
    markup=getattr(callback.message,"reply_markup",None)
    if markup and not any(b.callback_data==callback.data for row in markup.inline_keyboard for b in row):
        await callback.answer("Карточка уже изменилась. Выберите актуальную кнопку.",show_alert=True)
        return
    if action=="tutu" and len(args)==1:
        if (not args[0].isascii() or not args[0].isdigit() or len(args[0])>5
                or not 0<=int(args[0])<len(payload["options"])):
            await callback.answer("Билет недоступен.",show_alert=True)
            return
        selected=payload["options"][int(args[0])]
        day=_day(selected.get("departure_at"))
        direct_only=type(selected.get("transfers")) is int and selected["transfers"]==0
        if not day or day<date.today().isoformat():
            await callback.answer("Дата рейса прошла. Повторите поиск.",show_alert=True)
            return
        if not all(isinstance(meta.get(k),str) and _IATA.fullmatch(meta[k]) for k in ("origin","destination")) or meta["origin"]==meta["destination"]:
            await callback.answer("Маршрут недоступен.",show_alert=True)
            return
        await callback.answer()
        # Indicative fares are not exact Tutu offers; open a fresh route/date
        # search, not an automatically substituted flight or checkout link.
        await callback.message.answer("Проверим актуальные рейсы на эту дату в Туту. Цена и рейс из Aviasales не гарантированы.")
        if state is not None and callback.message.chat.type=="private" and callback.message.chat.id==callback.from_user.id:
            from bot.handlers.travel import start_party_search
            await state.clear()
            await start_party_search(callback.message,state,"avia",meta["origin"],meta["destination"],day,
                                     callback.from_user.id,**({"direct_only":True} if direct_only else {}))
        else:
            await _do_search(callback.message,meta["origin"],meta["destination"],day,
                owner_id=callback.from_user.id,replace=False,prefer_tutu=True,
                **({"direct_only":True} if direct_only else {}))
        return
    if action=="buy" and len(args)==1:
        if not args[0].isascii() or not args[0].isdigit() or len(args[0])>5:
            await callback.answer("Билет недоступен.",show_alert=True)
            return
        index=int(args[0])
        if not 0<=index<len(payload["options"]):
            await callback.answer("Билет недоступен.",show_alert=True)
            return
        row=payload["options"][index]
        if (_day(row.get("departure_at")) or "")<date.today().isoformat() or not aviasales_api._trusted_ticket_link(row):
            await callback.answer("Предложение устарело. Повторите поиск.",show_alert=True)
            return
        link=aviasales_api.build_ticket_link(row,meta["origin"],meta["destination"])
        await callback.answer()
        await callback.message.answer("Проверьте рейс и итоговую стоимость перед покупкой.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть на Aviasales",url=link)]]),
            disable_web_page_preview=True)
        from bot.services.purchase_followup import from_callback, trip_from_offer
        await from_callback(callback,"avia",trip_from_offer("avia",row,meta))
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
            owner_id=callback.from_user.id,replace=True,prefer_tutu=True)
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
            if (_day(payload["options"][index]["departure_at"]) or "") < date.today().isoformat():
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
        from bot.services.ticket_presentation import replace_text, replace_rich
        current=None
        if action == "l" and isinstance(callback.message, Message):
            try:
                native, _ = _list_card(key, payload, mode, sort, int(raw_page), rich=True)
                if isinstance(native, InputRichMessage):
                    current=await replace_rich(callback.message,native,markup)
            except (ValueError, TypeError, AttributeError):
                logger.warning("Native Aviasales table unavailable")
        if not current:
            current=await replace_text(callback.message,text,reply_markup=markup,disable_web_page_preview=True)
        new_id=getattr(current,"message_id",None)
        if isinstance(new_id,int) and new_id!=meta.get("message_id"):
            meta["message_id"]=new_id
            _store_result(key,payload)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
