import asyncio
import html
import logging
import math
from datetime import datetime, date
from secrets import token_urlsafe
from urllib.parse import urlparse

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.keyboards.calendar_kb import calendar_keyboard
from bot.keyboards.common_kb import trip_menu_keyboard, search_input_keyboard
from bot.services.tutu_mcp import tutu_mcp, tutu_search_cache
from bot.states.search import HotelSearchStates, MultiTransportStates, TripPlannerStates, GroundSearchStates, PartySearchStates
from database.crud import get_ground_routes, save_ground_route
from bot.utils.parsers import _parse_date

logger = logging.getLogger(__name__)
router = Router()

TRANSPORT_LABELS = {
    "avia": "✈️ Самолёт",
    "railway": "🚆 Поезд",
    "rail": "🚆 Поезд",
    "bus": "🚌 Автобус",
    "etrain": "🚉 Электричка",
}


def travel_menu_keyboard():
    return trip_menu_keyboard()


@router.message(Command("travel"))
async def cmd_travel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "<b>🧭 Планировщик поездки</b>\n\n"

        "🏨 <b>Найти отель</b> — варианты на нужные даты.\n"
        "🧳 <b>Рассчитать поездку</b> — транспорт туда + обратно + отель и общий бюджет.\n\n"
        "Первая версия считает для <b>1 взрослого</b>.",
        reply_markup=travel_menu_keyboard(),
    )


@router.callback_query(F.data == "travel:start")
async def cb_travel_start(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await cmd_travel(callback.message, state)


@router.callback_query(F.data == "travel:compare")
async def cb_compare_start(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await start_compare(callback.message, state)


async def start_compare(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(MultiTransportStates.choosing_origin)
    await message.answer(
        "<b>🚦 Сравнение транспорта</b>\n\n"
        "Самолёт, поезд, автобус и электричка.\n"
        "Введите город отправления, например: <code>Москва</code>.",
        reply_markup=search_input_keyboard(),
    )


@router.message(MultiTransportStates.choosing_origin)
async def compare_origin(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if not value:
        await message.answer("Введите город отправления.")
        return
    await state.update_data(travel_origin=value)
    await state.set_state(MultiTransportStates.choosing_destination)
    await message.answer("Введите город назначения:")


@router.message(MultiTransportStates.choosing_destination)
async def compare_destination(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if not value:
        await message.answer("Введите город назначения.")
        return
    await state.update_data(travel_destination=value)
    await state.set_state(MultiTransportStates.choosing_date)
    await message.answer("Выберите дату поездки:", reply_markup=calendar_keyboard("travelcmp"))


@router.callback_query(F.data.startswith("caldate:travelcmp:"))
async def compare_calendar_date(callback: CallbackQuery, state: FSMContext):
    departure_date = (callback.data or "").split(":", 2)[2]
    data = await state.get_data()
    origin = data.get("travel_origin")
    destination = data.get("travel_destination")
    if not origin or not destination:
        await callback.answer("Поиск устарел. Начните заново.", show_alert=True)
        return
    await state.clear()
    await callback.message.edit_text(f"Дата: <b>{_fmt_date(departure_date)}</b>")
    await callback.answer()
    await _run_compare(callback.message, origin, destination, departure_date, callback.from_user.id)


@router.message(MultiTransportStates.choosing_date)
async def compare_text_date(message: Message, state: FSMContext):
    departure_date = _parse_date((message.text or "").strip())
    if not departure_date:
        await message.answer("Не удалось распознать дату. Пример: <code>15.10</code>")
        return
    data = await state.get_data()
    await state.clear()
    await _run_compare(
        message, data["travel_origin"], data["travel_destination"], departure_date, message.from_user.id
    )


@router.callback_query(F.data == "travel:hotels")
async def cb_hotels_start(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await start_hotels(callback.message, state)


async def start_hotels(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(HotelSearchStates.choosing_city)
    await message.answer(
        "<b>🏨 Поиск отелей</b>\n\nВведите город проживания, например: <code>Казань</code>.",
        reply_markup=search_input_keyboard(),
    )


@router.message(HotelSearchStates.choosing_city)
async def hotel_city(message: Message, state: FSMContext):
    city = (message.text or "").strip()
    if not city:
        await message.answer("Введите город.")
        return
    await state.update_data(hotel_city=city)
    await state.set_state(HotelSearchStates.choosing_check_in)
    await message.answer("Выберите дату заезда:", reply_markup=calendar_keyboard("hotelcin"))


@router.callback_query(F.data.startswith("caldate:hotelcin:"))
async def hotel_checkin_calendar(callback: CallbackQuery, state: FSMContext):
    check_in = (callback.data or "").split(":", 2)[2]
    await state.update_data(hotel_check_in=check_in)
    await state.set_state(HotelSearchStates.choosing_check_out)
    await callback.message.edit_text(
        f"Заезд: <b>{_fmt_date(check_in)}</b>\nТеперь выберите дату выезда:",
        reply_markup=calendar_keyboard("hotelcout"),
    )
    await callback.answer()


@router.message(HotelSearchStates.choosing_check_in)
async def hotel_checkin_text(message: Message, state: FSMContext):
    check_in = _parse_date((message.text or "").strip())
    if not check_in:
        await message.answer("Не удалось распознать дату. Пример: <code>15.10</code>")
        return
    await state.update_data(hotel_check_in=check_in)
    await state.set_state(HotelSearchStates.choosing_check_out)
    await message.answer("Выберите дату выезда:", reply_markup=calendar_keyboard("hotelcout"))


@router.callback_query(F.data.startswith("caldate:hotelcout:"))
async def hotel_checkout_calendar(callback: CallbackQuery, state: FSMContext):
    check_out = (callback.data or "").split(":", 2)[2]
    data = await state.get_data()
    if not _date_after(check_out, data.get("hotel_check_in")):
        await callback.answer("Дата выезда должна быть позже даты заезда.", show_alert=True)
        return
    city = data.get("hotel_city")
    check_in = data.get("hotel_check_in")
    if not city or not check_in:
        await callback.answer("Поиск устарел. Начните заново.", show_alert=True)
        return
    await state.clear()
    await callback.message.edit_text(
        f"{html.escape(city)} · {_fmt_date(check_in)} — {_fmt_date(check_out)}"
    )
    await callback.answer()
    await _run_hotels(callback.message, city, check_in, check_out, callback.from_user.id)


@router.message(HotelSearchStates.choosing_check_out)
async def hotel_checkout_text(message: Message, state: FSMContext):
    check_out = _parse_date((message.text or "").strip())
    data = await state.get_data()
    check_in = data.get("hotel_check_in")
    if not check_out or not _date_after(check_out, check_in):
        await message.answer("Дата выезда должна быть позже даты заезда.")
        return
    city = data["hotel_city"]
    await state.clear()
    await _run_hotels(message, city, check_in, check_out, message.from_user.id)


@router.callback_query(F.data == "travel:trip")
async def cb_trip_start(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await start_trip(callback.message, state)


async def start_trip(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(TripPlannerStates.choosing_origin)
    await message.answer(
        "<b>🧳 Поездка целиком</b>\n\nВведите город отправления:",
        reply_markup=search_input_keyboard(),
    )


@router.message(TripPlannerStates.choosing_origin)
async def trip_origin(message: Message, state: FSMContext):
    origin = (message.text or "").strip()
    if not origin:
        await message.answer("Введите город отправления.")
        return
    await state.update_data(trip_origin=origin)
    await state.set_state(TripPlannerStates.choosing_destination)
    await message.answer("Введите город назначения:")


@router.message(TripPlannerStates.choosing_destination)
async def trip_destination(message: Message, state: FSMContext):
    destination = (message.text or "").strip()
    if not destination:
        await message.answer("Введите город назначения.")
        return
    await state.update_data(trip_destination=destination)
    await state.set_state(TripPlannerStates.choosing_departure)
    await message.answer("Выберите дату отправления:", reply_markup=calendar_keyboard("tripout"))


@router.callback_query(F.data.startswith("caldate:tripout:"))
async def trip_departure_calendar(callback: CallbackQuery, state: FSMContext):
    departure = (callback.data or "").split(":", 2)[2]
    await state.update_data(trip_departure=departure)
    await state.set_state(TripPlannerStates.choosing_return)
    await callback.message.edit_text(
        f"Туда: <b>{_fmt_date(departure)}</b>\nВыберите дату возвращения:",
        reply_markup=calendar_keyboard("tripback"),
    )
    await callback.answer()


@router.message(TripPlannerStates.choosing_departure)
async def trip_departure_text(message: Message, state: FSMContext):
    departure = _parse_date((message.text or "").strip())
    if not departure:
        await message.answer("Не удалось распознать дату.")
        return
    await state.update_data(trip_departure=departure)
    await state.set_state(TripPlannerStates.choosing_return)
    await message.answer("Выберите дату возвращения:", reply_markup=calendar_keyboard("tripback"))


@router.callback_query(F.data.startswith("caldate:tripback:"))
async def trip_return_calendar(callback: CallbackQuery, state: FSMContext):
    return_date = (callback.data or "").split(":", 2)[2]
    data = await state.get_data()
    departure = data.get("trip_departure")
    if not _date_after(return_date, departure):
        await callback.answer("Возвращение должно быть позже отправления.", show_alert=True)
        return
    origin = data.get("trip_origin")
    destination = data.get("trip_destination")
    if not origin or not destination or not departure:
        await callback.answer("Поиск устарел. Начните заново.", show_alert=True)
        return
    await state.clear()
    await callback.message.edit_text(
        f"{html.escape(origin)} → {html.escape(destination)} · "
        f"{_fmt_date(departure)} — {_fmt_date(return_date)}"
    )
    await callback.answer()
    await _run_trip(callback.message, origin, destination, departure, return_date, callback.from_user.id)


@router.message(TripPlannerStates.choosing_return)
async def trip_return_text(message: Message, state: FSMContext):
    return_date = _parse_date((message.text or "").strip())
    data = await state.get_data()
    departure = data.get("trip_departure")
    if not return_date or not _date_after(return_date, departure):
        await message.answer("Дата возвращения должна быть позже даты отправления.")
        return
    await state.clear()
    await _run_trip(
        message,
        data["trip_origin"],
        data["trip_destination"],
        departure,
        return_date,
        message.from_user.id,
    )


async def _run_compare(
    message: Message,
    origin: str,
    destination: str,
    departure_date: str,
    owner_id: int,
) -> None:
    status = await message.answer(
        f"🚦 Сравниваю транспорт <b>{html.escape(origin)} → {html.escape(destination)}</b> "
        f"на {_fmt_date(departure_date)}…"
    )
    from bot.services.search_orchestrator import compare_transport
    from bot.services.unified_search import SearchContext
    ctx = SearchContext(owner_id, getattr(message.chat, "id", None), "compare", None,
                        origin, destination, departure_day=date.fromisoformat(departure_date))
    results = await compare_transport(ctx, tutu_mcp)
    payloads = [item for item in results if isinstance(item, dict)]
    if not payloads:
        logger.warning("Multitransport search failed: %r", results)
        await status.edit_text("Туту не смог сравнить транспорт по этому маршруту. Попробуйте позже.")
        return

    variants = _merge_variants(payloads)
    excluded=sum(_uncomfortable_avia(v) for v in variants)
    if excluded:
        variants=[v for v in variants if not _uncomfortable_avia(v)]
    if not variants:
        if getattr(message.chat,"type",None)!="private" or message.chat.id!=owner_id:
            await status.edit_text("На эту дату варианты транспорта не найдены.")
            return
        key=tutu_search_cache.put({"meta":{"kind":"multitransport","owner_id":owner_id,"chat_id":message.chat.id,
            "origin":origin,"destination":destination,"departure_date":departure_date},"offers":[]})
        await status.edit_text("На эту дату варианты транспорта не найдены. Можно проверить комбинированную поездку.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Комбинированные маршруты",callback_data=f"mixfind:{key}")]]))
        return

    meta = _compare_meta(payloads, variants)
    if excluded:
        # Provider aggregate still includes excluded flights; use visible rows.
        meta["modes_summary"].pop("avia",None)
        air=[v for v in variants if v.get("transport") in ("avia","plane")]
        if air:
            meta["modes_summary"]["avia"]=_compare_meta([],air)["modes_summary"].get("avia",{})
        meta["connection_filtered"]=True
    key = tutu_search_cache.put({
        "offers": variants,
        "meta": {
            "owner_id": owner_id,
            "chat_id": message.chat.id,
            "origin": origin,
            "destination": destination,
            "departure_date": departure_date,
            "kind": "multitransport",
            "watch_modes": [mode for mode in ("railway", "bus", "etrain") if
                any(("railway" if v.get("transport") == "rail" else v.get("transport")) == mode for v in variants)
                or ((meta.get("modes_summary") or {}).get(mode) or {}).get("count")],
        },
    })
    keyboard = _transport_keyboard(key, variants[:6], meta.get("modes_summary") or {})
    if message.chat.type=="private" and message.chat.id==owner_id:
        keyboard.inline_keyboard.insert(-1,[InlineKeyboardButton(text="Комбинированные маршруты",callback_data=f"mixfind:{key}")])
    rendered = False
    if isinstance(status, Message):
        from bot.services.ticket_presentation import replace_rich
        try:
            rendered = await replace_rich(status, _rich_compare(origin, destination, departure_date, variants, meta), keyboard)
        except (ValueError, TypeError, AttributeError):
            logger.warning("Native transport table unavailable")
    if not rendered:
        await status.edit_text(
            _format_compare(origin, destination, departure_date, variants, meta),
            disable_web_page_preview=True,
            reply_markup=keyboard,
        )


async def _run_hotels(
    message: Message,
    city: str,
    check_in: str,
    check_out: str,
    owner_id: int,
) -> None:
    status = await message.answer(
        f"🏨 Ищу отели в <b>{html.escape(city)}</b> на "
        f"{_fmt_date(check_in)} — {_fmt_date(check_out)}…"
    )
    try:
        payload = await tutu_mcp.search_hotels(
            city, check_in, check_out, adults=1, page_size=10
        )
    except Exception as exc:
        logger.warning("Hotel search failed: %s", exc)
        await status.edit_text("Туту не смог получить отели. Попробуйте позже.")
        return

    hotels = [item for item in payload.get("hotels") or [] if _hotel_price(item) is not None]
    hotels.sort(key=_hotel_price)
    if not hotels:
        await status.edit_text("На эти даты в полученной выдаче отелей не найдено.")
        return

    stay = payload.get("stay") or {}
    nights = stay.get("nights") or _nights(check_in, check_out)
    key = tutu_search_cache.put({
        "hotels": hotels,
        "meta": {
            "owner_id": owner_id,
            "chat_id": message.chat.id,
            "kind": "hotels",
            "city": city,
            "check_in": check_in,
            "check_out": check_out,
        },
    })
    await status.edit_text(
        _format_hotels(city, check_in, check_out, nights, hotels[:5]),
        disable_web_page_preview=True,
        reply_markup=_hotel_keyboard(key, hotels[:5]),
    )


async def _run_trip(
    message: Message,
    origin: str,
    destination: str,
    departure: str,
    return_date: str,
    owner_id: int,
) -> None:
    status = await message.answer(
        "<b>🧳 Собираю поездку целиком</b>\n"
        "Сравниваю транспорт туда и обратно и ищу отель…"
    )
    outbound, inbound, hotels_payload = await asyncio.gather(
        tutu_mcp.search_multitransport(origin, destination, departure, optimize_for="price", page_size=10),
        tutu_mcp.search_multitransport(destination, origin, return_date, optimize_for="price", page_size=10),
        tutu_mcp.search_hotels(destination, departure, return_date, adults=1, page_size=10),
        return_exceptions=True,
    )

    outbound_variants = _priced_variants(outbound if isinstance(outbound, dict) else {})
    inbound_variants = _priced_variants(inbound if isinstance(inbound, dict) else {})
    hotels = [
        item for item in ((hotels_payload.get("hotels") or []) if isinstance(hotels_payload, dict) else [])
        if _hotel_price(item) is not None
    ]
    hotels.sort(key=_hotel_price)

    best_out = outbound_variants[0] if outbound_variants else None
    best_back = inbound_variants[0] if inbound_variants else None
    best_hotel = hotels[0] if hotels else None

    if not any((best_out, best_back, best_hotel)):
        logger.warning("Trip planner failed: outbound=%r inbound=%r hotels=%r", outbound, inbound, hotels_payload)
        await status.edit_text("Не удалось собрать варианты поездки. Попробуйте позже.")
        return

    components = [best_out, best_back, best_hotel]
    key = tutu_search_cache.put({
        "trip_components": components,
        "meta": {"owner_id": owner_id, "chat_id": message.chat.id, "kind": "trip", "origin": origin,
                 "destination": destination, "departure_date": departure, "return_date": return_date},
    })
    await status.edit_text(
        _format_trip(origin, destination, departure, return_date, best_out, best_back, best_hotel),
        disable_web_page_preview=True,
        reply_markup=_trip_keyboard(key, best_out, best_back, best_hotel),
    )


@router.callback_query(F.data.startswith("travelbuy:"))
async def cb_travel_buy(callback: CallbackQuery):
    from bot.services.travel_checkout import mode_of
    try:
        _, key, raw_index = (callback.data or "").split(":", 2)
        index = int(raw_index)
    except (ValueError, TypeError):
        await callback.answer("Некорректный вариант.", show_alert=True)
        return

    payload = tutu_search_cache.get(key) or {}
    meta = payload.get("meta") or {}
    message = callback.message
    markup = getattr(message, "reply_markup", None)
    if (not message or meta.get("owner_id") != callback.from_user.id
            or meta.get("chat_id") != message.chat.id
            or (markup and not any(b.callback_data == callback.data
                                  for row in markup.inline_keyboard for b in row))):
        await callback.answer("Результат устарел или доступен только автору поиска.", show_alert=True)
        return

    kind = meta.get("kind")
    if kind not in ("multitransport", "trip", "hotels") or (kind == "multitransport" and meta.get("mode")):
        await callback.answer("Результат устарел. Повторите поиск.", show_alert=True)
        return
    items = payload.get("offers") or payload.get("hotels") or payload.get("trip_components") or []
    if not 0 <= index < len(items) or not isinstance(items[index], dict):
        await callback.answer("Вариант уже недоступен.", show_alert=True)
        return

    original = items[index]
    mode = mode_of(original)
    if not mode:
        if meta.get("kind") == "hotels" or (meta.get("kind") == "trip" and index == 2):
            await callback.answer("Открываю отель…")
            # Hotel wrappers legitimately hold the checkout reference outside
            # best_offer; transport-specific unwrapping must not change this.
            hotel = dict(original)
            if _item_url(original):
                hotel["checkout_url"] = _item_url(original)
            await _travel_site_link(callback, hotel, None, meta)
        else:
            await callback.answer("Вид транспорта не определён.", show_alert=True)
        return

    route = dict(meta)
    if meta.get("kind") == "trip" and index == 1:
        route.update(origin=meta.get("destination"), destination=meta.get("origin"),
                     departure_date=meta.get("return_date"))
    route.update(mode=mode, party={"adults": 1, "children": 0, "infants": 0})
    await open_selected_travel_offer(callback, original, mode, route)


async def open_selected_travel_offer(callback, original, mode, route, *, use_profile=True):
    """Shared fresh exact-offer checkout for comparison and discovery entry points."""
    from bot.services.travel_checkout import unwrap, refresh_offer, valid_date
    message=callback.message
    day = route.get("departure_date")
    if not _ground_day(day):
        await callback.answer("Дата поездки прошла. Повторите поиск.", show_alert=True)
        return
    if not valid_date(unwrap(original), day):
        await callback.answer("Не удалось подтвердить дату и время отправления. Повторите поиск.", show_alert=True)
        return
    await callback.answer("Проверяю выбранный рейс…")
    try:
        fresh = await refresh_offer(tutu_mcp, original, mode, route["origin"], route["destination"], day)
    except Exception:
        logger.warning("Travel offer refresh failed; details suppressed")
        fresh = None
    if fresh is None:
        await message.answer("Не удалось однозначно подтвердить выбранный рейс и его цену. "
                             "Другой рейс автоматически не подставляю.")
        # An unverified row must never generate a new checkout or payment prompt.
        # Only expose an explicitly labelled search link.
        await _travel_site_link(callback, unwrap(original), mode, route, verified=False)
        return

    old_price, new_price = _price(unwrap(original)), _price(fresh)
    if old_price is not None and new_price is not None and old_price != new_price:
        await message.answer(f"Цена изменилась: {_money(old_price)} → {_money(new_price)}. "
                             "Проверьте новую цену перед оформлением.")

    if mode == "avia" and use_profile and _private_callback(callback):
        from bot.handlers.tutu import _direct_booking_url, _supports_saved_checkout
        if _supports_saved_checkout(fresh):
            from bot.handlers.tutu import _booking_summary
            fresh={**fresh,"booking_summary":{**_booking_summary(fresh),"search_origin":route["origin"],"search_destination":route["destination"]}}
            url = await _direct_booking_url(fresh, callback.from_user.id, message.chat)
            if url:
                from aiogram.types import WebAppInfo
                await message.answer(
                    "Проверьте выбранный рейс, пассажиров и итоговую цену в защищённой форме.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="Купить билет", style="success", web_app=WebAppInfo(url=url))
                    ]]))
                return
            # A failed launch can mean a previous attempt is unresolved.
            # Do not silently bypass the protected booking guard.
            await message.answer("Не удалось открыть защищённую форму. Проверьте предыдущий заказ "
                                 "и email или повторите поиск позже.")
            return

    if mode == "railway" and use_profile and _private_callback(callback):
        if await _open_rail_checkout(callback, fresh, route):
            return

    if mode == "bus" and use_profile and _private_callback(callback):
        data = {"offers": [fresh], "meta": {**route, "owner_id": callback.from_user.id,
                "chat_id": message.chat.id, "message_id": message.message_id}}
        ground_key = tutu_search_cache.put(data)
        if await _open_bus_profile(callback, data, fresh, ground_key, "0"):
            return

    await _travel_site_link(callback, fresh, mode, route)


_active_mixed=set()


def _mixed_scope(callback,key,kinds):
    import re
    if not _private_callback(callback) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",key):
        return None
    from bot.services.discovery_archive import discovery_archive
    try:
        payload=tutu_search_cache.get(key)
        if payload is None and "tutu" in kinds:
            payload=discovery_archive.get(key)
    except Exception:
        return None
    meta=(payload or {}).get("meta") or {}
    markup=getattr(callback.message,"reply_markup",None)
    if (meta.get("kind") not in kinds or meta.get("owner_id")!=callback.from_user.id
            or meta.get("chat_id")!=callback.message.chat.id or not markup
            or not any(b.callback_data==callback.data for row in markup.inline_keyboard for b in row)
            or not _ground_day(meta.get("departure_date"))):
        return None
    if meta.get("kind")=="tutu" and (meta.get("return_date") or meta.get("direct_only")
            or meta.get("party")!={"adults":1,"children":0,"infants":0}):
        return None
    if meta.get("kind")=="multitransport" and meta.get("mode"):
        return None
    return payload


def _mixed_leg_text(leg):
    from bot.services.connection_planner import single_leg,price
    details=single_leg(leg["offer"],leg["mode"],leg["day"])
    if details is None:
        raise ValueError("Invalid leg")
    dep,arr,seg=details
    from bot.services.transfer_times import place_label
    name={"avia":"Самолёт","railway":"Поезд","bus":"Автобус"}[leg["mode"]]
    number=seg.get("voyage_no") or seg.get("train_number") or seg.get("carrier") or ""
    return (f"<b>{name} {html.escape(str(number))}</b> · от {_money(float(price(leg['offer'])))}\n"
            f"{html.escape(place_label(seg['from']) or 'Пункт отправления')} → {html.escape(place_label(seg['to']) or 'Пункт прибытия')}\n"
            f"{dep:%d.%m %H:%M} → {arr:%d.%m %H:%M}")


def _mixed_text(route):
    from bot.services.transfer_times import hub_heading,transfer_navigation
    names={"avia":"Самолёт","railway":"Поезд","bus":"Автобус"}
    title=" + ".join(names[l["mode"]] for l in route["legs"])
    transfer=route.get("transfer_min")
    wait=route["wait_min"]
    navigation=transfer_navigation(route)
    lines=[]
    if navigation:
        left,right=navigation["from"],navigation["to"]
        if left.casefold()==right.casefold():
            lines.append(f"{html.escape(left)} · уточните точные пункты пересадки.")
        else:
            lines.append(f"{html.escape(left)} → {html.escape(right)}")
    if type(transfer) is int and 0<=transfer<=wait and route.get("transfer_source"):
        lines.append(f'Дорога: ≈ {_duration(transfer)} '
                     f'(<a href="{html.escape(route["transfer_source"],quote=True)}">справочное время</a>, без ожидания)')
        lines.append(f"Запас времени с учётом дороги: ≈ {_duration(wait-transfer)}")
        lines.append("Из запаса нужно учесть багаж, ожидание транспорта, посадку и возможные задержки.")
    else:
        lines.append("Время дороги неизвестно. Уточните маршрут и время до следующего рейса.")
    if navigation and navigation.get("url"):
        lines.append(f'<a href="{html.escape(navigation["url"],quote=True)}">{navigation["label"]}</a>')
    if route["hub"] in ("Москва","Санкт-Петербург","Минск","Казань"):
        lines.append('Яндекс Метро: <a href="https://play.google.com/store/apps/details?id=ru.yandex.metro">Android</a> · '
                     '<a href="https://www.rustore.ru/catalog/app/ru.yandex.metro">RuStore</a> · '
                     '<a href="https://apps.apple.com/ru/app/id392589075">iOS</a>')
    return (f"<b>{title}</b>\n"
            +_mixed_leg_text(route["legs"][0])
            +f"\n\n<b>⏱ {html.escape(hub_heading(route['hub']))} — {_duration(wait)}</b>\n"
            +"\n".join(lines)+"\n\n"
            +_mixed_leg_text(route["legs"][1])
            +f"\n\n<b>Билеты от {_money(float(route['price']))} · в пути {_duration(route['duration_min'])}</b>\n"
            +"Два отдельных билета. Дорога между рейсами в цену не входит. Стыковка не гарантирована.")


@router.callback_query(F.data.startswith("mixfind:"))
async def cb_mixed_find(callback: CallbackQuery):
    from bot.services.connection_planner import search_combined
    parts=(callback.data or "").split(":")
    data=_mixed_scope(callback,parts[1],{"tutu","multitransport"}) if len(parts)==2 else None
    if not data:
        await callback.answer("Поиск недоступен. Начните заново.",show_alert=True)
        return
    owner=callback.from_user.id
    if owner in _active_mixed:
        await callback.answer("Уже ищу комбинированные маршруты.")
        return
    _active_mixed.add(owner)
    try:
        await callback.answer("Проверяю пересадки…")
        meta=data["meta"]
        status=await callback.message.answer("Ищу комбинации самолётов, поездов и автобусов…")
        routes,partial=await search_combined(tutu_mcp,meta["origin"],meta["destination"],meta["departure_date"])
        if not routes:
            await status.edit_text("В проверенных вариантах нет подходящей стыковки. Это не означает, что других маршрутов нет." + (" Часть поиска ограничена по времени или выдаче." if partial else ""))
            return
        scope={"kind":"mixed","owner_id":owner,"chat_id":callback.message.chat.id,
            "origin":meta["origin"],"destination":meta["destination"],"departure_date":meta["departure_date"]}
        key=tutu_search_cache.put({"meta":scope,"routes":routes})
        lines=[f"<b>{html.escape(meta['origin'])} → {html.escape(meta['destination'])}</b>",
               "Комбинированные маршруты · 1 взрослый"]
        rows=[]
        for i,r in enumerate(routes):
            icons={"avia":"✈️","railway":"🚆","bus":"🚌"}
            label=" → ".join(icons[l["mode"]] for l in r["legs"])
            lines.append(f"{i+1}. {label} · через {html.escape(r['hub'])} · от {_money(float(r['price']))} · {_duration(r['duration_min'])}; пересадка {_duration(r['wait_min'])}")
            rows.append([InlineKeyboardButton(text=f"{i+1}. Подробнее",callback_data=f"mixroute:{key}:{i}")])
        lines.append("Отдельные билеты, цены предварительные. Поиск по выбранным пересадочным узлам, не по всем городам"+("; часть выдачи неполная." if partial else "."))
        await status.edit_text("\n\n".join(lines),reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    finally:
        _active_mixed.discard(owner)


def _mixed_route(callback):
    parts=(callback.data or "").split(":")
    data=_mixed_scope(callback,parts[1],{"mixed"}) if len(parts) in (3,4) else None
    if not data or not isinstance(data.get("routes"),list) or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2])!=1 or int(parts[2])>=len(data["routes"]):
        return None,None,None
    return data,data["routes"][int(parts[2])],parts


@router.callback_query(F.data.startswith("mixroute:"))
async def cb_mixed_route(callback: CallbackQuery):
    data,route,parts=_mixed_route(callback)
    if not data or len(parts)!=3:
        await callback.answer("Маршрут устарел.",show_alert=True)
        return
    try:
        text=_mixed_text(route)
    except ValueError:
        await callback.answer("Маршрут устарел.",show_alert=True)
        return
    await callback.answer()
    await callback.message.answer(text,disable_web_page_preview=True,reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Проверить оба билета",style="success",callback_data=f"mixcheck:{parts[1]}:{parts[2]}")]]))


@router.callback_query(F.data.startswith("mixcheck:"))
async def cb_mixed_check(callback: CallbackQuery):
    from bot.services.connection_planner import combine,price
    from bot.services.travel_checkout import refresh_offer
    data,route,parts=_mixed_route(callback)
    if not data or len(parts)!=3:
        await callback.answer("Маршрут устарел.",show_alert=True)
        return
    owner=callback.from_user.id
    if owner in _active_mixed:
        await callback.answer("Проверка уже выполняется.")
        return
    _active_mixed.add(owner)
    try:
        await callback.answer("Проверяю оба билета…")
        legs=route["legs"]
        fresh=await asyncio.gather(*(refresh_offer(tutu_mcp,l["offer"],l["mode"],l["origin"],l["destination"],l["day"]) for l in legs),return_exceptions=True)
        if any(not isinstance(r,dict) for r in fresh):
            await callback.message.answer("Один из билетов больше не подтверждается. Повторите поиск всего маршрута.")
            return
        checked=combine(fresh[0],fresh[1],legs[0]["mode"],legs[1]["mode"],legs[0]["origin"],
                        route["hub"],legs[1]["destination"],legs[0]["day"],legs[1]["day"])
        if not checked:
            await callback.message.answer("Условия пересадки изменились. Повторите поиск.")
            return
        changed=any(price(old["offer"])!=price(new["offer"]) for old,new in zip(legs,checked["legs"]))
        key=tutu_search_cache.put({"meta":dict(data["meta"]),"routes":[checked],"checked":True})
        rows=[]
        for i,l in enumerate(checked["legs"]):
            label={"avia":"авиабилет","railway":"поезд","bus":"автобус"}[l["mode"]]
            rows.append([InlineKeyboardButton(text=f"{i+1}. Оформить {label}",style="success" if i==0 else None,callback_data=f"mixleg:{key}:0:{i}")])
        from bot.services.flight_status import enabled as flight_status_enabled
        from bot.services.connection_watch import watch_snapshot
        monitor_note=""
        if flight_status_enabled() and watch_snapshot(checked):
            rows.append([InlineKeyboardButton(text="Оба билета куплены — следить",callback_data=f"mixwatch:{key}:0")])
            monitor_note="\nПосле покупки обоих билетов включите контроль пересадки."
        await callback.message.answer(("Цена изменилась. Сверьте новые суммы.\n\n" if changed else "")
            +_mixed_text(checked)+"\n\nОформите билеты по порядку. Перед оформлением ещё раз проверим каждый билет."+monitor_note,
            disable_web_page_preview=True,reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    finally:
        _active_mixed.discard(owner)


@router.callback_query(F.data.startswith("mixleg:"))
async def cb_mixed_leg(callback: CallbackQuery):
    data,route,parts=_mixed_route(callback)
    if not data or not data.get("checked") or len(parts)!=4 or parts[3] not in ("0","1"):
        await callback.answer("Сначала проверьте весь маршрут.",show_alert=True)
        return
    leg=route["legs"][int(parts[3])]
    meta={**data["meta"],"origin":leg["origin"],"destination":leg["destination"],
          "departure_date":leg["day"],"mode":leg["mode"],"party":{"adults":1,"children":0,"infants":0}}
    await open_selected_travel_offer(callback,leg["offer"],leg["mode"],meta)


@router.callback_query(F.data.startswith("mixwatch:"))
async def cb_mixed_watch(callback: CallbackQuery):
    from bot.services.flight_status import enabled
    from bot.services.connection_watch import activate_watch,stop_keyboard
    data,route,parts=_mixed_route(callback)
    if not data or not data.get("checked") or len(parts)!=3:
        await callback.answer("Маршрут устарел. Повторите проверку.",show_alert=True)
        return
    if not enabled():
        await callback.answer("Контроль рейсов пока недоступен.",show_alert=True)
        return
    try:
        key=await activate_watch(callback.from_user.id,route)
    except Exception:
        logger.warning("Connection watch activation failed; details suppressed")
        await callback.answer("Не удалось включить контроль. Повторите позже.",show_alert=True)
        return
    if not key:
        await callback.answer("Не удалось подтвердить будущую пересадку.",show_alert=True)
        return
    await callback.answer("Контроль включён.")
    await callback.message.answer(
        "Контроль пересадки включён по вашему подтверждению покупки обоих билетов. "
        "Проверяем данные отправления первого самолёта примерно раз в час, если источник доступен. "
        "Предупредим, если расчётный резерв станет недостаточным. Это не гарантия стыковки.",
        reply_markup=stop_keyboard(key))


@router.callback_query(F.data.startswith("mixstop:"))
async def cb_mixed_stop(callback: CallbackQuery):
    import re
    from bot.services.connection_watch import stop_watch
    parts=(callback.data or "").split(":")
    if (not _private_callback(callback) or len(parts)!=2 or not re.fullmatch(r"[a-f0-9]{32}",parts[1])
            or not getattr(callback.message,"reply_markup",None)
            or not any(b.callback_data==callback.data for row in callback.message.reply_markup.inline_keyboard for b in row)):
        await callback.answer("Контроль недоступен.",show_alert=True)
        return
    try:
        stopped=await stop_watch(callback.from_user.id,parts[1])
    except Exception:
        logger.warning("Connection watch removal failed; details suppressed")
        await callback.answer("Не удалось отключить контроль.",show_alert=True)
        return
    await callback.answer("Контроль отключён." if stopped else "Контроль уже не активен.")
    if stopped:
        await callback.message.answer("Контроль этой пересадки отключён.")


async def _travel_site_link(callback, item, mode, route, *, verified=True):
    """Distinguish a checkout link from search/schedule; never register passengers here."""
    ref = item.get("checkout_ref")
    ref = ref if isinstance(ref, dict) else {}
    search = (_ground_url(item.get("search_results_url"))
              or _ground_url(ref.get("search_results_url"))
              or _ground_url(ref.get("fallback_url")))
    if mode == "avia" and ref and verified:
        from bot.handlers.tutu import _send_checkout_link
        # The existing flight handler understands separate self-transfer tickets.
        await _send_checkout_link(callback, ref, offer=item, acknowledge=False)
        return
    family_bus = mode == "bus" and (route.get("party") or {}).get("children", 0) > 0
    # For family buses only the fresh checkout reference may generate a handoff.
    direct = _ground_url(item.get("checkout_url")) if verified and not family_bus else None
    if direct and direct == search:
        direct = None
    if not direct and ref and verified:
        try:
            result = await tutu_mcp.create_checkout_link(ref)
            search = _ground_url(result.get("search_results_url")) or search
            if result.get("kind") != "search_redirect":
                direct = _ground_url(result.get("checkout_url"))
            else:
                search = search or _ground_url(result.get("checkout_url"))
        except Exception:
            logger.warning("Travel checkout link unavailable; details suppressed")
    if direct and direct == search:
        direct = None
    if mode == "etrain":
        search, direct = search or direct, None
    if direct:
        note = (f" В поиске: {_party_text('bus',route['party'])}. "
                "На сайте заново проверьте возрастные условия и детский тариф: ссылка может передать только общее число мест."
                if family_bus else "")
        await callback.message.answer(
            "Проверьте выбранный вариант, итоговую цену и данные пассажиров на Туту. "
            "Данные профиля не передавались." + note,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Проверить тариф и оформить" if family_bus else "Перейти к оформлению на Туту", url=direct)
            ]]), disable_web_page_preview=True)
        if mode and verified and not family_bus:
            from bot.services.purchase_followup import from_callback, trip_from_offer
            await from_callback(callback, mode, trip_from_offer(mode, item, route))
    elif search:
        await callback.message.answer(
            "Откроется расписание или результаты поиска, а не оплата выбранного билета.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Открыть результаты на Туту", url=search)
            ]]), disable_web_page_preview=True)
    else:
        await callback.message.answer("Туту не вернул ссылку. Повторите поиск.")


def _uncomfortable_avia(item):
    from bot.services.travel_checkout import mode_of,unwrap
    from bot.services.connection_planner import flight_connection_status
    return mode_of(item)=="avia" and flight_connection_status(unwrap(item)) in ("long","risky")


def _priced_variants(payload: dict) -> list[dict]:
    variants = [v for v in payload.get("variants") or [] if isinstance(v,dict) and _price(v) is not None and not _uncomfortable_avia(v)]
    return sorted(variants, key=lambda v: (_price(v), _duration_value(v)))


def _checkout_completeness(item):
    from bot.services.travel_checkout import unwrap
    offer = unwrap(item)
    ref = offer.get("checkout_ref")
    return (bool(isinstance(ref, dict) and ref.get("offer_hash")),
            bool(isinstance(ref, dict) and ref),
            bool(offer.get("legs")),
            bool(offer.get("details_ref")),
            bool(_item_url(offer)))


def _merge_variants(payloads: list[dict]) -> list[dict]:
    merged = {}
    for payload in payloads:
        for item in payload.get("variants") or []:
            if not isinstance(item, dict) or _price(item) is None:
                continue
            from bot.services.travel_checkout import mode_of, unwrap
            offer = unwrap(item)
            mode = mode_of(item)
            ref = offer.get("checkout_ref")
            stable_id = offer.get("offer_id") or (ref.get("offer_hash") if isinstance(ref, dict) else None)
            # Without provider identity, do not collapse different trips at the same time and price.
            key = (mode, str(stable_id), offer.get("departure_at"), _price(item)) if stable_id else (mode, len(merged))
            previous = merged.get(key)
            if previous is None or _checkout_completeness(item) > _checkout_completeness(previous):
                merged[key] = item
    return sorted(merged.values(), key=lambda v: (_price(v), _duration_value(v)))


def _compare_meta(payloads: list[dict], variants: list[dict]) -> dict:
    summary = {}
    unavailable = []
    for payload in payloads:
        meta = payload.get("meta") or {}
        for mode, info in (meta.get("modes_summary") or {}).items():
            if not isinstance(info, dict):
                continue
            mode = "railway" if mode == "rail" else mode
            target = summary.setdefault(mode, {"count": 0})
            count = info.get("count")
            if isinstance(count, int) and not isinstance(count, bool):
                target["count"] = max(target["count"], count)
            for field in ("min_price", "min_duration_min"):
                value = info.get(field)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
                    target[field] = min(target.get(field, value), value)
        if meta.get("unavailable") or meta.get("complete") is False:
            unavailable.append(True)
    for item in variants:
        mode = "railway" if item.get("transport") == "rail" else item.get("transport")
        target = summary.setdefault(mode, {"count": 0})
        target["count"] = max(target["count"], 1)
        for field, value in (("min_price", _price(item)), ("min_duration_min", item.get("duration_min"))):
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
                target[field] = min(target.get(field, value), value)
    return {"modes_summary": summary, "unavailable": unavailable}


def _format_compare(origin: str, destination: str, date_value: str, variants: list[dict], meta: dict) -> str:
    lines = [
        f"<b>🚦 {html.escape(origin)} → {html.escape(destination)}</b>",
        f"📅 {_fmt_date(date_value)} · 1 взрослый",
        "",
        "<b>По видам транспорта:</b>",
    ]
    summary = meta.get("modes_summary") or {}
    for mode in ("avia", "railway", "bus", "etrain"):
        info = summary.get(mode) or {}
        count = info.get("count") or 0
        if count:
            price = info.get("min_price")
            duration = info.get("min_duration_min")
            bits = []
            if price is not None:
                bits.append(f"от {_money(price)}")
            if duration is not None:
                bits.append(f"от {_duration(duration)}")
            lines.append(f"{TRANSPORT_LABELS[mode]} — {' · '.join(bits)}")
        else:
            lines.append(f"{TRANSPORT_LABELS[mode]} — нет в полученной выдаче")

    lines.extend(["", "<b>Самые дешёвые варианты:</b>"])
    for i, item in enumerate(variants[:6], 1):
        lines.append(
            f"{i}. {_transport_name(item)} — <b>{_money(_price(item))}</b> · "
            f"{_duration(item.get('duration_min'))} · {_fmt_time(item.get('departure_at'))}"
        )
    unavailable = meta.get("unavailable") or []
    if unavailable:
        lines.append("\n⚠️ Часть источников Туту временно недоступна.")
    if meta.get("connection_filtered"):
        lines.append("\nАвиарейсы с длительными или рискованными стыковками скрыты. Цены на перелёты — среди показанных вариантов.")
    lines.append("\nЦена и наличие актуальны на момент поиска.")
    return "\n".join(lines)


def _rich_compare(origin, destination, date_value, variants, meta):
    from aiogram.types import InputRichMessage
    from bot.services.results_controller import compact_table_block
    summary = meta.get("modes_summary") or {}
    rows = []
    for mode in ("avia", "railway", "bus", "etrain"):
        info = summary.get(mode) or {}
        price = info.get("min_price") if info.get("count") else None
        duration = info.get("min_duration_min") if info.get("count") else None
        rows.append((TRANSPORT_LABELS[mode].split(" ", 1)[-1],
                     _money(price) if price is not None else "—",
                     _duration(duration) if duration is not None else "—"))
    blocks = [
        {"type":"heading","size":3,"text":f"{origin} → {destination}"},
        {"type":"paragraph","text":f"{_fmt_date(date_value)} · 1 взрослый"},
        compact_table_block(("Транспорт","Цена от","В пути от"), rows, right=(1,2)),
        {"type":"paragraph","text":"Минимальная цена и время могут относиться к разным рейсам. — нет данных в выдаче."},
    ]
    if variants:
        options = [(i, html.unescape(_transport_name(item)), _fmt_time(item.get("departure_at")),
                    _money(_price(item))) for i, item in enumerate(variants[:6], 1)]
        blocks.extend([{"type":"heading","size":4,"text":"Дешёвые варианты"},
                       compact_table_block(("№","Транспорт","Выезд","Цена"), options, right=(3,))])
    if meta.get("unavailable"):
        blocks.append({"type":"paragraph","text":"Часть источников Туту временно недоступна."})
    if meta.get("connection_filtered"):
        blocks.append({"type":"paragraph","text":"Длительные и рискованные авиастыковки скрыты. Цены перелётов — среди показанных вариантов."})
    blocks.append({"type":"footer","text":"Проверьте цену и наличие перед оформлением."})
    return InputRichMessage(blocks=blocks, skip_entity_detection=True)


def _format_hotels(city: str, check_in: str, check_out: str, nights: int, hotels: list[dict]) -> str:
    lines = [
        f"<b>🏨 Отели · {html.escape(city)}</b>",
        f"📅 {_fmt_date(check_in)} — {_fmt_date(check_out)} · {nights} ноч.",
        "👤 1 взрослый",
        "",
        "<b>Недорогие варианты из полученной выдачи:</b>",
    ]
    for i, hotel in enumerate(hotels, 1):
        offer = hotel.get("best_offer") or {}
        stars = int(hotel.get("stars") or 0)
        rating = hotel.get("rating")
        extra = []
        if stars:
            extra.append("★" * stars)
        if rating:
            extra.append(f"рейтинг {rating}/10")
        if offer.get("breakfast_included") is True:
            extra.append("завтрак")
        if offer.get("free_cancellation") is True:
            extra.append("бесплатная отмена")
        suffix = f" · {' · '.join(extra)}" if extra else ""
        lines.append(
            f"{i}. <b>{html.escape(str(hotel.get('name') or 'Отель'))}</b> — "
            f"<b>{_money(_hotel_price(hotel))}</b> за всё проживание{suffix}"
        )
    lines.append("\n⚠️ Итоговую цену и условия проверьте на Туту.")
    return "\n".join(lines)


def _format_trip(
    origin: str,
    destination: str,
    departure: str,
    return_date: str,
    outbound: dict | None,
    inbound: dict | None,
    hotel: dict | None,
) -> str:
    lines = [
        f"<b>🧳 {html.escape(origin)} ⇄ {html.escape(destination)}</b>",
        f"📅 {_fmt_date(departure)} — {_fmt_date(return_date)} · 1 взрослый",
        "",
    ]
    total = 0.0
    complete = True

    if outbound:
        value = _price(outbound)
        total += value or 0
        lines.append(
            f"➡️ Туда: {_transport_name(outbound)} · <b>{_money(value)}</b> · "
            f"{_duration(outbound.get('duration_min'))}"
        )
    else:
        complete = False
        lines.append("➡️ Туда: вариант не получен")

    if inbound:
        value = _price(inbound)
        total += value or 0
        lines.append(
            f"⬅️ Обратно: {_transport_name(inbound)} · <b>{_money(value)}</b> · "
            f"{_duration(inbound.get('duration_min'))}"
        )
    else:
        complete = False
        lines.append("⬅️ Обратно: вариант не получен")

    if hotel:
        value = _hotel_price(hotel)
        total += value or 0
        lines.append(
            f"🏨 {html.escape(str(hotel.get('name') or 'Отель'))}: "
            f"<b>{_money(value)}</b> за всё проживание"
        )
    else:
        complete = False
        lines.append("🏨 Отель: вариант не получен")

    lines.append("")
    if complete:
        lines.append(f"💰 <b>Ориентировочный минимум: {_money(total)}</b>")
        lines.append("Это сумма трёх отдельных бронирований: туда + обратно + отель.")
    else:
        lines.append("Часть компонентов не получена, поэтому общий бюджет не считаю.")

    lines.append("⚠️ Цены и наличие могут измениться до оформления.")
    return "\n".join(lines)


def _transport_keyboard(key: str, variants: list[dict], summary: dict | None = None) -> InlineKeyboardMarkup:
    rows = []
    for i, item in enumerate(variants):
        label = f"{i + 1}. {_transport_name(item)} · {_money(_price(item))}"
        url = _item_url(item)
        from bot.services.travel_checkout import mode_of
        if url or item.get("checkout_ref") or mode_of(item):
            rows.append([InlineKeyboardButton(text=label, callback_data=f"travelbuy:{key}:{i}")])
    modes = {("railway" if item.get("transport") == "rail" else item.get("transport")) for item in variants}
    modes.update(mode for mode, info in (summary or {}).items() if isinstance(info, dict) and info.get("count"))
    for mode in ("railway", "bus", "etrain"):
        if mode in modes:
            rows.append([InlineKeyboardButton(text=f"🔔 Следить: {TRANSPORT_LABELS[mode]}", callback_data=f"groundwatch:{key}:{mode}")])
    rows.append([InlineKeyboardButton(text="🧭 Новый поиск", callback_data="travel:start")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _hotel_keyboard(key: str, hotels: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for i, item in enumerate(hotels):
        label = f"{i + 1}. {str(item.get('name') or 'Отель')[:28]} · {_money(_hotel_price(item))}"
        url = _item_url(item)
        if url:
            rows.append([InlineKeyboardButton(text=label, url=url)])
        elif item.get("checkout_ref"):
            rows.append([InlineKeyboardButton(text=label, callback_data=f"travelbuy:{key}:{i}")])
    rows.append([InlineKeyboardButton(text="🧭 Новый поиск", callback_data="travel:start")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _trip_keyboard(key: str, outbound: dict | None, inbound: dict | None, hotel: dict | None) -> InlineKeyboardMarkup:
    from bot.services.travel_checkout import mode_of
    rows = []
    items = [outbound, inbound, hotel]
    labels = ["➡️ Оформить туда", "⬅️ Оформить обратно", "🏨 Открыть отель"]
    for index, (label, item) in enumerate(zip(labels, items)):
        if not item:
            continue
        url = _item_url(item)
        if url and index==2:
            rows.append([InlineKeyboardButton(text=label, url=url)])
        elif url or item.get("checkout_ref") or (index < 2 and mode_of(item)):
            rows.append([InlineKeyboardButton(text=label, callback_data=f"travelbuy:{key}:{index}")])
    for index, item in enumerate((outbound, inbound)):
        if item and item.get("transport") in {"railway", "rail", "bus", "etrain"}:
            direction = "туда" if index == 0 else "обратно"
            rows.append([InlineKeyboardButton(text=f"🔔 Следить {direction}: {_transport_name(item)}", callback_data=f"groundwatch:{key}:leg{index}")])
    rows.append([InlineKeyboardButton(text="🧭 Новый расчёт", callback_data="travel:start")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _transport_name(item: dict) -> str:
    from bot.services.travel_checkout import mode_of
    return TRANSPORT_LABELS.get(mode_of(item), "🧭 Транспорт")


def _price(item: dict) -> float | None:
    try:
        info = item.get("price") or {}
        if info.get("currency") not in (None, "RUB"):
            return None
        raw = info.get("amount")
        if isinstance(raw, bool):
            return None
        value = float(raw)
        return value if math.isfinite(value) and value > 0 else None
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None


def _hotel_price(item: dict) -> float | None:
    try:
        info = (item.get("best_offer") or {}).get("price") or {}
        if info.get("currency") not in (None, "RUB"):
            return None
        value = float(info.get("amount"))
        return value if math.isfinite(value) and value > 0 else None
    except (TypeError, ValueError, AttributeError):
        return None


def _item_url(item: dict) -> str | None:
    best = item.get("best_offer")
    best = best if isinstance(best, dict) else {}
    ref = item.get("checkout_ref")
    ref = ref if isinstance(ref, dict) else {}
    for value in (item.get("checkout_url"), best.get("checkout_url"),
                  item.get("search_results_url"), ref.get("fallback_url")):
        url = _ground_url(value)
        if url:
            return url
    return None


def _money(value: float | int | None) -> str:
    if value is None:
        return "цена не указана"
    return f"{float(value):,.0f} ₽".replace(",", " ")


def _duration(value: int | float | None) -> str:
    if value is None:
        return "время не указано"
    minutes = int(value)
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours} ч {mins} мин"
    if hours:
        return f"{hours} ч"
    return f"{mins} мин"


def _duration_value(item: dict) -> int:
    try:
        return int(item.get("duration_min") or 10**9)
    except (TypeError, ValueError):
        return 10**9


def _fmt_time(value: str | None) -> str:
    if not value:
        return "время не указано"
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).strftime("%H:%M")
    except ValueError:
        return str(value)


def _fmt_date(value: str) -> str:
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").strftime("%d.%m.%Y")
    except (ValueError, TypeError):
        return str(value)


def _date_after(later: str | None, earlier: str | None) -> bool:
    try:
        return datetime.strptime(later, "%Y-%m-%d").date() > datetime.strptime(earlier, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return False


def _nights(check_in: str, check_out: str) -> int:
    try:
        start = datetime.strptime(check_in, "%Y-%m-%d").date()
        end = datetime.strptime(check_out, "%Y-%m-%d").date()
        return max(1, (end - start).days)
    except ValueError:
        return 1


# Dedicated searches use the product-specific APIs; compare remains a separate flow.
GROUND_MODES = {"railway": "🚆 Поезд", "bus": "🚌 Автобус", "etrain": "🚉 Электричка"}
GROUND_PAGE_SIZE = 5


def transport_picker_keyboard(history=False):
    prefix = "groundhistory" if history else "transportpick"
    buttons = [[InlineKeyboardButton(text=GROUND_MODES[mode], callback_data=f"{prefix}:{mode}")] for mode in GROUND_MODES]
    if not history:
        buttons.insert(0,[InlineKeyboardButton(text="✈️ Самолёт",callback_data="transportpick:avia")])
        buttons.append([InlineKeyboardButton(text="🚦 Сравнить транспорт",callback_data="travel:compare")])
    else:
        buttons.append([InlineKeyboardButton(text="✈️ История авиапоиска",callback_data="menu:history")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def start_transport_picker(message: Message, state: FSMContext):
    await state.clear()
    if getattr(getattr(message,"chat",None),"type",None)!="private":
        await message.answer("Для выбора транспорта и личной истории откройте личный чат с ботом. В группе доступен обычный inline-поиск.")
        return
    await message.answer("<b>🔍 Найти билеты</b>\n\nВыберите вид транспорта:", reply_markup=transport_picker_keyboard())


def _private_callback(callback):
    return bool(callback.message and callback.message.chat.type == "private" and callback.message.chat.id == callback.from_user.id)


@router.callback_query(F.data.startswith("transportpick:"))
async def select_transport(callback: CallbackQuery, state: FSMContext):
    mode=(callback.data or "").split(":")[-1]
    if not _private_callback(callback) or mode not in {*GROUND_MODES,"avia"}:
        await callback.answer("Откройте поиск в личном чате.",show_alert=True)
        return
    await callback.answer()
    if mode=="avia":
        from bot.handlers.search import cmd_search
        await cmd_search(callback.message,state,owner_id=callback.from_user.id)
    else:
        await start_ground(callback.message,state,mode,callback.from_user.id)


@router.callback_query(F.data == "groundhistory:open")
async def open_ground_history(callback: CallbackQuery, state: FSMContext):
    if not _private_callback(callback):
        await callback.answer("История доступна только в личном чате.",show_alert=True)
        return
    await state.clear()
    await callback.answer()
    await callback.message.edit_text("<b>📜 История наземного транспорта</b>\nВыберите вид транспорта:",reply_markup=transport_picker_keyboard(history=True))


@router.callback_query(F.data.startswith("groundhistory:"))
async def ground_history_mode(callback: CallbackQuery, state: FSMContext):
    mode=(callback.data or "").split(":")[-1]
    if not _private_callback(callback) or mode not in GROUND_MODES:
        await callback.answer("История недоступна.",show_alert=True)
        return
    await callback.answer()
    await start_ground(callback.message,state,mode,callback.from_user.id,history=True)


async def start_ground(message: Message, state: FSMContext, mode: str, owner: int, *, history=False, page=0, edit=False):
    await state.clear()
    await state.set_state(GroundSearchStates.choosing_origin)
    try:
        routes=await get_ground_routes(owner,mode,limit=6 if history else 5,offset=page*5 if history else 0)
    except Exception:
        logger.warning("Ground route history unavailable; details suppressed")
        routes=[]
    nonce=token_urlsafe(7)
    await state.update_data(ground_mode=mode,ground_owner=owner,ground_nonce=nonce,ground_routes=[list(r) for r in routes[:5]],ground_history=history,ground_page=page)
    rows=[[InlineKeyboardButton(text=f"{a[:28]} → {b[:28]}",callback_data=f"groundroute:{nonce}:{i}")] for i,(a,b) in enumerate(routes[:5])]
    if history:
        nav=[]
        if page>0: nav.append(InlineKeyboardButton(text="← Новее",callback_data=f"groundroute:{nonce}:prev"))
        if len(routes)>5: nav.append(InlineKeyboardButton(text="Старее →",callback_data=f"groundroute:{nonce}:next"))
        if nav: rows.append(nav)
    rows.append([InlineKeyboardButton(text="➕ Новый маршрут",callback_data=f"groundroute:{nonce}:new")])
    if not history: rows.append([InlineKeyboardButton(text="📜 История маршрутов",callback_data=f"groundhistory:{mode}")])
    prompt=f"<b>{GROUND_MODES[mode]}</b>\n\n"
    if routes: prompt+="Выберите недавний маршрут или введите город / станцию отправления."
    else: prompt+="Введите город или станцию отправления."
    if history: prompt+=f"\nСтраница {page+1}"
    if edit:
        await message.edit_text(prompt,reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    else:
        await message.answer(prompt,reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("groundroute:"))
async def ground_route_pick(callback: CallbackQuery,state: FSMContext):
    data=await state.get_data()
    parts=(callback.data or "").split(":")
    if (not _private_callback(callback) or len(parts)!=3 or await state.get_state()!=GroundSearchStates.choosing_origin.state or
        data.get("ground_nonce")!=parts[1] or data.get("ground_owner")!=callback.from_user.id or data.get("ground_mode") not in GROUND_MODES):
        await callback.answer("Выбор устарел. Начните новый поиск.",show_alert=True)
        return
    action=parts[2]
    if action in {"prev","next"} and data.get("ground_history"):
        page=max(0,data.get("ground_page",0)+(1 if action=="next" else -1))
        await callback.answer()
        await start_ground(callback.message,state,data["ground_mode"],callback.from_user.id,history=True,page=page,edit=True)
        return
    if action=="new":
        await state.update_data(ground_nonce=None,ground_routes=[])
        await callback.answer()
        await callback.message.edit_text("Введите город или станцию отправления:",reply_markup=None)
        return
    routes=data.get("ground_routes") or []
    if not action.isascii() or not action.isdigit() or len(action)!=1 or int(action)>=len(routes):
        await callback.answer("Маршрут недоступен.",show_alert=True)
        return
    origin,destination=routes[int(action)]
    await state.update_data(ground_origin=origin,ground_destination=destination,ground_nonce=None,ground_routes=[],ground_from_history=True)
    await callback.answer()
    await ground_calendar(callback.message,state,edit=True)


def _ground_place(value):
    clean=" ".join((value or "").split())
    return clean if 1<=len(clean)<=120 and not clean.startswith("/") else None


@router.message(GroundSearchStates.choosing_origin,F.text)
async def ground_origin(message: Message,state: FSMContext):
    value=_ground_place(message.text)
    if not value:
        await message.answer("Введите название города или станции (до 120 символов).")
        return
    await state.update_data(ground_origin=value,ground_nonce=None,ground_routes=[],ground_from_history=False)
    await state.set_state(GroundSearchStates.choosing_destination)
    await message.answer("Введите город или станцию назначения:",reply_markup=search_input_keyboard())


@router.message(GroundSearchStates.choosing_destination,F.text)
async def ground_destination(message: Message,state: FSMContext):
    value=_ground_place(message.text)
    data=await state.get_data()
    if not value or value.casefold()==str(data.get("ground_origin","")).casefold():
        await message.answer("Введите другой город или станцию назначения.")
        return
    await state.update_data(ground_destination=value)
    await ground_calendar(message,state)


async def ground_calendar(message: Message,state: FSMContext,*,edit=False):
    data=await state.get_data()
    await state.set_state(GroundSearchStates.choosing_date)
    text=f"<b>{html.escape(data['ground_origin'])} → {html.escape(data['ground_destination'])}</b>\nВыберите дату поездки:"
    if edit:
        await message.edit_text(text,reply_markup=calendar_keyboard("ground"))
        card=message
    else:
        card=await message.answer(text,reply_markup=calendar_keyboard("ground"))
    await state.update_data(ground_calendar_id=getattr(card,"message_id",None))


async def back_ground(message: Message,state: FSMContext,current):
    if current not in {GroundSearchStates.choosing_origin.state,GroundSearchStates.choosing_destination.state,GroundSearchStates.choosing_date.state}: return False
    data=await state.get_data()
    if current==GroundSearchStates.choosing_origin.state or data.get("ground_mode") not in GROUND_MODES:
        await start_transport_picker(message,state)
    elif current==GroundSearchStates.choosing_destination.state or data.get("ground_from_history"):
        await start_ground(message,state,data["ground_mode"],message.from_user.id)
    else:
        await state.set_state(GroundSearchStates.choosing_destination)
        await state.update_data(ground_calendar_id=None)
        await message.answer("Введите город или станцию назначения:",reply_markup=search_input_keyboard())
    return True


def _ground_day(value):
    try:
        day=date.fromisoformat(value)
        return day.isoformat() if day>=date.today() else None
    except (ValueError,TypeError):
        return None


@router.callback_query(F.data.startswith("caldate:ground:"))
async def ground_date_callback(callback: CallbackQuery,state: FSMContext):
    data=await state.get_data()
    day=_ground_day((callback.data or "").split(":")[-1])
    if (not _private_callback(callback) or await state.get_state()!=GroundSearchStates.choosing_date.state or
        data.get("ground_owner")!=callback.from_user.id or data.get("ground_mode") not in GROUND_MODES or
        data.get("ground_calendar_id")!=getattr(callback.message,"message_id",None) or not day or not data.get("ground_origin") or not data.get("ground_destination")):
        await callback.answer("Календарь устарел или дата недоступна.",show_alert=True)
        return
    await callback.answer()
    await start_party_search(callback.message,state,data["ground_mode"],data["ground_origin"],data["ground_destination"],day,callback.from_user.id,edit=True)


@router.message(GroundSearchStates.choosing_date,F.text)
async def ground_date_text(message: Message,state: FSMContext):
    day=_ground_day(_parse_date(message.text.strip()))
    if not day:
        await message.answer("Введите дату не раньше сегодняшней, например 15.12.")
        return
    data=await state.get_data()
    if data.get("ground_owner")!=message.from_user.id or data.get("ground_mode") not in GROUND_MODES or not data.get("ground_origin") or not data.get("ground_destination"):
        await start_transport_picker(message,state)
        return
    await start_party_search(message,state,data["ground_mode"],data["ground_origin"],data["ground_destination"],day,message.from_user.id)


def _ground_url(value):
    if not isinstance(value,str) or "\\" in value or any(c.isspace() or ord(c)<32 for c in value): return None
    try:
        u=urlparse(value)
        host=(u.hostname or "").lower()
        if u.scheme=="https" and (host=="tutu.ru" or host.endswith(".tutu.ru")) and not u.username and not u.password and u.port in (None,443): return value
    except ValueError: pass
    return None


def _ground_datetime(value):
    # Local date and clock time from provider, not the bot server's time zone.
    try:
        stamp=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        return stamp.strftime("%d.%m %H:%M")
    except (ValueError,TypeError):
        return "время не указано"


def _ground_label(value):
    if isinstance(value,dict):
        value=value.get("name") or value.get("station_name") or value.get("city_name") or value.get("city")
    return html.escape(str(value)[:100]) if isinstance(value,str) and value else "не указано"


def _ground_card(key,payload):
    meta=payload["meta"]
    mode=meta["mode"]
    party=meta.get("party") or {"adults":1,"children":0,"infants":0}
    lines=[f"<b>{GROUND_MODES[mode]} · {html.escape(meta['origin'])} → {html.escape(meta['destination'])}</b>",f"📅 {_fmt_date(meta['departure_date'])} · стр. {meta['page']}",_party_text(mode,party),""]
    if mode=="railway": lines.append("Цены из выдачи Туту; стоимость детского тарифа и всей группы уточняйте при выборе мест.")
    elif mode=="bus":
        lines.append("Цены за всю выбранную группу.")
        if party["children"]:
            lines.append("Возрастные условия детского тарифа зависят от перевозчика. Проверьте их перед оформлением с профилем.")
    else: lines.append("Цены за один билет, не за всю группу.")
    rows=[]
    details=[]
    actions=[]
    selected_rail = bool(meta.get("selected_rail"))
    from bot.handlers.rail_seats import rail_selection_refs
    for i,item in enumerate(payload["offers"]):
        segments=[s for leg in item.get("legs") or [] if isinstance(leg,dict) for s in leg.get("segments") or [] if isinstance(s,dict)]
        first=segments[0] if segments else {}
        last=segments[-1] if segments else {}
        dep=first.get("departure_at") or item.get("departure_at")
        arr=last.get("arrival_at") or item.get("arrival_at")
        price=_price(item)
        number=first.get("voyage_no") or first.get("train_number") or item.get("number")
        carrier=_ground_label(first.get("carrier") or item.get("carrier"))
        time=f"{html.escape(_ground_datetime(dep))} → {html.escape(_ground_datetime(arr))}"
        leg_from=next((leg.get("from") for leg in item.get("legs") or [] if isinstance(leg,dict)),None)
        leg_to=next((leg.get("to") for leg in reversed(item.get("legs") or []) if isinstance(leg,dict)),None)
        price_text = ("цена не указана" if price is None else
                      f"{price:,.2f} ₽".replace(",", " ") if price % 1 else _money(price))
        lines.extend([f"<b>{i+1}. {time} · {price_text}</b>",f"{_ground_label(first.get('from') or leg_from)} → {_ground_label(last.get('to') or leg_to)}",f"{_ground_label(number)} · {carrier}",""])
        url=_ground_url(item.get("checkout_url")) or _ground_url(item.get("search_results_url"))
        rail_ready = mode=="railway" and rail_selection_refs(item)
        if rail_ready and not selected_rail:
            details.append(InlineKeyboardButton(text=str(i+1),callback_data=f"groundview:{key}:{i}"))
            actions.append(InlineKeyboardButton(text=f"{i+1} · Места",callback_data=f"railopen:{key}:{i}",style="success"))
            continue
        if rail_ready:
            rows.append([InlineKeyboardButton(text="Выбрать вагон и места",callback_data=f"railopen:{key}:{i}")])
        if selected_rail:
            if item.get("checkout_ref") or url:
                rows.append([InlineKeyboardButton(text="Оформить на сайте Туту", callback_data=f"groundsite:{key}:{i}")])
            continue
        details.append(InlineKeyboardButton(text=str(i+1),callback_data=f"groundview:{key}:{i}"))
        if item.get("checkout_ref") or url:
            label="Расписание" if mode=="etrain" else "Купить" if item.get("checkout_ref") else "Проверить"
            actions.append(InlineKeyboardButton(text=f"{i+1} · {label}",callback_data=f"groundbuy:{key}:{i}",style="success"))
    if not payload["offers"]: lines.append("В полученной выдаче нет подтверждённых вариантов для выбранного состава.")
    if selected_rail:
        lines.append("Выберите вагон и места, затем проверьте пассажиров в защищённой форме. Цена уточняется при выборе мест.")
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)
    if len(details)==1:
        details[0].text="Подробнее"
        if actions:
            actions[0].text=actions[0].text.split(" · ",1)[-1]
    if actions:
        rows.extend(actions[i:i+2] for i in range(0,len(actions),2))
    if details:
        if len(details)>1:
            lines.append("Подробнее — выберите номер рейса.")
        rows.extend(details[i:i+5] for i in range(0,len(details),5))
    nav=[]
    if meta["page"]>1: nav.append(InlineKeyboardButton(text="← Назад",callback_data=f"groundpage:{key}:prev"))
    if meta["has_next"]: nav.append(InlineKeyboardButton(text="Далее →",callback_data=f"groundpage:{key}:next"))
    if nav: rows.append(nav)
    if len(payload["offers"])>1 or meta["page"]>1 or meta["has_next"]:
        rows.append([InlineKeyboardButton(text="По цене",callback_data=f"groundpage:{key}:price",style="primary" if meta.get("sort")=="price_asc" else None),InlineKeyboardButton(text="По времени в пути",callback_data=f"groundpage:{key}:duration",style="primary" if meta.get("sort")=="duration_asc" else None)])
    if sum(party.values())==1:
        rows.append([InlineKeyboardButton(text="🔔 Следить за ценой",callback_data=f"groundwatch:{key}:{mode}")])
    rows.append([InlineKeyboardButton(text="🔍 Новый поиск",callback_data="menu:search")])
    lines.append("Ссылка ведёт к расписанию, не к оплате." if mode=="etrain" else "Цена и наличие проверяются на Туту. Оформление с профилем доступно для поддерживаемых билетов.")
    return "\n".join(lines),InlineKeyboardMarkup(inline_keyboard=rows)


async def run_ground(message,mode,origin,destination,day,owner,*,edit=False,page=1,sort="price_asc",save=True,party=None):
    party=party if party is not None else {"adults":1,"children":0,"infants":0}
    if mode not in GROUND_MODES or not _ground_day(day) or not _party_valid(mode,party): return
    prompt=f"🔎 Ищу: {html.escape(origin)} → {html.escape(destination)}…"
    if edit:
        status=message
        await status.edit_text(prompt,reply_markup=None)
    else: status=await message.answer(prompt)
    try:
        from bot.services.search_orchestrator import ticket_context, live_tickets
        ctx = ticket_context(owner, getattr(message.chat, "id", None), mode, origin, destination, day, party)
        raw = await live_tickets(ctx, tutu_mcp, page=page, page_size=GROUND_PAGE_SIZE, sort=sort)
        items=raw.get("offers")
        if not isinstance(items,list): raise ValueError("Unexpected search response")
        offers=[item for item in items if isinstance(item,dict)][:GROUND_PAGE_SIZE]
        if mode=="bus" and sum(party.values())>1:
            def matching_bus(item):
                ref=item.get("checkout_ref") or {}
                return isinstance(ref,dict) and (ref.get("passengers"),ref.get("passengers_adult"),ref.get("passengers_child"))==(sum(party.values()),party["adults"],party["children"])
            offers=[item for item in offers if matching_bus(item)]
        meta=raw.get("meta") or {}
        # The provider paginates. A full page may have a successor; do not claim a total without metadata.
        has_next=len(items)>=GROUND_PAGE_SIZE
        if isinstance(meta.get("has_more"),bool): has_next=meta["has_more"]
        elif isinstance(meta.get("has_next"),bool): has_next=meta["has_next"]
        data={"offers":offers,"meta":{"kind":"multitransport","owner_id":owner,"chat_id":getattr(message.chat,"id",None),"mode":mode,"origin":origin,"destination":destination,"departure_date":day,"page":page,"sort":sort,"has_next":has_next,"party":party,"message_id":getattr(status,"message_id",None),"watch_modes":[mode] if sum(party.values())==1 else []}}
        key=tutu_search_cache.put(data)
        text,markup=_ground_card(key,data)
        await status.edit_text(text,reply_markup=markup,disable_web_page_preview=True)
        if save and message.chat.type=="private" and message.chat.id==owner:
            try:
                await save_ground_route(owner,mode,origin,destination)
            except Exception:
                logger.warning("Could not save ground route history; results retained")
    except Exception:
        logger.warning("Ground search failed; details suppressed")
        await status.edit_text("Не удалось получить результаты Туту. Повторите поиск.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Новый поиск",callback_data="menu:search")]]))


def _owned_ground(callback,key):
    if not _private_callback(callback): return None
    data=tutu_search_cache.get(key)
    meta=(data or {}).get("meta") or {}
    message_id=meta.get("message_id")
    markup=getattr(callback.message,"reply_markup",None)
    if markup is not None and not any(b.callback_data==callback.data for row in markup.inline_keyboard for b in row):
        return None
    return data if (meta.get("owner_id")==callback.from_user.id and meta.get("chat_id")==callback.message.chat.id
                    and meta.get("mode") in GROUND_MODES and
                    (message_id is None or message_id==getattr(callback.message,"message_id",None))) else None


@router.callback_query(F.data.startswith("groundpage:"))
async def ground_page(callback: CallbackQuery):
    parts=(callback.data or "").split(":")
    data=_owned_ground(callback,parts[1]) if len(parts)==3 else None
    if not data or data["meta"].get("selected_rail") or parts[2] not in {"prev","next","price","duration"}:
        await callback.answer("Результаты устарели. Повторите поиск.",show_alert=True)
        return
    meta=data["meta"]; action=parts[2]
    if action=="next" and not meta["has_next"] or action=="prev" and meta["page"]<=1:
        await callback.answer("Страница недоступна.",show_alert=True)
        return
    page=meta["page"]+(1 if action=="next" else -1) if action in {"prev","next"} else 1
    sort={"price":"price_asc","duration":"duration_asc"}.get(action,meta["sort"])
    if not _ground_day(meta["departure_date"]):
        await callback.answer("Дата поездки прошла. Начните новый поиск.",show_alert=True)
        return
    await callback.answer()
    tutu_search_cache.discard(parts[1])
    await run_ground(callback.message,meta["mode"],meta["origin"],meta["destination"],meta["departure_date"],callback.from_user.id,edit=True,page=page,sort=sort,save=False,party=meta.get("party"))


@router.callback_query(F.data.startswith("groundbuy:"))
async def ground_buy(callback: CallbackQuery):
    parts=(callback.data or "").split(":")
    data=_owned_ground(callback,parts[1]) if len(parts)==3 else None
    if not data or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2])!=1 or int(parts[2])>=len(data["offers"]):
        await callback.answer("Предложение устарело. Повторите поиск.",show_alert=True)
        return
    if not _ground_day(data["meta"]["departure_date"]):
        await callback.answer("Дата поездки прошла. Начните новый поиск.",show_alert=True)
        return
    item=data["offers"][int(parts[2])]
    await callback.answer()
    if data["meta"]["mode"] == "railway" and await _open_rail_checkout(callback, item, data["meta"]):
        return
    if await _open_bus_profile(callback, data, item, parts[1], parts[2]):
        return
    await _ground_site_link(callback,data,item)


async def _open_rail_checkout(callback, item, meta):
    """Reuse the existing seat selector with a single selected train, not a new search."""
    from bot.handlers.rail_seats import rail_selection_refs
    if not _private_callback(callback) or not rail_selection_refs(item):
        return False
    from bot.services.travel_checkout import valid_date
    if not valid_date(item, meta.get("departure_date")):
        return False
    data = {"offers": [item], "meta": {**meta, "kind": "multitransport", "mode": "railway",
            "owner_id": callback.from_user.id, "chat_id": callback.message.chat.id,
            "page": 1, "sort": "price_asc", "has_next": False, "watch_modes": [],
            "selected_rail": True, "message_id": None}}
    key = tutu_search_cache.put(data)
    try:
        text, markup = _ground_card(key, data)
        sent = await callback.message.answer(text, reply_markup=markup, disable_web_page_preview=True)
        data["meta"]["message_id"] = sent.message_id
    except Exception:
        tutu_search_cache.discard(key)
        logger.warning("Could not display selected train; details suppressed")
        await callback.message.answer("Не удалось открыть выбранный поезд. Повторите действие.")
    return True


async def _open_bus_profile(callback, data, item, key, index):
    if _private_callback(callback) and data["meta"]["mode"]=="bus":
        try:
            from bot.services.ground_booking import bus_payload
            from bot.services.passenger_profile_store import create_web_launch
            from bot.config import PASSENGER_WEBAPP_URL
            from aiogram.types import WebAppInfo
            from urllib.parse import quote
            payload=bus_payload(item,data["meta"])
        except (ValueError, KeyError, TypeError, AttributeError):
            return False
        if payload.get("family_bus"):
            from bot.services.ground_booking import refresh_bus
            try:
                fresh_ref=await refresh_bus(payload,tutu_mcp)
                payload["checkout_ref"]=fresh_ref
            except Exception:
                logger.warning("Family bus offer no longer verified; details suppressed")
                await callback.message.answer("Не удалось подтвердить выбранный автобус, состав группы и цену. Повторите поиск.")
                await _travel_site_link(callback,item,"bus",data["meta"],verified=False)
                return True
        try:
            token=await create_web_launch(callback.from_user.id,"booking",payload=payload)
        except Exception:
            logger.warning("Bus profile launch unavailable; details suppressed")
            await callback.message.answer("Не удалось открыть защищённую форму. Проверьте предыдущий заказ или повторите поиск позже.")
            return True
        try:
            await callback.message.answer(
                ("Выберите взрослых и детей из профиля. Условия детского тарифа проверьте у перевозчика; итоговую сумму — перед оплатой. "
                 if payload.get("family_bus") else "Проверьте пассажиров и рейс в защищённой форме. ")
                + "Автооформление автобуса не выбирает конкретное место; для выбора места откройте сайт Туту.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Оформить с профилем",web_app=WebAppInfo(url=f"{PASSENGER_WEBAPP_URL}/#token={quote(token,safe='')}"))],
                    [InlineKeyboardButton(text="Оформить на сайте",callback_data=f"groundsite:{key}:{index}")],
                ]))
            return True
        except Exception:
            logger.warning("Could not display protected bus form; details suppressed")
            return True
    return False


async def _ground_site_link(callback,data,item):
    # Revalidate child-fare searches before handing off; do not infer age rules.
    meta=data["meta"]
    mode=meta["mode"]
    if mode=="bus" and (meta.get("party") or {}).get("children",0)>0:
        from bot.services.ground_booking import refresh_family_bus
        try:
            fresh=await refresh_family_bus(item,meta,tutu_mcp)
        except Exception:
            logger.warning("Family bus offer could not be verified; details suppressed")
            await callback.message.answer("Не удалось подтвердить выбранный автобус, состав группы и цену. Повторите поиск; другой рейс не подставляю.")
            await _travel_site_link(callback,item,mode,meta,verified=False)
            return
        await _travel_site_link(callback,fresh,mode,meta)
        return
    await _travel_site_link(callback,item,mode,meta)


@router.callback_query(F.data.startswith("groundsite:"))
async def ground_site(callback: CallbackQuery):
    parts=(callback.data or "").split(":")
    data=tutu_search_cache.get(parts[1]) if len(parts)==3 else None
    meta=(data or {}).get("meta") or {}
    markup=getattr(callback.message,"reply_markup",None)
    if not data or not _private_callback(callback) or meta.get("owner_id")!=callback.from_user.id or meta.get("chat_id")!=callback.message.chat.id or meta.get("mode") not in ("bus", "railway") or (meta.get("mode") == "railway" and meta.get("message_id") != callback.message.message_id) or not _ground_day(meta.get("departure_date")) or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2])!=1 or int(parts[2])>=len(data["offers"]) or not markup or not any(b.callback_data==callback.data for row in markup.inline_keyboard for b in row):
        await callback.answer("Предложение устарело.",show_alert=True)
        return
    item=data["offers"][int(parts[2])]
    from bot.services.travel_checkout import valid_date
    if not valid_date(item, meta.get("departure_date")):
        await callback.answer("Рейс устарел. Повторите поиск.",show_alert=True)
        return
    await callback.answer()
    await _ground_site_link(callback,data,item)


# Keep counts, not passport details, in Telegram FSM and search cache.
def _party_valid(mode, party):
    if not isinstance(party,dict) or set(party)!={"adults","children","infants"} or any(type(v) is not int or v<0 for v in party.values()):
        return False
    a,c,i=(party[k] for k in ("adults","children","infants"))
    if not 1<=a or sum(party.values())> (8 if mode=="bus" else 9):
        return False
    if mode=="avia": return i<=a
    if mode=="bus": return i==0
    return mode in {"railway","etrain"} and c==i==0


def _party_text(mode,party):
    a,c,i=(party[k] for k in ("adults","children","infants"))
    if mode=="railway": return f"Мест по взрослому тарифу: {a}"
    if mode=="etrain": return f"Пассажиров: {a} · тариф за один билет"
    return f"Взрослых: {a} · детей: {c}"+(f" · младенцев: {i}" if mode=="avia" else "")


def _party_card(data):
    mode,party,nonce=data["party_mode"],data["party_counts"],data["party_nonce"]
    labels={"adults":"Взрослые (12+)" if mode=="avia" else "Взрослые" if mode=="bus" else "Места" if mode=="railway" else "Пассажиры","children":"Дети (2–11)" if mode=="avia" else "Детский тариф","infants":"Младенцы (до 2)"}
    keys=("adults","children","infants") if mode=="avia" else ("adults","children") if mode=="bus" else ("adults",)
    rows=[]
    for field in keys:
        rows.append([InlineKeyboardButton(text="−",callback_data=f"party:{nonce}:{field}:minus"),
                     InlineKeyboardButton(text=f"{labels[field]}: {party[field]}",callback_data="calnoop"),
                     InlineKeyboardButton(text="+",callback_data=f"party:{nonce}:{field}:plus")])
    if data.get("party_token"):
        from bot.config import PASSENGER_WEBAPP_URL
        from aiogram.types import WebAppInfo
        rows.append([InlineKeyboardButton(text="🔐 Выбрать сохранённых пассажиров",web_app=WebAppInfo(url=f"{PASSENGER_WEBAPP_URL}/#token={data['party_token']}"))])
        rows.append([InlineKeyboardButton(text="✓ Применить выбор",callback_data=f"party:{nonce}:apply"),
                     InlineKeyboardButton(text="Открыть заново",callback_data=f"party:{nonce}:saved")])
        rows.append([InlineKeyboardButton(text="Ввести количество вручную",callback_data=f"party:{nonce}:manual")])
    else:
        rows.append([InlineKeyboardButton(text="👥 Из сохранённых профилей",callback_data=f"party:{nonce}:saved")])
    if not data.get("party_token"):
        rows.append([InlineKeyboardButton(text=f"🔍 Найти · {sum(party.values())} пасс.",callback_data=f"party:{nonce}:go")])
    rows.append([InlineKeyboardButton(text="⬅️ К оповещениям",callback_data="sublist:open") if data.get("party_source")=="alert" else InlineKeyboardButton(text="⬅️ Изменить дату",callback_data=f"party:{nonce}:back")])
    note={"avia":"Возраст на дату вылета. Младенец без отдельного места; максимум один на взрослого. Лимит поиска бота — 9 человек.",
          "bus":"Детский тариф зависит от перевозчика и возраста на дату поездки. Каждый ребёнок занимает место. До 8 мест.",
          "railway":"API поиска принимает число взрослых мест. Детские тарифы и места без отдельного места уточняются при выборе вагона на Туту.",
          "etrain":"API возвращает расписание и цену одного билета, не проверяет наличие мест для группы. Количество — для вашей поездки."}[mode]
    if data.get("party_token"): note+="\nОткройте защищённую форму, отметьте людей, затем нажмите «Применить выбор»."
    if data.get("party_applied") and mode=="bus": note+="\nУкажите количество детских тарифов вручную: уменьшите число взрослых и добавьте детей, если перевозчик допускает такой тариф."
    if data.get("party_date_changed"): note+="\nДата изменилась: проверьте возрастные категории или выберите сохранённых пассажиров заново."
    if mode=="avia" and data.get("party_direct_only"):
        note+="\nНа выбранную дату — только прямые рейсы."
    dates=_fmt_date(data["party_day"])
    if data.get("party_return_day"):
        dates+=f" · обратно {_fmt_date(data['party_return_day'])}"
    if data.get("party_source")=="alert":
        note+="\nЦена в оповещении — за одного взрослого; актуальные варианты и цену проверим заново."
    text=f"<b>{html.escape(data['party_origin'])} → {html.escape(data['party_destination'])}</b>\n📅 {dates}\n\n<b>Кто поедет?</b>\n{note}"
    return text,InlineKeyboardMarkup(inline_keyboard=rows)


async def start_party_search(message,state,mode,origin,destination,day,owner,*,edit=False,source="search",direct_only=False,return_day=None):
    if (mode not in {*GROUND_MODES,"avia"} or not _ground_day(day)
            or (return_day is not None and (mode!="avia" or source!="alert" or not _ground_day(return_day) or return_day<day))):
        await message.answer("Дата поездки недоступна. Выберите новую дату.")
        return
    old=await state.get_data()
    same_route=(old.get("party_mode"),old.get("party_origin"),old.get("party_destination"),old.get("party_owner"),old.get("party_source"))==(mode,origin,destination,owner,source)
    counts=old.get("party_counts") if same_route and _party_valid(mode,old.get("party_counts")) else {"adults":1,"children":0,"infants":0}
    changed_date=bool(same_route and mode=="avia" and (old.get("party_date_changed") or (old.get("party_applied") and old.get("party_day")!=day)))
    await state.update_data(party_mode=mode,party_origin=origin,party_destination=destination,party_day=day,party_owner=owner,party_source=source,
                            party_counts=counts,party_nonce=token_urlsafe(7),party_token=None,party_applied=bool(same_route and old.get("party_applied") and not changed_date),party_date_changed=changed_date,party_direct_only=bool(mode=="avia" and direct_only),party_return_day=return_day)
    await state.set_state(PartySearchStates.choosing_party)
    text,markup=_party_card(await state.get_data())
    if edit:
        from bot.services.ticket_presentation import replace_text
        card=await replace_text(message,text,reply_markup=markup)
    else: card=await message.answer(text,reply_markup=markup)
    await state.update_data(party_message_id=getattr(card,"message_id",None))


@router.callback_query(F.data.startswith("party:"))
async def change_party(callback: CallbackQuery,state: FSMContext):
    parts=(callback.data or "").split(":")
    data=await state.get_data()
    if (not _private_callback(callback) or len(parts) not in (3,4) or await state.get_state()!=PartySearchStates.choosing_party.state
        or data.get("party_nonce")!=parts[1] or data.get("party_owner")!=callback.from_user.id
        or data.get("party_message_id")!=getattr(callback.message,"message_id",None)
        or not _party_valid(data.get("party_mode"),data.get("party_counts"))):
        await callback.answer("Выбор устарел. Начните новый поиск.",show_alert=True)
        return
    mode=data["party_mode"]; party=data["party_counts"]
    if len(parts)==3 and parts[2] in {"saved","apply"}:
        from bot.services.passenger_profile_store import has_passenger_profile,create_web_launch,consume_party_counts
        if not _ground_day(data["party_day"]):
            await callback.answer("Дата поездки прошла.",show_alert=True)
            return
        try:
            if parts[2]=="saved":
                if not await has_passenger_profile(callback.from_user.id):
                    await callback.answer("Нет сохранённых пассажиров. Добавьте их в разделе «Пассажир» или задайте количество вручную.",show_alert=True)
                    return
                token=await create_web_launch(callback.from_user.id,"party",{"mode":mode,"day":data["party_day"]})
                await state.update_data(party_token=token)
            else:
                token=data.get("party_token")
                result=await consume_party_counts(callback.from_user.id,token,mode,data["party_day"]) if token else None
                if not _party_valid(mode,result):
                    await callback.answer("Выбор ещё не подтверждён, устарел или недоступен. Откройте форму либо задайте количество вручную.",show_alert=True)
                    return
                await state.update_data(party_counts=result,party_token=None,party_applied=True,party_date_changed=False)
        except Exception:
            logger.warning("Saved party selection unavailable; details suppressed")
            await callback.answer("Не удалось получить выбор. Можно задать количество вручную.",show_alert=True)
            return
        await callback.answer()
        text,markup=_party_card(await state.get_data())
        await callback.message.edit_text(text,reply_markup=markup)
        return
    if parts[2]=="manual" and len(parts)==3 and data.get("party_token"):
        await state.update_data(party_token=None)
        await callback.answer()
        text,markup=_party_card(await state.get_data())
        await callback.message.edit_text(text,reply_markup=markup)
        return
    if parts[2]=="back" and len(parts)==3:
        if data.get("party_source")=="alert":
            await callback.answer("Вернитесь к оповещениям.",show_alert=True)
            return
        await callback.answer()
        await party_back(callback.message,state,edit=True)
        return
    if parts[2]=="go" and len(parts)==3:
        if data.get("party_token"):
            await callback.answer("Примените выбор пассажиров или вернитесь к ручному вводу.",show_alert=True)
            return
        if data.get("party_date_changed"):
            # Explicitly accept the displayed counts only after reminding the
            # user that the previous profile-derived ages are no longer valid.
            await state.update_data(party_date_changed=False,party_applied=False)
            await callback.answer("Дата изменилась. Проверьте состав и нажмите поиск ещё раз либо выберите профили заново.",show_alert=True)
            text,markup=_party_card(await state.get_data())
            await callback.message.edit_text(text,reply_markup=markup)
            return
        if not _ground_day(data.get("party_day")):
            await callback.answer("Дата поездки прошла. Выберите новую.",show_alert=True)
            await party_back(callback.message,state,edit=True)
            return
        return_day=data.get("party_return_day")
        if return_day is not None and (mode!="avia" or data.get("party_source")!="alert" or not _ground_day(return_day) or return_day<data["party_day"]):
            await callback.answer("Обратная дата недоступна. Откройте оповещение заново.",show_alert=True)
            return
        await state.clear()
        await callback.answer()
        if mode=="avia" and data.get("party_source")=="alert":
            from bot.handlers.tutu import _run_tutu_search
            await callback.message.edit_text("Ищу актуальные билеты на Туту…",reply_markup=None)
            if not await _run_tutu_search(callback.message,data["party_origin"],data["party_destination"],data["party_day"],owner_id=callback.from_user.id,progress_message=callback.message,party=party,return_date=return_day,direct_only=bool(data.get("party_direct_only"))):
                await callback.message.edit_text("Туту не вернул подтверждённые предложения на выбранные даты и состав.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="К оповещениям",callback_data="sublist:open")]]))
        elif mode=="avia" and data.get("party_source")=="tutu":
            from bot.handlers.tutu import _run_tutu_search
            await callback.message.edit_text("Ищу билеты на Туту…",reply_markup=None)
            if not await _run_tutu_search(callback.message,data["party_origin"],data["party_destination"],data["party_day"],owner_id=callback.from_user.id,progress_message=callback.message,party=party):
                await callback.message.edit_text("Туту не вернул подтверждённые предложения на выбранный состав. Повторите поиск.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Новый поиск",callback_data="tutu:start")]]))
        elif mode=="avia":
            from bot.handlers.search import _do_search
            await _do_search(callback.message,data["party_origin"],data["party_destination"],data["party_day"],
                             owner_id=callback.from_user.id,replace=True,prefer_tutu=True,party=party,
                             **({"direct_only":True} if data.get("party_direct_only") else {}))
        else:
            await run_ground(callback.message,mode,data["party_origin"],data["party_destination"],data["party_day"],callback.from_user.id,edit=True,party=party)
        return
    if len(parts)!=4 or parts[2] not in party or parts[3] not in {"plus","minus"}:
        await callback.answer("Недоступное действие.",show_alert=True)
        return
    changed={**party,parts[2]:party[parts[2]]+(1 if parts[3]=="plus" else -1)}
    if not _party_valid(mode,changed):
        await callback.answer("Достигнут лимит или такой состав недоступен.",show_alert=True)
        return
    await state.update_data(party_counts=changed,party_token=None,party_applied=False,party_date_changed=False)
    await callback.answer()
    text,markup=_party_card(await state.get_data())
    await callback.message.edit_text(text,reply_markup=markup)


async def party_back(message,state,*,edit=False):
    data=await state.get_data()
    mode=data.get("party_mode")
    if mode=="avia" and data.get("party_source")=="tutu":
        from bot.states.search import TutuSearchStates
        await state.set_state(TutuSearchStates.choosing_date)
        await state.update_data(tutu_origin=data["party_origin"],tutu_destination=data["party_destination"])
        if edit:
            await message.edit_text("Выберите дату вылета:",reply_markup=calendar_keyboard("tutu"))
            card=message
        else:
            card=await message.answer("Выберите дату вылета:",reply_markup=calendar_keyboard("tutu"))
        await state.update_data(tutu_calendar_id=getattr(card,"message_id",None))
    elif mode=="avia":
        from bot.handlers.search import SearchStates, open_route_calendar
        from bot.services.city_resolver import city_resolver
        if edit:
            await open_route_calendar(message,state,data["party_origin"],data["party_destination"])
        else:
            origin, destination = data["party_origin"], data["party_destination"]
            await state.set_state(SearchStates.choosing_date)
            card=await message.answer("Выберите дату вылета:",reply_markup=calendar_keyboard("search",include_no_date=True))
            await state.update_data(origin=origin,destination=destination,origin_name=city_resolver.get_city_name(origin),
                                    dest_name=city_resolver.get_city_name(destination),search_calendar_id=getattr(card,"message_id",None))
    elif mode in GROUND_MODES:
        await state.update_data(ground_origin=data["party_origin"],ground_destination=data["party_destination"],ground_mode=mode,ground_owner=data["party_owner"])
        await ground_calendar(message,state,edit=edit)
    else:
        await start_transport_picker(message,state)


@router.callback_query(F.data.startswith("groundview:"))
async def ground_view(callback: CallbackQuery):
    parts = (callback.data or "").split(":")
    data = _owned_ground(callback, parts[1]) if len(parts)==3 else None
    if not data or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2])>2 or int(parts[2])>=len(data["offers"]):
        await callback.answer("Предложение устарело.",show_alert=True)
        return
    _, key, raw = parts
    index = int(raw)
    meta = data["meta"]
    if not _ground_day(meta["departure_date"]):
        await callback.answer("Дата поездки прошла.",show_alert=True)
        return
    markup = getattr(callback.message,"reply_markup",None)
    if markup and not any(b.callback_data==callback.data for row in markup.inline_keyboard for b in row):
        await callback.answer("Карточка уже изменилась.",show_alert=True)
        return
    from bot.services.ticket_presentation import show_ticket
    from bot.services.search_orchestrator import ticket_context
    item = data["offers"][index]
    rows = []
    from bot.handlers.rail_seats import rail_selection_refs
    if meta["mode"]=="railway" and rail_selection_refs(item):
        rows.append([InlineKeyboardButton(text="Выбрать вагон и места",callback_data=f"railopen:{key}:{index}")])
    if item.get("checkout_ref") or _ground_url(item.get("checkout_url")) or _ground_url(item.get("search_results_url")):
        if meta["mode"]=="railway" and rail_selection_refs(item):
            rows.append([InlineKeyboardButton(text="Оформить на сайте Туту",callback_data=f"groundsite:{key}:{index}")])
        else:
            rows.append([InlineKeyboardButton(text="Расписание" if meta["mode"]=="etrain" else "Купить билет" if item.get("checkout_ref") else "Проверить на Туту",callback_data=f"groundbuy:{key}:{index}",style="success")])
    if len(data["offers"])>1:
        rows.append([InlineKeyboardButton(text="‹",callback_data=f"groundview:{key}:{index-1}" if index else "calnoop"),
                     InlineKeyboardButton(text=f"{index+1}/{len(data['offers'])}",callback_data="calnoop"),
                     InlineKeyboardButton(text="›",callback_data=f"groundview:{key}:{index+1}" if index+1<len(data["offers"]) else "calnoop")])
    rows.append([InlineKeyboardButton(text="Все рейсы",callback_data=f"groundlist:{key}")])
    keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    ctx = ticket_context(meta["owner_id"],meta["chat_id"],meta["mode"],meta["origin"],meta["destination"],meta["departure_date"],meta.get("party"))
    caption = f"<b>Вариант {index+1} из {len(data['offers'])}</b> · страница {meta['page']}\nЦена и наличие проверяются на Туту."
    text, _ = _ground_card(key, {"meta":meta,"offers":[item]})
    await callback.answer()
    current = await show_ticket(callback.message,row=item,ctx=ctx,index=index,text=text,caption=caption,keyboard=keyboard)
    meta["message_id"] = getattr(current,"message_id",meta.get("message_id"))


@router.callback_query(F.data.startswith("groundlist:"))
async def ground_list(callback: CallbackQuery):
    parts = (callback.data or "").split(":")
    data = _owned_ground(callback,parts[1]) if len(parts)==2 else None
    if not data:
        await callback.answer("Результаты устарели.",show_alert=True)
        return
    from bot.services.ticket_presentation import replace_text
    from bot.handlers import rail_seats
    meta=data["meta"]
    if not _ground_day(meta.get("departure_date")):
        await callback.answer("Дата поездки прошла.",show_alert=True)
        return
    session_key=meta.get("rail_session_key")
    if session_key and session_key in rail_seats._active:
        await callback.answer("Обновляю места…")
        return
    if session_key:
        rail_seats._active.add(session_key)
    try:
        text, keyboard = _ground_card(parts[1],data)
        await callback.answer()
        current = await replace_text(callback.message,text,reply_markup=keyboard,disable_web_page_preview=True)
        meta["message_id"] = getattr(current,"message_id",meta.get("message_id"))
        if session_key:
            rail_seats.sessions.discard(session_key)
            meta.pop("rail_session_key",None)
    finally:
        if session_key:
            rail_seats._active.discard(session_key)


@router.callback_query(F.data.startswith("railopen:"))
async def open_rail_seats(callback: CallbackQuery):
    parts=(callback.data or "").split(":")
    data=_owned_ground(callback,parts[1]) if len(parts)==3 else None
    if not data or data["meta"]["mode"]!="railway" or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2])>2 or int(parts[2])>=len(data["offers"]) or not _ground_day(data["meta"]["departure_date"]):
        await callback.answer("Поезд недоступен. Повторите поиск.",show_alert=True)
        return
    markup=getattr(callback.message,"reply_markup",None)
    if not markup or not any(b.callback_data==callback.data for row in markup.inline_keyboard for b in row):
        await callback.answer("Карточка уже изменилась.",show_alert=True)
        return
    from bot.handlers.rail_seats import start_rail_selection
    try:
        await start_rail_selection(callback,parts[1],data,int(parts[2]))
    except Exception:
        logger.warning("Rail seat selection unavailable")
        await callback.message.answer("Не удалось получить места. Попробуйте ещё раз или оформите на Туту.")
