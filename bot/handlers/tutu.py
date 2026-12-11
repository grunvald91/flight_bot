import html
import logging
import math
from datetime import date, datetime

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo, DisabledButton, InputRichMessage
from urllib.parse import quote
from bot.config import PASSENGER_WEBAPP_URL
from bot.services.passenger_profile_store import create_web_launch
from database.crud import save_air_route_search
import re

from bot.services.tutu_mcp import (
    tutu_mcp,
    tutu_search_cache,
)
from bot.services.discovery_archive import can_open_result, discovery_archive
from bot.widgets.offers import send_offers_widget
from bot.states.search import TutuSearchStates
from bot.keyboards.calendar_kb import calendar_keyboard
from bot.keyboards.common_kb import search_input_keyboard
from bot.utils.formatters import format_price, format_date_short
from bot.utils.parsers import _parse_date

logger = logging.getLogger(__name__)
router = Router()
_active_carousel_updates = set()


@router.message(Command("tutu"))
async def cmd_tutu(message: Message, state: FSMContext):
    await _start_tutu_search(message, state)


@router.callback_query(F.data == "tutu:start")
async def cb_tutu_start(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await _start_tutu_search(callback.message, state)


async def _start_tutu_search(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(TutuSearchStates.choosing_origin)
    await message.answer(
        "<b>Поиск через Туту</b>\n\n"
        "Введите город или конкретный аэропорт вылета.\n"
        "Например: <code>Москва</code>, <code>Шереметьево</code> или <code>SVO</code>.",
        reply_markup=search_input_keyboard(),
    )


@router.message(TutuSearchStates.choosing_origin)
async def tutu_origin(message: Message, state: FSMContext):
    origin = (message.text or "").strip()
    if not origin:
        await message.answer("Введите город или аэропорт вылета.")
        return
    await state.update_data(tutu_origin=origin)
    await state.set_state(TutuSearchStates.choosing_destination)
    await message.answer("Введите город или аэропорт прибытия:")


@router.message(TutuSearchStates.choosing_destination)
async def tutu_destination(message: Message, state: FSMContext):
    destination = (message.text or "").strip()
    if not destination:
        await message.answer("Введите город или аэропорт прибытия.")
        return
    await state.update_data(tutu_destination=destination)
    await state.set_state(TutuSearchStates.choosing_date)
    card=await message.answer(
        "Выберите дату вылета в календаре. При желании дату можно ввести вручную:",
        reply_markup=calendar_keyboard("tutu"),
    )
    await state.update_data(tutu_calendar_id=getattr(card,"message_id",None))


@router.callback_query(F.data.startswith("caldate:tutu:"))
async def tutu_calendar_date(callback: CallbackQuery, state: FSMContext):
    departure_date = (callback.data or "").split(":", 2)[2]
    data = await state.get_data()
    origin = data.get("tutu_origin")
    destination = data.get("tutu_destination")
    from bot.handlers.travel import _ground_day
    if not origin or not destination or not _ground_day(departure_date) or (data.get("tutu_calendar_id") is not None and data["tutu_calendar_id"]!=getattr(callback.message,"message_id",None)):
        await callback.answer("Поиск устарел или дата недоступна. Начните заново.", show_alert=True)
        return
    if getattr(callback.message.chat,"type",None)=="private" and callback.message.chat.id==callback.from_user.id:
        from bot.handlers.travel import start_party_search
        await callback.answer()
        await start_party_search(callback.message,state,"avia",origin,destination,departure_date,callback.from_user.id,edit=True,source="tutu")
        return
    await state.clear()
    await callback.message.edit_text(
        f"Выбрана дата: <b>{_format_date(departure_date)}</b>"
    )
    await callback.answer()
    await _run_tutu_search(callback.message, origin, destination, departure_date,
                           owner_id=callback.from_user.id)


@router.message(TutuSearchStates.choosing_date)
async def tutu_date(message: Message, state: FSMContext):
    departure_date = _parse_date((message.text or "").strip())
    from bot.handlers.travel import _ground_day
    if not _ground_day(departure_date):
        await message.answer("Введите дату не раньше сегодняшней. Пример: <code>01.10</code>")
        return

    data = await state.get_data()
    if getattr(message.chat,"type",None)=="private" and message.chat.id==message.from_user.id:
        from bot.handlers.travel import start_party_search
        await start_party_search(message,state,"avia",data["tutu_origin"],data["tutu_destination"],departure_date,message.from_user.id,source="tutu")
        return
    await state.clear()
    await _run_tutu_search(
        message,
        data["tutu_origin"],
        data["tutu_destination"],
        departure_date,
    )


async def _run_tutu_search(message: Message, origin: str, destination: str, departure_date: str,
                           owner_id: int | None = None, compare_url: bool = False,
                           progress_message: Message | None = None, party: dict | None = None, return_date: str | None = None, direct_only: bool = False) -> bool:
    async def publish(text, **kwargs):
        if progress_message is not None:
            return await progress_message.edit_text(text, **kwargs)
        return await message.answer(text, **kwargs)

    if progress_message is None:
        await message.answer(
            f"Ищу на Туту: <b>{html.escape(origin)} → {html.escape(destination)}</b> "
            f"на {_format_date(departure_date)}…"
        )
    try:
        from bot.services.search_orchestrator import ticket_context, live_tickets
        ctx = ticket_context(owner_id if owner_id is not None else getattr(message.from_user, "id", None),
                             message.chat.id, "avia", origin, destination, departure_date, party)
        payload = await live_tickets(ctx, tutu_mcp, **({"return_date":return_date} if return_date else {}))
    except Exception as exc:
        logger.warning("Tutu search failed: %s", exc)
        if progress_message is not None:
            return False
        await message.answer(
            "Туту сейчас не ответил или не смог распознать маршрут. "
            "Проверьте названия городов/аэропортов и повторите поиск."
        )
        return False

    party = party or {"adults":1,"children":0,"infants":0}
    group=sum(party.values())>1
    compare_url=compare_url and not group and not return_date and not direct_only
    offers = _sort_offers(payload.get("offers") or [], "price")
    # A priced party must match the request, even if it is only one passenger.
    from bot.services.tutu_mcp import avia_party_counts
    def matches(offer):
        ref=offer.get("checkout_ref") or {}
        if not ref:
            return not group and not return_date
        try:
            if (group or return_date) and "passengers_full" not in ref:
                return False
            return avia_party_counts(ref)==(party["adults"],party["children"],party["infants"])
        except (ValueError,TypeError):
            return False
    offers=[offer for offer in offers if matches(offer) and _matches_requested_dates(offer,departure_date,return_date)
            and (not direct_only or _transfer_count(offer)==0)]
    meta = payload.get("meta") or {}
    from bot.services.connection_planner import flight_connection_status
    long_offers=[]
    normal=[]
    for offer in offers:
        quality=flight_connection_status(offer)
        if quality=="long":
            long_offers.append(offer)
        elif quality=="ok" or (quality=="unknown" and _transfer_count(offer)==0):
            normal.append(offer)
    excluded_count=len(offers)-len(normal)-len(long_offers)
    offers=normal
    long_key=None
    scope={"owner_id":owner_id if owner_id is not None else getattr(getattr(message,"from_user",None),"id",None),
           "chat_id":getattr(message.chat,"id",None)}
    if long_offers and not direct_only:
        for i,offer in enumerate(long_offers):
            offer["_source_index"]=i
            try:
                offer["booking_summary"]={**_booking_summary(offer),"search_origin":origin,"search_destination":destination}
            except (ValueError,TypeError,KeyError,AttributeError):
                pass
        long_payload={"offers":long_offers,"meta":{**scope,"kind":"tutu","origin":origin,"destination":destination,
            "departure_date":departure_date,"return_date":return_date,"party":party,"direct_only":False,"long_connections":True}}
        long_key=tutu_search_cache.put(long_payload)
        try:
            discovery_archive.put(long_key,long_payload)
        except Exception:
            logger.warning("Long connection archive unavailable")
    if not offers and long_key:
        rows=[[InlineKeyboardButton(text=f"Длительные пересадки ({len(long_offers)})",callback_data=f"tutulist:{long_key}:price:0")]]
        if not group and not return_date and scope["owner_id"]==scope["chat_id"]:
            rows.append([InlineKeyboardButton(text="Комбинированные маршруты",callback_data=f"mixfind:{long_key}")])
        text="Удобных стыковок не найдено. Есть маршруты с ожиданием более 12 часов. Откройте их отдельно."
        if len(rows)>1:
            text+=" Или проверьте комбинированную поездку."
        if progress_message is not None:
            await progress_message.edit_text(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        else:
            await message.answer(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        return True
    if not offers and (excluded_count or (not group and not return_date and not direct_only and scope["owner_id"]==scope["chat_id"] and getattr(message.chat,"type",None)=="private")):
        text=("В полученной выдаче нет маршрутов с подтверждённым допустимым временем пересадки." if excluded_count else "В полученной выдаче Туту нет билетов на эту дату.")
        if meta.get("complete") is False:
            text+="\nВыдача неполная; отсутствие билетов не подтверждено."
        if not group and not return_date and not direct_only and scope["owner_id"]==scope["chat_id"] and getattr(message.chat,"type",None)=="private":
            key=tutu_search_cache.put({"offers":[],"meta":{**scope,"kind":"tutu","origin":origin,"destination":destination,
                "departure_date":departure_date,"party":party,"direct_only":False}})
            keyboard=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Комбинированные маршруты",callback_data=f"mixfind:{key}")]])
        else:
            keyboard=None
        if progress_message is not None:
            await progress_message.edit_text(text,reply_markup=keyboard)
        else:
            await message.answer(text,reply_markup=keyboard)
        return True
    if not offers:
        note = meta.get("airport_note") or meta.get("upstream_note")
        suffix = f"\n\n{html.escape(str(note))}" if note else ""
        if meta.get("complete") is False:
            suffix += "\n⚠️ Выдача Туту неполная; отсутствие билетов не подтверждено."
        if progress_message is not None:
            return False
        await message.answer(
            ("В полученной выдаче Туту нет подтверждённых прямых вариантов на эту дату." if direct_only
             else "На Туту не найдено билетов в продаже на эту дату.") + suffix
        )
        return False

    resolved_from = (meta.get("from") or {}).get("name", origin)
    resolved_to = (meta.get("to") or {}).get("name", destination)
    total = len(offers)
    direct_count = sum(_transfer_count(offer) == 0 for offer in offers)
    direct_line = (f"Прямых: {direct_count}." if direct_count else
                   "Найдено прямых: 0 среди полученных предложений.")
    coverage_note = ("\n⚠️ Выдача Туту неполная: другие прямые рейсы могут не попасть в список. "
                     "Смотрите все результаты на сайте Туту." if meta.get("complete") is False else "")


    for source_index, offer in enumerate(offers):
        offer["_source_index"] = source_index
        try:
            offer["booking_summary"]={**_booking_summary(offer),"search_origin":origin,"search_destination":destination}
        except (ValueError,TypeError,AttributeError,KeyError):
            pass
    payload["offers"] = offers
    scope = {"owner_id": owner_id if owner_id is not None else
             getattr(getattr(message, "from_user", None), "id", None),
             "chat_id": getattr(getattr(message, "chat", None), "id", None)}
    payload["meta"] = {**meta, "kind": "tutu", "origin": origin, "destination": destination, "departure_date": departure_date, "return_date":return_date, "compare_fares": compare_url, "party":party, "direct_only":direct_only, "long_key":long_key, **scope}
    if getattr(message.chat, "type", None) == "private" and scope["owner_id"] == scope["chat_id"]:
        from bot.services.city_resolver import city_resolver
        codes = [value if isinstance(value, str) and re.fullmatch(r"[A-Z]{3}", value)
                 else city_resolver.resolve(value) for value in (origin, destination)]
        if all(isinstance(code, str) and re.fullmatch(r"[A-Z]{3}", code) for code in codes) and codes[0] != codes[1]:
            try:
                await save_air_route_search(scope["owner_id"], *codes, departure_date, total)
            except Exception:
                logger.warning("Could not save search history; live results retained")
    if compare_url and getattr(message.chat, "type", None) == "private" and scope["owner_id"] == scope["chat_id"]:
        from bot.services.aviasales_api import aviasales_api
        from bot.services.search_orchestrator import ticket_context, nearby_flight_prices
        if re.fullmatch(r"[A-Z]{3}", origin) and re.fullmatch(r"[A-Z]{3}", destination):
            ctx = ticket_context(scope["owner_id"], scope["chat_id"], "avia", origin, destination, departure_date, party)
            payload["meta"]["nearby"] = await nearby_flight_prices(ctx, aviasales_api)
    search_key = tutu_search_cache.put(payload)
    archive_saved = True
    try:
        discovery_archive.put(search_key, {
            "offers": offers,
            "booking_summaries": [offer.get("booking_summary") or _booking_summary(offer) for offer in offers],
            "meta": {"origin": origin, "destination": destination, "compare_fares": compare_url, "departure_date": departure_date,
                     "kind": "tutu", "party":party, "return_date":return_date, "direct_only":direct_only, "long_key":long_key, "nearby":payload["meta"].get("nearby", []), **scope},
        })
    except Exception:
        archive_saved = False
        logger.exception("Could not archive Tutu results")
    heading = (
        f"<b>Туту: {html.escape(str(resolved_from))} → {html.escape(str(resolved_to))}</b>\n"
        f"Найдено вариантов: {total}. {direct_line}\n"
        f"{'Только прямые рейсы. ' if direct_only else 'Сначала прямые; сортировку по цене можно выбрать под карточкой. '}"
        f"Цена в карточке — за всю группу. Взрослых: {party['adults']}, детей: {party['children']}, младенцев: {party['infants']}."
        f"{coverage_note}"
    )
    ordered = _sort_offers(offers, "stops")
    # Primary search uses a single native card; optional widgets remain available
    # for the legacy Tutu entry point only.
    if not group and not return_date and not long_key and (direct_only or direct_count) and progress_message is None and archive_saved and await send_offers_widget(
        message.bot, message.chat.id, search_key,
        discovery_archive.get(search_key), "tutu",
    ):
        await message.answer(heading)
        return True
    booking_url = await _direct_booking_url(ordered[0], scope["owner_id"], message.chat)
    text = heading + "\n\n" + _date_context_text(payload["meta"]) + _format_carousel_card(ordered[0], 0, len(ordered), "stops")
    if not archive_saved:
        text += "\n⚠️ Не удалось сохранить результат; кнопка может перестать работать после перезапуска."
    keyboard = _carousel_keyboard(search_key, ordered, 0, "stops", booking_url=booking_url,
                                  compare_fares=compare_url, nearby=_nearby_rows(payload["meta"]))
    _append_connection_actions(keyboard,search_key,payload["meta"],offers)
    from bot.services.ticket_presentation import show_ticket
    await show_ticket(progress_message if progress_message is not None else message,
                      row=ordered[0], ctx=ctx, index=0, text=text,
                      caption=_visual_caption(payload["meta"], 0, len(ordered)), keyboard=keyboard,
                      edit=progress_message is not None)

    return True


@router.callback_query(F.data.startswith("tutupage:"))
async def cb_tutu_page(callback: CallbackQuery):
    try:
        _, search_key, index_raw, sort_mode = callback.data.split(":", 3)
        index = int(index_raw)
    except (ValueError, AttributeError):
        await callback.answer("Некорректная страница", show_alert=True)
        return
    await _show_carousel_page(callback, search_key, index, sort_mode)


@router.callback_query(F.data.startswith("tutusort:"))
async def cb_tutu_sort(callback: CallbackQuery):
    try:
        _, search_key, offer_id, sort_mode = callback.data.split(":", 3)
    except (ValueError, AttributeError):
        await callback.answer("Некорректная сортировка", show_alert=True)
        return
    if sort_mode not in ("price", "stops", "time"):
        await callback.answer("Некорректная сортировка", show_alert=True)
        return
    payload = tutu_search_cache.get(search_key) or discovery_archive.get(search_key)
    if not payload:
        await callback.answer("Сохранённые результаты не найдены.", show_alert=True)
        return
    if (payload.get("meta") or {}).get("kind") not in (None, "tutu") or not can_open_result(payload, callback):
        await callback.answer("Этот поиск доступен только его автору.", show_alert=True)
        return
    offers = _sort_offers(payload.get("offers") or [], sort_mode)
    matches = []
    if re.fullmatch(r"[0-9]{1,6}", offer_id):
        matches = [i for i, offer in enumerate(offers)
                   if type(offer.get("_source_index")) is int and offer["_source_index"] == int(offer_id)]
    if not matches and offer_id:
        # Legacy archive IDs: never guess from a sorted position or ambiguous prefix.
        matches = [i for i, offer in enumerate(offers)
                   if str(offer.get("offer_id") or "").startswith(offer_id)]
    index = matches[0] if len(matches) == 1 else None
    if index is None:
        await callback.answer("Нельзя однозначно определить билет.", show_alert=True)
        return
    await _show_carousel_page(callback, search_key, 0 if sort_mode == "time" else index, sort_mode)


@router.callback_query(F.data == "tutunoop")
async def cb_tutu_noop(callback: CallbackQuery):
    await callback.answer()


async def _show_carousel_page(
    callback: CallbackQuery,
    search_key: str,
    index: int,
    sort_mode: str,
    flight_mode=None,
):
    message=callback.message
    if message is None:
        await callback.answer("Карточка недоступна.",show_alert=True)
        return
    key=(message.chat.id,getattr(message,"message_id",None))
    if key in _active_carousel_updates:
        await callback.answer("Карточка обновляется.")
        return
    _active_carousel_updates.add(key)
    try:
        await _show_carousel_page_locked(callback,search_key,index,sort_mode,flight_mode=flight_mode)
    finally:
        _active_carousel_updates.discard(key)


async def _show_carousel_page_locked(callback,search_key,index,sort_mode,flight_mode=None):
    if flight_mode not in (None,"compact","detailed") or sort_mode not in ("price", "stops", "time") or index < 0:
        await callback.answer("Некорректная страница.", show_alert=True)
        return
    markup = getattr(callback.message, "reply_markup", None)
    if markup and not any(b.callback_data == callback.data for row in markup.inline_keyboard for b in row):
        await callback.answer("Карточка уже изменилась.", show_alert=True)
        return
    cached = tutu_search_cache.get(search_key)
    payload = cached or discovery_archive.get(search_key)
    if not payload:
        await callback.answer("Сохранённые результаты не найдены.", show_alert=True)
        return
    if (payload.get("meta") or {}).get("kind") not in (None, "tutu") or not can_open_result(payload, callback):
        await callback.answer("Этот поиск доступен только его автору.", show_alert=True)
        return
    offers = _sort_offers(payload.get("offers") or [], sort_mode)
    if not offers:
        await callback.answer("Варианты не найдены", show_alert=True)
        return
    if index >= len(offers):
        await callback.answer("Билет недоступен.", show_alert=True)
        return
    card = _date_context_text(payload.get("meta") or {}) + _format_carousel_card(offers[index], index, len(offers), sort_mode)
    party=(payload.get("meta") or {}).get("party")
    if party:
        card += f"\nЦена за группу: взрослых {party['adults']}, детей {party['children']}, младенцев {party['infants']}."
    if cached is None:
        card += "\nСохранённый результат; кнопка ссылки остаётся доступной."
    booking_url = await _direct_booking_url(offers[index], callback.from_user.id, callback.message.chat)
    meta = payload.get("meta") or {}
    keyboard = _carousel_keyboard(search_key, offers, index, sort_mode, booking_url=booking_url,
                                  compare_fares=bool(meta.get("compare_fares")), nearby=_nearby_rows(meta),flight_mode=flight_mode)
    _append_connection_actions(keyboard,search_key,meta,offers)
    from bot.services.ticket_presentation import show_ticket, replace_text
    from bot.services.search_orchestrator import ticket_context
    try:
        ctx = ticket_context(meta["owner_id"], meta["chat_id"], "avia", meta["origin"], meta["destination"],
                             meta["departure_date"], party)
    except (ValueError, KeyError, TypeError):
        await replace_text(callback.message, card, reply_markup=keyboard, disable_web_page_preview=True)
    else:
        await show_ticket(callback.message, row=offers[index], ctx=ctx, index=index,
                          text=card, caption=_visual_caption(meta, index, len(offers)), keyboard=keyboard,flight_mode=flight_mode)

    await callback.answer()


def _matches_requested_dates(offer, departure_date, return_date=None):
    """Do not show a return fare in a one-way result or a different departure day."""
    ref=offer.get("checkout_ref") or {}
    if not isinstance(ref,dict):
        return False
    if not return_date and (ref.get("return_departure_at") or ref.get("is_round_trip")):
        return False
    if return_date and str(ref.get("return_departure_at") or "")[:10]!=return_date:
        return False
    legs=offer.get("legs") or []
    if not isinstance(legs,list):
        return False
    segments=[seg for leg in legs if isinstance(leg,dict) and isinstance(leg.get("segments"),list)
              for seg in leg["segments"] if isinstance(seg,dict)]
    if not return_date and any(isinstance(leg,dict) and leg.get("label")=="return" for leg in legs):
        return False
    times=[value for value in (ref.get("departure_at"),offer.get("departure_at"),
                                 segments[0].get("departure_at") if segments else None) if value is not None]
    if not times or any(not isinstance(value,str) or value[:10]!=departure_date for value in times):
        return False
    if return_date and _transfer_count(offer)>=10**9:
        return False
    return True


def _transfer_count(offer: dict) -> int:
    legs = offer.get("legs") or []
    if not isinstance(legs, list) or not legs or any(
        not isinstance(leg, dict) or not isinstance(leg.get("segments"), list)
        or not leg["segments"] or any(not isinstance(seg, dict) or not seg for seg in leg["segments"])
        for leg in legs):
        return 10**9  # Unknown itinerary must not masquerade as a nonstop flight.
    ref=offer.get("checkout_ref") or {}
    if not isinstance(ref,dict):
        return 10**9
    segments=[seg for leg in legs for seg in leg["segments"]]
    return_at=ref.get("return_departure_at")
    if return_at:
        positions=[i for i,seg in enumerate(segments) if seg.get("departure_at")==return_at]
        if len(positions)!=1 or positions[0]==0:
            return 10**9
        return len(segments)-2
    if ref.get("is_round_trip") or any(leg.get("label")=="return" for leg in legs):
        return 10**9
    # Multi-PNR may represent each ticket as its own leg, not a direction.
    return len(segments)-1


def _sort_offers(offers: list[dict], sort_mode: str) -> list[dict]:
    def price(offer: dict) -> float | None:
        try:
            info = offer.get("price") or {}
            if info.get("currency") not in (None, "RUB"):
                return None
            if isinstance(info.get("amount"), bool):
                return None
            amount = float(info.get("amount"))
            return amount if math.isfinite(amount) and 0 < amount <= 10_000_000 else None
        except (AttributeError, TypeError, ValueError, OverflowError):
            return None

    def departure(offer):
        legs = offer.get("legs")
        if isinstance(legs, list) and legs and isinstance(legs[0], dict):
            segments = legs[0].get("segments")
            if isinstance(segments, list) and segments and isinstance(segments[0], dict):
                value = segments[0].get("departure_at")
                if isinstance(value, str) and len(value) >= 16:
                    try:
                        return datetime.fromisoformat(value).replace(tzinfo=None)
                    except ValueError:
                        pass
        value = offer.get("departure_at")
        if isinstance(value, str) and len(value) >= 16:
            try:
                return datetime.fromisoformat(value).replace(tzinfo=None)
            except ValueError:
                pass
        return datetime.max

    def sort_key(offer):
        if sort_mode == "time":
            return departure(offer), price(offer), _transfer_count(offer)
        if sort_mode == "stops":
            return _transfer_count(offer), price(offer), departure(offer)
        return price(offer), _transfer_count(offer), departure(offer)

    from bot.services.results_controller import order_results
    ranked = order_results(offers,
        include=lambda offer: isinstance(offer, dict) and price(offer) is not None,
        key=sort_key)
    return [offer for _, offer in ranked]


def _format_carousel_card(offer: dict, index: int, total: int, sort_mode: str) -> str:
    sort_label = {"stops":"по пересадкам", "time":"по времени вылета"}.get(sort_mode, "по цене")
    return (
        f"<b>Вариант {index + 1} из {total}</b> · сортировка {sort_label}\n\n"
        f"{_format_complex_offer(offer) if _complex_offer(offer) or 0<_transfer_count(offer)<10**9 else _format_offer(offer)}\n\n"
        "⚠️ Цена на момент поиска; Туту может изменить цену и доступность. "
        "Проверьте итог перед оплатой."
    )


def _supports_saved_checkout(offer: dict) -> bool:
    ref = offer.get("checkout_ref") or {}
    try:
        summary = offer.get("booking_summary") or _booking_summary(offer)
        if (ref.get("product_type") or ref.get("transport") or "avia") != "avia":
            return False
        from bot.services.tutu_mcp import avia_party_counts
        counts=avia_party_counts(ref)
        if ref.get("is_round_trip") and not ref.get("return_departure_at"):
            return False
        if (ref.get("is_multi_pnr") or ref.get("checkout_parts")) and not summary.get("self_transfer"):
            return False
        if ref.get("return_departure_at") and summary.get("return_departure_at")!=ref["return_departure_at"]:
            return False
        complex_trip=bool(ref.get("return_departure_at") or ref.get("is_multi_pnr") or ref.get("checkout_parts") or summary.get("self_transfer"))
        if (sum(counts)>1 or complex_trip) and (summary.get("price_currency")!="RUB" or not math.isfinite(float(summary.get("price_amount"))) or not 0<float(summary["price_amount"])<=10_000_000 or isinstance(summary.get("price_amount"),bool)):
            return False
        if not all(ref.get(key) for key in ("offer_hash", "departure_geo_city_id", "arrival_geo_city_id", "departure_at")):
            return False
        if summary.get("from") in (None,"","—") or summary.get("to") in (None,"","—") or summary.get("price_amount") is None or summary.get("departure_at") != ref["departure_at"]:
            return False
        segments = summary.get("segments") or []
        if complex_trip and len(segments)<2:
            return False
        required=("from","to","flight","departure_at","arrival_at") if sum(counts)>1 or complex_trip else ("from","to","flight","departure_at")
        return bool(segments) and all(isinstance(segment,dict) and all(segment.get(key) not in (None,"","—") for key in required) for segment in segments)
    except (TypeError, ValueError, AttributeError, KeyError, OverflowError):
        return False


async def _direct_booking_url(offer: dict, owner_id: int | None, chat) -> str | None:
    if getattr(chat, "type", None) != "private" or owner_id != getattr(chat, "id", None):
        return None
    if not _supports_saved_checkout(offer):
        return None
    try:
        token = await create_web_launch(owner_id, "booking", payload={
            "checkout_ref": offer["checkout_ref"],
            "require_live_avia":True,
            "offer_summary": _with_avia_party(offer.get("booking_summary") or _booking_summary(offer),offer["checkout_ref"]),
        })
    except Exception:
        logger.warning("Could not prepare direct checkout; fallback retained")
        return None
    return f"{PASSENGER_WEBAPP_URL}/#token={quote(token, safe='')}"


def _carousel_keyboard(
    search_key: str,
    offers: list[dict],
    index: int,
    sort_mode: str,
    *, booking_url: str | None = None, compare_fares: bool = False, nearby=(), flight_mode=None,
) -> InlineKeyboardMarkup:
    offer = offers[index]
    rows: list[list[InlineKeyboardButton]] = []

    checkout_ref = offer.get("checkout_ref")
    checkout_ref = checkout_ref if isinstance(checkout_ref,dict) else {}
    if checkout_ref:
        if booking_url:
            rows.append([InlineKeyboardButton(text="🎟 Купить билет", style="success", web_app=WebAppInfo(url=booking_url))])
        else:
            rows.append([InlineKeyboardButton(
                text="🎟 Купить билет" if _supports_saved_checkout(offer) else "🎟 Оформить на Туту",
                style="success",
                callback_data=f"tutubuychoice:{search_key}:{index}:{sort_mode}",
            )])

    previous_cb = f"tutupage:{search_key}:{index - 1}:{sort_mode}" if index > 0 else "tutunoop"
    next_cb = f"tutupage:{search_key}:{index + 1}:{sort_mode}" if index + 1 < len(offers) else "tutunoop"
    if len(offers)>1:
        rows.append([
            InlineKeyboardButton(text="◀", **({"disabled":DisabledButton()} if previous_cb=="tutunoop" else {"callback_data":previous_cb})),
            InlineKeyboardButton(text=f"{index + 1}/{len(offers)}", disabled=DisabledButton()),
            InlineKeyboardButton(text="▶", **({"disabled":DisabledButton()} if next_cb=="tutunoop" else {"callback_data":next_cb})),
        ])

    if booking_url and checkout_ref:
        refresh=InlineKeyboardButton(text="🔄" if len(offers)>1 else "Обновить оформление", callback_data=f"tutunew:{search_key}:{index}:{sort_mode}")
        if len(offers)>1:
            rows[-1].append(refresh)
        else:
            rows.append([refresh])
    source_index = offer.get("_source_index")
    offer_token = str(source_index) if type(source_index) is int and source_index >= 0 else str(offer.get("offer_id") or "")[:12]
    if len(offers)>1:
        rows.append([InlineKeyboardButton(
            text=label, style="primary" if sort_mode==sort else None,
            callback_data=f"tutusort:{search_key}:{offer_token}:{sort}",
        ) for sort,label in (("price","Цена"),("time","Время"),("stops","Пересадки"))])

    legs=offer.get("legs") or []
    if isinstance(legs,list) and all(isinstance(leg,dict) and isinstance(leg.get("segments"),list) for leg in legs):
        segment_count=sum(len(leg["segments"]) for leg in legs)
        if segment_count>=3 or (segment_count>=2 and (not checkout_ref.get("return_departure_at") or _transfer_count(offer)>0)):
            from bot.services.flight_card_view import AUTO_COMPACT_FROM_SEGMENTS
            mode=flight_mode or ("compact" if segment_count>=AUTO_COMPACT_FROM_SEGMENTS else "detailed")
            target="detailed" if mode=="compact" else "compact"
            rows.append([InlineKeyboardButton(text="Подробнее" if target=="detailed" else "Свернуть",callback_data=f"tutuview:{search_key}:{index}:{sort_mode}:{target}")])
    list_button = InlineKeyboardButton(text="Все рейсы", callback_data=f"tutulist:{search_key}:{sort_mode}:{index // 8}")
    if len(offers)>1:
        if rows and rows[-1][0].callback_data and rows[-1][0].callback_data.startswith("tutuview:"):
            rows[-1].append(list_button)
        else:
            rows.append([list_button])
    if checkout_ref:
        return_button = InlineKeyboardButton(text="Обратная дата" if checkout_ref.get("return_departure_at") else "Туда-обратно",callback_data=f"tuturet:{search_key}:start")
        if rows and len(rows[-1])==1 and not (rows[-1][0].web_app or rows[-1][0].style=="success"):
            rows[-1].append(return_button)
        else:
            rows.append([return_button])
    if nearby:
        rows.append([InlineKeyboardButton(text=f"{format_date_short(day)} · {price}", callback_data=f"tutudate:{search_key}:{day}") for day, price in nearby])
    providers=[]
    if compare_fares:
        providers.append(InlineKeyboardButton(text="Сравнить цены", callback_data=f"tutufare:{search_key}"))
    from bot.handlers.travel import _ground_url
    search_url = _ground_url(offer.get("search_results_url")) or _ground_url(checkout_ref.get("search_results_url"))
    if search_url:
        providers.append(InlineKeyboardButton(text="Поиск на Туту", url=search_url))
    if providers:
        rows.append(providers)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _selected_saved_tutu_offer(callback: CallbackQuery) -> dict | None:
    try:
        _, key, raw_index, sort_mode = (callback.data or "").split(":", 3)
        index = int(raw_index)
    except (ValueError, TypeError):
        await callback.answer("Некорректный билет", show_alert=True)
        return None
    if sort_mode not in ("price", "stops", "time"):
        await callback.answer("Некорректная сортировка", show_alert=True)
        return None
    markup = getattr(callback.message, "reply_markup", None)
    if not markup or not any(b.callback_data == callback.data for row in markup.inline_keyboard for b in row):
        await callback.answer("Карточка уже изменилась.", show_alert=True)
        return None
    try:
        payload = tutu_search_cache.get(key) or discovery_archive.get(key)
    except Exception:
        logger.exception("Could not read saved Tutu offer")
        payload = None
    if payload and ((payload.get("meta") or {}).get("kind") not in (None, "tutu") or not can_open_result(payload, callback)):
        await callback.answer("Этот поиск доступен только его автору.", show_alert=True)
        return None
    offers = _sort_offers((payload or {}).get("offers") or [], sort_mode)
    if index < 0 or index >= len(offers) or not offers[index].get("checkout_ref"):
        await callback.answer("Ссылка на билет не найдена.", show_alert=True)
        return None
    return offers[index]


@router.callback_query(F.data.startswith("tutunew:"))
async def cb_tutu_refresh_checkout(callback: CallbackQuery):
    offer = await _selected_saved_tutu_offer(callback)
    if offer is None:
        return
    _, key, raw_index, sort_mode = callback.data.split(":", 3)
    await _show_carousel_page(callback, key, int(raw_index), sort_mode)


@router.callback_query(F.data.startswith("tutubuychoice:"))
async def cb_tutu_buy_choice(callback: CallbackQuery):
    offer = await _selected_saved_tutu_offer(callback)
    if offer is None:
        return
    _, key, raw_index, sort_mode = callback.data.split(":", 3)
    if callback.message.chat.type == "private" and _supports_saved_checkout(offer):
        url = await _direct_booking_url(offer, callback.from_user.id, callback.message.chat)
        if url:
            await callback.answer()
            await callback.message.answer("Откройте оформление: сохранённые данные или ввод на сайте.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text="🎟 Купить билет", web_app=WebAppInfo(url=url))]]))
            return
        await callback.answer("Не удалось открыть защищённую форму. Повторите поиск позже или проверьте заказ на сайте Туту.", show_alert=True)
        return
    await _send_checkout_link(callback, offer["checkout_ref"], offer=offer)


@router.callback_query(F.data.startswith("tutulink:"))
async def cb_tutu_saved_link(callback: CallbackQuery):
    offer = await _selected_saved_tutu_offer(callback)
    if offer is not None:
        await _send_checkout_link(callback, offer["checkout_ref"], offer=offer)


@router.callback_query(F.data.startswith("tutuprofile:"))
async def cb_tutu_saved_profile(callback: CallbackQuery):
    offer = await _selected_saved_tutu_offer(callback)
    if offer is not None:
        from bot.handlers.profile import _book_with_profile
        await _book_with_profile(callback, {
            "checkout_ref": offer["checkout_ref"],
            "offer_summary": offer.get("booking_summary") or _booking_summary(offer),
        })


@router.callback_query(F.data.startswith("tutubuy:"))
async def cb_tutu_buy(callback: CallbackQuery):
    # Old cache keys carried no owner/chat scope. Do not recover a booking link
    # from an unverifiable callback; a fresh search supplies scoped results.
    await callback.answer("Это старое предложение. Откройте новый поиск.",show_alert=True)


async def _send_checkout_link(callback: CallbackQuery, checkout_ref: dict, *, offer=None, acknowledge=True, schedule_followup=True):
    """Build a provider link on explicit click; do not re-search or book here."""
    from bot.handlers.travel import _ground_url
    if acknowledge:
        await callback.answer("Готовлю ссылку Туту…")
    try:
        result = await tutu_mcp.create_checkout_link(checkout_ref)
    except Exception as exc:
        logger.warning("Tutu checkout link failed; details suppressed")
        fallback = (_ground_url((offer or {}).get("search_results_url"))
                    or _ground_url(checkout_ref.get("search_results_url"))
                    or _ground_url(checkout_ref.get("fallback_url")))
        if fallback:
            await callback.message.answer("Не удалось сформировать ссылку оформления. Откроются результаты поиска.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="Открыть результаты на Туту", url=fallback)]]))
        else:
            await callback.message.answer("Не удалось сформировать точную ссылку. Повторите поиск.")
        return

    from bot.services.purchase_followup import from_callback, trip_from_offer
    async def followup():
        if schedule_followup and offer is not None:
            await from_callback(callback,"avia",trip_from_offer("avia",offer))
    kind = result.get("kind")
    if kind == "deeplink_parts" and result.get("checkout_parts"):
        rows = []
        for part in result["checkout_parts"]:
            url = _ground_url(part.get("checkout_url"))
            if url:
                label = f"Билет {part.get('ticket', len(rows) + 1)} из {part.get('of', len(result['checkout_parts']))}"
                route = " → ".join(str(part.get(k) or "").strip() for k in ("from","to"))
                if part.get("from") and part.get("to"):
                    label += " · " + route[:70]
                rows.append([InlineKeyboardButton(text=label, url=url)])
        expected=checkout_ref.get("checkout_parts")
        if len(rows)>=2 and len(rows)==len(result["checkout_parts"]) and (not isinstance(expected,list) or len(expected)==len(rows)):
            await callback.message.answer(
                "Самостоятельная пересадка: отдельные билеты и платежи. Оформите все участки. Стыковка не защищена; проверьте багаж и время пересадки.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            )
            await followup()
            return

    checkout_url = _ground_url(result.get("checkout_url"))
    fallback_url = (_ground_url(result.get("search_results_url")) or _ground_url(checkout_ref.get("search_results_url"))
                    or _ground_url((offer or {}).get("search_results_url")) or _ground_url(checkout_ref.get("fallback_url")))
    if kind == "search_redirect" or (checkout_url and checkout_url == fallback_url):
        fallback_url, checkout_url = fallback_url or checkout_url, None
    # Incomplete split bookings must never be shown as one complete checkout.
    if kind == "deeplink_parts":
        checkout_url = None
    rows = []
    if checkout_url:
        rows.append([InlineKeyboardButton(text="Перейти к оформлению на Туту", url=checkout_url)])
    if fallback_url and fallback_url != checkout_url:
        rows.append([InlineKeyboardButton(text="Открыть результаты поиска", url=fallback_url)])

    if not rows:
        await callback.message.answer("Туту не вернул ссылку. Повторите поиск.")
        return

    note = (
        "Откройте ссылку и проверьте рейс, тариф, пассажиров и итоговую цену перед оплатой."
    )
    if not checkout_url:
        note = "Откроется страница результатов Туту — выберите нужный рейс там."
    await callback.message.answer(note, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),disable_web_page_preview=True)
    if checkout_url and kind!="search_redirect":
        await followup()


def _format_date(value: str) -> str:
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return value


def _format_datetime(value: str) -> str:
    if not isinstance(value, str) or "T" not in value:
        return "—"
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.strftime("%d.%m.%Y %H:%M")
    except (ValueError, OverflowError):
        return "—"


def _format_duration(minutes: int | None) -> str:
    if minutes is None:
        return "—"
    hours, mins = divmod(int(minutes), 60)
    return f"{hours} ч {mins} мин" if mins else f"{hours} ч"


def _format_baggage(conditions: dict) -> str:
    from bot.services.flight_card_integration import _bag
    def describe(raw,label,absent,unknown):
        bag=_bag(raw)
        if not bag:
            return unknown
        if not bag["included"]:
            return absent
        parts=[]
        if bag["pieces"] is not None:
            parts.append(f"{int(bag['pieces'])} мест.")
        if bag["weight_kg"] is not None:
            parts.append(f"до {bag['weight_kg']:g} кг")
        if isinstance(raw,dict) and isinstance(raw.get("dimensions"),str) and raw["dimensions"].strip():
            parts.append(raw["dimensions"].strip()[:100])
        return f"{label}: "+(" · ".join(parts) if parts else "включено")
    checked=describe(conditions.get("baggage"),"багаж","без багажа","багаж не указан")
    hand=describe(conditions.get("cabin_baggage") or conditions.get("carry_on"),
                  "ручная кладь","без ручной клади","ручная кладь не указана")
    return f"{checked}; {hand}"


def _plain_location(value) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or value.get("city") or value.get("code") or "—")
    return str(value or "—")


def _booking_summary(offer: dict) -> dict:
    """Non-PII trip facts shown in the secure confirmation page."""
    legs = offer.get("legs") or []
    if not isinstance(legs,list) or any(not isinstance(leg,dict) or not isinstance(leg.get("segments"),list) or any(not isinstance(seg,dict) or not seg for seg in leg["segments"]) for leg in legs):
        raise ValueError("Incomplete itinerary")
    segments = []
    from bot.services.purchase_followup import flight_airports
    for leg in legs:
        for segment in leg["segments"]:
            segments.append({
                **flight_airports(segment),
                "from": _plain_location(segment.get("from")),
                "to": _plain_location(segment.get("to")),
                "departure_at": segment.get("departure_at"),
                "arrival_at": segment.get("arrival_at"),
                "flight": segment.get("voyage_no") or segment.get("flight_number"),
                "carrier": segment.get("carrier") or segment.get("airline"),
                "from_geo_point_id":segment.get("from_geo_point_id"),
                "to_geo_point_id":segment.get("to_geo_point_id"),
                **_segment_review_terms(segment),
            })
    first_leg = legs[0] if legs else {}
    last_leg = legs[-1] if legs else {}
    checkout_ref = offer.get("checkout_ref") or {}
    round_trip=bool(checkout_ref.get("return_departure_at"))
    return_at=checkout_ref.get("return_departure_at")
    split=[i for i,seg in enumerate(segments) if return_at and seg.get("departure_at")==return_at]
    outbound_end=segments[split[0]-1] if round_trip and len(split)==1 and split[0]>0 else segments[-1] if segments and not round_trip else {}
    inbound_end=segments[-1] if round_trip and len(split)==1 and split[0]>0 else {}
    price = offer.get("price") or {}
    variants = offer.get("variants") or []
    conditions = (variants[0].get("conditions") or {}) if isinstance(variants,list) and variants and isinstance(variants[0],dict) else {}
    conditions = conditions if isinstance(conditions,dict) else {}
    return {
        "from": (segments[0]["from"] if segments and segments[0]["from"]!="—" else _plain_location(first_leg.get("from"))),
        "to": outbound_end["to"] if outbound_end.get("to") not in (None,"","—") else ("—" if round_trip else _plain_location(last_leg.get("to"))),
        "departure_at": offer.get("departure_at") or (segments[0]["departure_at"] if segments else None),
        "arrival_at": offer.get("arrival_at") or outbound_end.get("arrival_at"),
        "return_departure_at":checkout_ref.get("return_departure_at"),
        "return_arrival_at":inbound_end.get("arrival_at") if round_trip else None,
        "self_transfer":bool(checkout_ref.get("is_multi_pnr") or checkout_ref.get("checkout_parts") or offer.get("has_self_transfer") or offer.get("is_multi_pnr") or _segment_self_transfer(offer)),
        "fare_conditions": _stable_fare_conditions(conditions),
        "domestic_ru": _domestic_avia_segments(segments),
        "price_amount": price.get("amount"),
        "price_currency": price.get("currency") or "RUB",
        "service_class": checkout_ref.get("service_class") or "Y",
        "fare_family": conditions.get("fare_family"),
        "baggage": "Условия указаны отдельно по сегментам" if any("fare_conditions" in seg for seg in segments) else _format_baggage(conditions),
        "segments": segments,
    }


def _format_offer(offer: dict) -> str:
    raw_price = (offer.get("price") or {}).get("amount")
    try:
        price = float(raw_price)
        price_text = format_price(price) if not isinstance(raw_price, bool) and math.isfinite(price) and price > 0 else "цена не указана"
    except (TypeError, ValueError, OverflowError):
        price_text = "цена не указана"
    legs = offer.get("legs") or []
    outbound = legs[0] if isinstance(legs, list) and legs and isinstance(legs[0], dict) else {}
    segments = outbound.get("segments") or []
    segments = [seg for seg in segments if isinstance(seg, dict)] if isinstance(segments, list) else []
    flight_numbers = ", ".join(
        str(segment.get("voyage_no")) for segment in segments if segment.get("voyage_no")
    ) or "—"
    carriers = ", ".join(str(x) for x in offer.get("carriers") or []) or "—"
    transfer_count = _transfer_count(offer)
    transfers = "прямой" if transfer_count == 0 else f"пересадок: {transfer_count}" if transfer_count < 10**9 else "пересадки неизвестны"

    variants = offer.get("variants") or []
    cheapest = variants[0] if variants else {}
    conditions = cheapest.get("conditions") or {}
    fare_family = conditions.get("fare_family") or "тариф не указан"
    refundable = conditions.get("refundable")
    changeable = conditions.get("changeable")
    refund_text = "возвратный" if refundable is True else ("невозвратный" if refundable is False else "возврат не указан")
    change_text = "изменяемый" if changeable is True else ("без изменений" if changeable is False else "изменения не указаны")

    review = offer.get("review_summary") or {}
    review_line = f"\n⭐ {html.escape(str(review.get('label')))}" if review.get("label") else ""

    return (
        f"<b>{price_text}</b> · {html.escape(carriers)}\n"
        f"✈️ Рейс: {html.escape(flight_numbers)} · {transfers}\n"
        f"🛫 {html.escape(_plain_location(outbound.get('from')))}\n"
        f"🕒 {_format_datetime(offer.get('departure_at'))}\n"
        f"🛬 {html.escape(_plain_location(outbound.get('to')))}\n"
        f"🕒 {_format_datetime(offer.get('arrival_at'))}\n"
        f"⏱ {_format_duration(offer.get('duration_min'))}\n"
        f"🎫 {html.escape(str(fare_family))}: {html.escape(_format_baggage(conditions))}\n"
        f"↩️ {refund_text}; {change_text}"
        f"{review_line}"
    )


@router.callback_query(F.data.startswith("tutufare:"))
async def cb_compare_aviasales(callback: CallbackQuery):
    key = callback.data.split(":", 1)[1]
    payload = tutu_search_cache.get(key) or discovery_archive.get(key)
    meta = (payload or {}).get("meta") or {}
    if (not callback.message or meta.get("kind") != "tutu" or not meta.get("compare_fares") or meta.get("return_date") or meta.get("party") not in (None,{"adults":1,"children":0,"infants":0})
            or meta.get("owner_id") != callback.from_user.id
            or meta.get("chat_id") != callback.message.chat.id):
        await callback.answer("Поиск недоступен. Начните новый.", show_alert=True)
        return
    await callback.answer()
    from bot.handlers.search import _do_search
    await _do_search(callback.message, meta["origin"], meta["destination"], meta["departure_date"],
                     owner_id=callback.from_user.id, replace=True, prefer_tutu=False)


def _nearby_rows(meta):
    from decimal import Decimal, InvalidOperation
    if meta.get("return_date") or meta.get("party") != {"adults":1,"children":0,"infants":0}:
        return []
    try:
        anchor = date.fromisoformat(meta["departure_date"])
    except (ValueError, KeyError, TypeError):
        return []
    result = {}
    for row in meta.get("nearby") or []:
        try:
            day = date.fromisoformat(row["day"])
            if day < date.today() or abs((day-anchor).days) != 1:
                continue
            raw = row.get("price")
            value = Decimal(str(raw)) if raw is not None else None
            if value is not None and (not value.is_finite() or not 0 < value <= 10_000_000):
                continue
            result[day.isoformat()] = format_price(math.ceil(value)).replace("руб.", "₽") if value is not None else "—"
        except (ValueError, KeyError, TypeError, InvalidOperation):
            continue
    return sorted(result.items())


def _append_connection_actions(keyboard,key,meta,offers):
    long_key=meta.get("long_key")
    if isinstance(long_key,str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}",long_key):
        keyboard.inline_keyboard.append([InlineKeyboardButton(text="Длительные пересадки",callback_data=f"tutulist:{long_key}:price:0")])
    if (meta.get("party")=={"adults":1,"children":0,"infants":0} and not meta.get("return_date")
            and not meta.get("direct_only") and meta.get("owner_id")==meta.get("chat_id")
            and not any(_transfer_count(o)==0 for o in offers)):
        keyboard.inline_keyboard.append([InlineKeyboardButton(text="Комбинированные маршруты",callback_data=f"mixfind:{key}")])


def _date_context_text(meta):
    try:
        selected = date.fromisoformat(meta["departure_date"])
    except (ValueError, KeyError, TypeError):
        return ""
    text = f"<b>📅 {selected:%d.%m.%Y}</b> · выбранная дата\n"
    if _nearby_rows(meta):
        text += "<i>Соседние даты: ориентировочные цены Aviasales за 1 взрослого; — нет данных.</i>\n"
    if meta.get("return_date"):
        text += f"<b>Обратно: {_format_date(meta['return_date'])}</b>\n"
    if meta.get("long_connections"):
        text += "⚠️ Длительная пересадка: ожидание более 12 часов.\n"
    return text + "\n"


@router.callback_query(F.data.startswith("tutudate:"))
async def cb_tutu_date(callback: CallbackQuery, state: FSMContext):
    parts = (callback.data or "").split(":")
    if len(parts) != 3 or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", parts[1]):
        await callback.answer("Дата недоступна.", show_alert=True)
        return
    _, key, day = parts
    message = callback.message
    payload = tutu_search_cache.get(key) or discovery_archive.get(key)
    meta = (payload or {}).get("meta") or {}
    if (not message or message.chat.type != "private" or meta.get("kind") != "tutu"
            or callback.from_user.id != meta.get("owner_id") or message.chat.id != meta.get("chat_id")
            or day not in dict(_nearby_rows(meta))):
        await callback.answer("Поиск недоступен. Начните новый.", show_alert=True)
        return
    markup = getattr(message, "reply_markup", None)
    if not markup or not any(b.callback_data == callback.data for row in markup.inline_keyboard for b in row):
        await callback.answer("Карточка уже изменилась.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    from bot.handlers.search import _do_search
    await _do_search(message, meta["origin"], meta["destination"], day,
                     owner_id=callback.from_user.id, replace=True, prefer_tutu=True,
                     party={"adults":1,"children":0,"infants":0})


def _tutu_list_card(key, payload, sort_mode, page):
    from bot.services.results_controller import result_page
    from bot.utils.formatters import format_time
    offers = _sort_offers(payload.get("offers") or [], sort_mode)
    view = result_page(list(enumerate(offers)), page, 8)
    meta = payload.get("meta") or {}
    text = _date_context_text(meta) + f"<b>{'Прямые рейсы' if meta.get('direct_only') else 'Все рейсы'} · {view.total}</b>\n"
    if meta.get("party"):
        party = meta["party"]
        text += f"Цена за группу: {sum(party.values())} пасс.\n"
    lines, buttons = [], []
    for index, offer in view.items:
        info = offer.get("price") or {}
        from bot.services.flight_card_view import fmt_price
        price = fmt_price(info["amount"]) + " ₽"
        dep = format_time(offer.get("departure_at"))
        if not dep:
            legs = offer.get("legs") or []
            segments = legs[0].get("segments") or [] if legs and isinstance(legs[0], dict) else []
            dep = format_time(segments[0].get("departure_at")) if segments and isinstance(segments[0], dict) else ""
        count = _transfer_count(offer)
        stops = "прямой" if count == 0 else f"пересадок: {count}" if count < 10**9 else "пересадки неизвестны"
        lines.append(f"{index+1}. <b>{html.escape(price)}</b> · {html.escape(dep or 'время не указано')} · {stops}")
        buttons.append(InlineKeyboardButton(text=str(index+1), callback_data=f"tutupage:{key}:{index}:{sort_mode}"))
    rows = [buttons[i:i+4] for i in range(0,len(buttons),4)]
    if view.pages > 1:
        rows.append([
            InlineKeyboardButton(text="‹", callback_data=f"tutulist:{key}:{sort_mode}:{view.page-1}" if view.page else "tutunoop"),
            InlineKeyboardButton(text=f"{view.page+1}/{view.pages}", callback_data="tutunoop"),
            InlineKeyboardButton(text="›", callback_data=f"tutulist:{key}:{sort_mode}:{view.page+1}" if view.page+1<view.pages else "tutunoop"),
        ])
    rows.append([InlineKeyboardButton(text=label, style="primary" if sort_mode==sort else None, callback_data=f"tutulist:{key}:{sort}:0")
                 for sort,label in (("price","Цена"),("time","Время"),("stops","Пересадки"))])
    nearby = _nearby_rows(meta)
    if nearby:
        rows.append([InlineKeyboardButton(text=f"{format_date_short(day)} · {price}",callback_data=f"tutudate:{key}:{day}") for day,price in nearby])
    rows.append([InlineKeyboardButton(text="Изменить обратную дату" if meta.get("return_date") else "Туда и обратно",callback_data=f"tuturet:{key}:start")])
    rows.append([InlineKeyboardButton(text="Новый поиск",callback_data="menu:search")])
    keyboard=InlineKeyboardMarkup(inline_keyboard=rows)
    _append_connection_actions(keyboard,key,meta,offers)
    return text+"\n"+"\n".join(lines)+"\n\n<i>Цена на момент поиска; проверьте перед оплатой.</i>", keyboard


def _tutu_rich_list(payload, sort_mode, page):
    from bot.services.results_controller import result_page, compact_table_block
    from bot.services.flight_card_view import fmt_price
    from bot.utils.formatters import format_time
    view = result_page(list(enumerate(_sort_offers(payload.get("offers") or [], sort_mode))), page, 8)
    rows = []
    for index, offer in view.items:
        legs = offer.get("legs") or []
        segments = [seg for leg in legs if isinstance(leg, dict)
                    for seg in (leg.get("segments") or []) if isinstance(seg, dict)]
        outbound = segments
        ref = offer.get("checkout_ref") or {}
        if isinstance(ref, dict) and ref.get("return_departure_at"):
            split = next((i for i, seg in enumerate(segments) if seg.get("departure_at")==ref["return_departure_at"]), None)
            outbound = segments[:split] if split is not None else []
        dep = outbound[0].get("departure_at") if outbound else offer.get("departure_at")
        arr = outbound[-1].get("arrival_at") if outbound else None
        dep_label = format_time(dep) or "—"
        arr_label = format_time(arr) or "—"
        if isinstance(dep, str) and isinstance(arr, str) and len(dep)>=10 and len(arr)>=10:
            try:
                offset = (date.fromisoformat(arr[:10])-date.fromisoformat(dep[:10])).days
                if offset:
                    arr_label += f" {offset:+d}д"
            except ValueError:
                pass
        count = _transfer_count(offer)
        stops = str(count) if count < 10**9 else "—"
        price = fmt_price(offer["price"]["amount"])
        rows.append((index+1, dep_label, arr_label, stops, price))
    meta = payload.get("meta") or {}
    title = f"{'Прямые рейсы' if meta.get('direct_only') else 'Все рейсы'} · {meta.get('departure_date') or ''} · {view.total} вар."
    party = meta.get("party")
    if party:
        title += f" · {sum(party.values())} пасс."
    if meta.get("return_date"):
        title += f" · обратно {meta['return_date']}"
    blocks=[{"type":"paragraph", "text":title},
            compact_table_block(("№", "Вылет", "Прилёт", "Пер.", "Цена ₽"), rows, right=(4,))]
    if not rows:
        blocks=[blocks[0], {"type":"paragraph", "text":"Варианты не найдены."}]
    if meta.get("long_connections"):
        blocks.append({"type":"paragraph","text":"⚠️ Длительные пересадки: ожидание более 12 часов."})
    if meta.get("return_date"):
        blocks.append({"type":"paragraph", "text":"Время указано для перелёта туда, пересадки и цена — за весь маршрут."})
    if _nearby_rows(meta):
        blocks.append({"type":"paragraph", "text":"Соседние даты: ориентировочные цены Aviasales за 1 взрослого; — нет данных."})
    blocks.append({"type":"paragraph", "text":"Выберите номер рейса. Время местное. Проверьте цену перед оплатой."})
    return InputRichMessage(blocks=blocks, skip_entity_detection=True)


@router.callback_query(F.data.startswith("tutulist:"))
async def cb_tutu_list(callback: CallbackQuery):
    message=callback.message
    if not message:
        await callback.answer("Карточка недоступна.",show_alert=True)
        return
    lock=(message.chat.id,getattr(message,"message_id",None))
    if lock in _active_carousel_updates:
        await callback.answer("Карточка обновляется.")
        return
    _active_carousel_updates.add(lock)
    try:
        await _cb_tutu_list_locked(callback)
    finally:
        _active_carousel_updates.discard(lock)


async def _cb_tutu_list_locked(callback: CallbackQuery):
    parts = (callback.data or "").split(":")
    if len(parts)!=4 or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",parts[1]) or parts[2] not in ("price","stops","time") or not re.fullmatch(r"[0-9]{1,4}",parts[3]):
        await callback.answer("Некорректная страница.", show_alert=True)
        return
    _, key, sort_mode, page = parts
    payload = tutu_search_cache.get(key) or discovery_archive.get(key)
    meta = (payload or {}).get("meta") or {}
    message = callback.message
    if not message or not payload or meta.get("kind") != "tutu" or meta.get("owner_id") != callback.from_user.id or meta.get("chat_id") != message.chat.id:
        await callback.answer("Поиск недоступен.", show_alert=True)
        return
    markup = getattr(message,"reply_markup",None)
    if not markup or not any(b.callback_data==callback.data for row in markup.inline_keyboard for b in row):
        await callback.answer("Карточка уже изменилась.", show_alert=True)
        return
    text, markup = _tutu_list_card(key,payload,sort_mode,int(page))
    await callback.answer()
    from aiogram.exceptions import TelegramBadRequest
    try:
        from bot.services.ticket_presentation import replace_text, replace_rich
        if isinstance(message, Message):
            try:
                rich = _tutu_rich_list(payload,sort_mode,int(page))
                if await replace_rich(message,rich,markup):
                    return
            except (ValueError,TypeError,KeyError,AttributeError):
                logger.warning("Rich table unavailable; using ordinary list")
        await replace_text(message,text,reply_markup=markup,disable_web_page_preview=True)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise


def _visual_caption(meta, index, total):
    text = f"<b>Вариант {index+1} из {total}</b>"
    party = meta.get("party")
    if party:
        text += f" · {sum(party.values())} пасс."
    text += "\nПроверьте итоговую цену перед оплатой."
    if meta.get("long_connections"):
        text += "\n⚠️ Длительная пересадка: более 12 часов."
    if _nearby_rows(meta):
        text += "\nСоседние даты — ориентировочные цены Aviasales за 1 взрослого."
    return text


def _with_avia_party(summary,ref):
    from bot.services.tutu_mcp import avia_party_counts
    a,c,i=avia_party_counts(ref)
    if a+c+i==1 and not (summary.get("self_transfer") or summary.get("return_departure_at")):
        return summary
    return {**summary,"product":"avia","passenger_count":a+c+i,
            "passengers_full":a,"passengers_child":c,"passengers_infant":i}


def _stable_fare_conditions(conditions):
    # Explicit, public fare facts only. Keep the same representation after restart.
    if not isinstance(conditions,dict):
        return {}
    result={k:conditions[k] for k in ("fare_family","refundable","changeable","exchangeable")
            if k in conditions and type(conditions[k]) in (str,bool,type(None))}
    for key in ("baggage","cabin_baggage","carry_on"):
        bag=conditions.get(key)
        if isinstance(bag,dict):
            result[key]={k:bag[k] for k in ("included","pieces","kg","weight_kg","dimensions")
                         if k in bag and type(bag[k]) in (str,int,float,bool,type(None))}
    return result


def _segment_review_terms(segment):
    result={}
    terms=_stable_fare_conditions(segment.get("conditions"))
    if terms:
        result["fare_conditions"]=terms
        result["baggage"]=_format_baggage(terms)
    cabin=segment.get("service_class") or segment.get("cabin")
    if isinstance(cabin,str) and cabin:
        result["service_class"]=cabin
    connection=segment.get("connection")
    if isinstance(connection,dict) and type(connection.get("self_transfer")) is bool:
        result["self_transfer"]=connection["self_transfer"]
    return result


def _domestic_avia_segments(segments):
    from bot.services.city_resolver import city_resolver
    if not segments:
        return False
    for segment in segments:
        for field in ("from","to"):
            value=segment.get(field)
            if not isinstance(value,str):
                return False
            codes=re.findall(r"\(([A-Z]{3})\)|,\s*([A-Z]{3})(?:\s|,|$)",value)
            codes={a or b for a,b in codes}
            if len(codes)!=1 or city_resolver.airport_countries.get(next(iter(codes)))!="RU":
                return False
    return True


def _segment_self_transfer(offer):
    legs=offer.get("legs") or []
    if not isinstance(legs,list):
        return False
    return any(isinstance(seg,dict) and isinstance(seg.get("connection"),dict) and seg["connection"].get("self_transfer") is True
               for leg in legs if isinstance(leg,dict) and isinstance(leg.get("segments"),list) for seg in leg["segments"])


def _complex_offer(offer):
    ref=offer.get("checkout_ref") or {}
    return bool(ref.get("return_departure_at") or ref.get("is_round_trip") or ref.get("is_multi_pnr") or ref.get("checkout_parts") or offer.get("has_self_transfer") or offer.get("is_multi_pnr") or (offer.get("booking_summary") or {}).get("self_transfer") or _segment_self_transfer(offer))


def _format_complex_offer(offer):
    summary=offer.get("booking_summary") or {}
    if not summary.get("segments"):
        try:
            summary=_booking_summary(offer)
        except (ValueError,TypeError,AttributeError,KeyError):
            ref=offer.get("checkout_ref") or {}
            summary={"self_transfer":bool(ref.get("is_multi_pnr") or ref.get("checkout_parts") or offer.get("has_self_transfer") or offer.get("is_multi_pnr")),
                     "return_departure_at":ref.get("return_departure_at"),"segments":[]}
    if _segment_self_transfer(offer):
        summary={**summary,"self_transfer":True}
    price=summary.get("price_amount") or (offer.get("price") or {}).get("amount")
    try:
        amount=float(price)
        price_label=format_price(amount) if not isinstance(price,bool) and math.isfinite(amount) and amount>0 else "Цена не указана"
    except (ValueError,TypeError,OverflowError):
        price_label="Цена не указана"
    label=("Туда и обратно" if summary.get("return_departure_at") else "Маршрут с самостоятельной пересадкой" if summary.get("self_transfer") else "Рейс с пересадкой")
    lines=[f"<b>{label} · {html.escape(price_label)}</b>"]
    if not summary.get("segments"):
        lines.append("Сведения о сегментах неполные. Проверьте маршрут на сайте Туту.")
    for seg in summary.get("segments") or []:
        lines.append(f"{html.escape(str(seg.get('flight') or '—'))} · {html.escape(str(seg.get('from') or '—'))} → {html.escape(str(seg.get('to') or '—'))}\n{html.escape(_format_datetime(seg.get('departure_at')))} → {html.escape(_format_datetime(seg.get('arrival_at')))}")
        if seg.get("baggage"):
            lines.append(html.escape(str(seg["baggage"])))
        if seg.get("self_transfer") is True:
            lines.append("⚠️ Далее — самостоятельная пересадка.")
    if summary.get("self_transfer"):
        lines.append("⚠️ Самостоятельная пересадка: отдельные билеты, стыковка не защищена. Уточните повторную регистрацию и багаж.")
    if summary.get("service_class"):
        lines.append("Класс: "+html.escape(str(summary["service_class"])))
    if summary.get("baggage"):
        lines.append(html.escape(str(summary["baggage"])))
    return "\n\n".join(lines)


def _return_calendar(key,first,month):
    markup=calendar_keyboard("rt",month.year,month.month)
    for row in markup.inline_keyboard:
        for button in row:
            action=button.callback_data or ""
            if action.startswith("calnav:rt:"):
                value=action.rsplit(":",1)[1]
                button.callback_data=f"tuturet:{key}:{value}" if value>=first.strftime("%Y-%m") else "calnoop"
            elif action.startswith("caldate:rt:"):
                day=action.rsplit(":",1)[1]
                button.callback_data=f"tuturetd:{key}:{day}" if day>=first.isoformat() else "calnoop"
                if button.callback_data=="calnoop":
                    button.text="·"
            elif action=="calcancel:rt":
                button.callback_data=f"tutulist:{key}:stops:0"
    return markup


def _return_context(callback,key):
    payload=tutu_search_cache.get(key) or discovery_archive.get(key)
    meta=(payload or {}).get("meta") or {}
    msg=callback.message
    if not msg or msg.chat.type!="private" or meta.get("kind")!="tutu" or meta.get("owner_id")!=callback.from_user.id or meta.get("chat_id")!=msg.chat.id:
        return None
    markup=msg.reply_markup
    if not markup or not any(b.callback_data==callback.data for row in markup.inline_keyboard for b in row):
        return None
    from bot.handlers.travel import _ground_day
    if not _ground_day(meta.get("departure_date")) or not meta.get("origin") or not meta.get("destination"):
        return None
    return meta


@router.callback_query(F.data.startswith("tuturet:"))
async def choose_return_date(callback: CallbackQuery):
    parts=(callback.data or "").split(":")
    meta=_return_context(callback,parts[1]) if len(parts)==3 else None
    if not meta:
        await callback.answer("Поиск недоступен. Повторите поиск.",show_alert=True)
        return
    first=date.fromisoformat(meta["departure_date"])
    try:
        month=first.replace(day=1) if parts[2]=="start" else date.fromisoformat(parts[2]+"-01")
        if month<first.replace(day=1):
            raise ValueError("Invalid month")
    except ValueError:
        await callback.answer("Дата недоступна.",show_alert=True)
        return
    from bot.services.ticket_presentation import replace_text
    await callback.answer()
    await replace_text(callback.message,f"Выберите дату обратного вылета. Туда: <b>{first:%d.%m.%Y}</b>.",reply_markup=_return_calendar(parts[1],first,month))


@router.callback_query(F.data.startswith("tuturetd:"))
async def search_return_date(callback: CallbackQuery):
    parts=(callback.data or "").split(":")
    meta=_return_context(callback,parts[1]) if len(parts)==3 else None
    from bot.handlers.travel import _ground_day
    if not meta or not _ground_day(parts[2]) or parts[2]<meta["departure_date"]:
        await callback.answer("Дата недоступна.",show_alert=True)
        return
    from bot.services.ticket_presentation import replace_text
    await callback.answer()
    progress=await replace_text(callback.message,"Ищу рейсы туда и обратно…",reply_markup=None)
    ok=await _run_tutu_search(progress,meta["origin"],meta["destination"],meta["departure_date"],
        owner_id=callback.from_user.id,progress_message=progress,party=meta.get("party"),return_date=parts[2])
    if not ok:
        await progress.edit_text("Не удалось получить подходящие предложения туда и обратно. Выберите другую дату.",
            reply_markup=_return_calendar(parts[1],date.fromisoformat(meta["departure_date"]),date.fromisoformat(parts[2]).replace(day=1)))


@router.callback_query(F.data.startswith("tutuview:"))
async def cb_tutu_view(callback: CallbackQuery):
    parts=(callback.data or "").split(":")
    if len(parts)!=5 or parts[4] not in ("compact","detailed"):
        await callback.answer("Недоступный вид карточки.",show_alert=True)
        return
    try:
        index=int(parts[2])
    except ValueError:
        await callback.answer("Недоступный билет.",show_alert=True)
        return
    markup=getattr(callback.message,"reply_markup",None)
    if not markup or not any(b.callback_data==callback.data for row in markup.inline_keyboard for b in row):
        await callback.answer("Карточка уже изменилась.",show_alert=True)
        return
    await _show_carousel_page(callback,parts[1],index,parts[3],flight_mode=parts[4])
