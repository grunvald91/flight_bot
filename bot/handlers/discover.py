import html
import logging
import re
from datetime import datetime

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.handlers.tutu import _booking_summary, _format_offer
from bot.keyboards.calendar_kb import calendar_keyboard
from bot.keyboards.common_kb import search_input_keyboard
from bot.services.city_resolver import city_resolver
from bot.services.discovery_archive import can_open_result, discovery_archive
from bot.widgets.offers import send_offers_widget
from bot.services.international_discovery import discover_international_offers
from bot.services.tutu_mcp import tutu_search_cache
from bot.states.search import InternationalDiscoveryStates
from bot.utils.parsers import _parse_date

logger = logging.getLogger(__name__)
router = Router()


@router.message(Command("discover"))
async def cmd_discover(message: Message, state: FSMContext):
    await _start_discovery(message, state)


@router.callback_query(F.data == "menu:discover")
async def cb_discover_start(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await _start_discovery(callback.message, state)


async def _start_discovery(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(InternationalDiscoveryStates.choosing_origin)
    await message.answer(
        "<b>🌍 Куда дешевле за границу</b>\n\n"
        "Укажите город вылета. Пункт назначения выбирать не нужно.\n"
        "Например: <code>Москва</code>, <code>Сочи</code> или <code>MOW</code>.",
        reply_markup=search_input_keyboard(),
    )


@router.message(InternationalDiscoveryStates.choosing_origin)
async def discovery_origin(message: Message, state: FSMContext):
    origin = city_resolver.resolve((message.text or "").strip())
    if not origin:
        await message.answer("Город не найден. Введите название или IATA-код ещё раз:")
        return

    origin_name = city_resolver.get_city_name(origin)
    await state.update_data(discovery_origin=origin, discovery_origin_name=origin_name)
    await state.set_state(InternationalDiscoveryStates.choosing_date)
    await message.answer(
        f"Вылет из: <b>{html.escape(origin_name)} ({origin})</b>\n\n"
        "Выберите дату вылета в календаре:",
        reply_markup=calendar_keyboard("discover"),
    )


@router.callback_query(F.data.startswith("caldate:discover:"))
async def discovery_calendar_date(callback: CallbackQuery, state: FSMContext):
    departure_date = (callback.data or "").split(":", 2)[2]
    data = await state.get_data()
    origin = data.get("discovery_origin")
    if not origin:
        await callback.answer("Поиск устарел. Начните заново.", show_alert=True)
        return
    await state.clear()
    await callback.message.edit_text(
        f"Выбрана дата: <b>{_format_date(departure_date)}</b>"
    )
    await callback.answer()
    await _run_discovery(callback.message, origin, departure_date,
                         owner_id=callback.from_user.id)


@router.message(InternationalDiscoveryStates.choosing_date)
async def discovery_text_date(message: Message, state: FSMContext):
    departure_date = _parse_date((message.text or "").strip())
    if not departure_date:
        await message.answer(
            "Выберите дату в календаре или введите её в формате <code>ДД.ММ</code>."
        )
        return
    data = await state.get_data()
    await state.clear()
    await _run_discovery(message, data["discovery_origin"], departure_date)


async def _run_discovery(message: Message, origin: str, departure_date: str,
                         owner_id: int | None = None):
    origin_name = city_resolver.get_city_name(origin)
    progress = await message.answer(
        f"<b>Подробный поиск билетов за границу</b>\n\n"
        f"Вылет из: <b>{html.escape(origin_name)}</b>\n"
        f"Дата: <b>{_format_date(departure_date)}</b>\n\n"
        "Проверяю найденные зарубежные направления и ищу конкретные билеты через Туту. "
        "Такой поиск занимает больше времени, зато результат будет точнее."
    )

    last_progress_text = ""

    async def update_progress(checked: int, total: int, found: int) -> None:
        nonlocal last_progress_text
        text = (
            f"<b>Подробный поиск билетов за границу</b>\n\n"
            f"Вылет из: <b>{html.escape(origin_name)}</b>\n"
            f"Дата: <b>{_format_date(departure_date)}</b>\n\n"
            f"Проверено через Туту: <b>{checked} из {total}</b>\n"
            f"Подтверждённых направлений: <b>{found}</b>\n\n"
            "⏳ Проверка продолжается; результат появится после завершения всех маршрутов."
        )
        if text != last_progress_text:
            await progress.edit_text(text)
            last_progress_text = text

    try:
        offers = await discover_international_offers(
            origin,
            departure_date,
            progress_callback=update_progress,
        )
    except Exception as exc:
        logger.exception("International discovery failed: %s", exc)
        await progress.edit_text(
            "Не удалось получить международные направления. Попробуйте ещё раз немного позже."
        )
        return

    if not offers:
        if offers.unverified:
            await progress.edit_text(
                f"Проверено маршрутов: <b>{offers.checked}</b>; "
                f"непроверенных: <b>{offers.unverified}</b>. "
                "Подтверждённых билетов нет. Попробуйте повторить поиск позже."
            )
            return
        await progress.edit_text(
            f"На {_format_date(departure_date)} не удалось найти подтверждённые "
            "международные варианты среди направлений, полученных от источника. Попробуйте другую дату."
        )
        return

    if offers.unverified:
        coverage_note = (
            f"⚠️ Проверено маршрутов: <b>{offers.checked}</b>; "
            f"непроверенных: <b>{offers.unverified}</b>. "
            "Среди непроверенных может быть билет дешевле. Ниже все подтверждённые варианты "
            "по возрастанию цены; первый — самый дешёвый только среди проверенных."
        )
    else:
        coverage_note = (
            f"Проверено маршрутов: <b>{offers.checked}</b>.\n"
            "Ниже все подтверждённые варианты по возрастанию цены "
            "для 1 взрослого в экономклассе."
        )
    await progress.edit_text(
        f"<b>🌍 Из {html.escape(origin_name)} за границу — {_format_date(departure_date)}</b>\n"
        + coverage_note
    )
    scope = {"owner_id": owner_id if owner_id is not None else
             getattr(getattr(message, "from_user", None), "id", None),
             "chat_id": getattr(getattr(message, "chat", None), "id", None)}
    search_key = tutu_search_cache.put({
        "offers": offers,
        "meta": {"origin": origin, "departure_date": departure_date,
                 "unverified": offers.unverified, "kind": "discover", **scope},
    })
    archive_saved = True
    try:
        discovery_archive.put(search_key, {
            "offers": offers,
            "booking_summaries": [_booking_summary(offer) for offer in offers],
            "meta": {"origin": origin, "departure_date": departure_date,
                     "unverified": offers.unverified, "kind": "discover", **scope},
        })
    except Exception:
        archive_saved = False
        logger.exception("Could not save search results")
        await progress.edit_text(
            f"<b>🌍 Из {html.escape(origin_name)} за границу — {_format_date(departure_date)}</b>\n"
            + coverage_note + "\n⚠️ Не удалось сохранить результаты для просмотра после перезапуска."
        )
    if archive_saved and await send_offers_widget(
        message.bot, message.chat.id, search_key,
        discovery_archive.get(search_key), "discover",
    ):
        return
    await message.answer(
        _format_discovery_card(offers[0], 0, len(offers)),
        disable_web_page_preview=True,
        reply_markup=_discovery_keyboard(search_key, offers, 0),
    )


@router.callback_query(F.data.startswith("discpage:"))
async def discovery_page(callback: CallbackQuery):
    try:
        _, search_key, raw_index = (callback.data or "").split(":", 2)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",search_key) or not re.fullmatch(r"[0-9]{1,5}",raw_index):
            raise ValueError
        index = int(raw_index)
    except (TypeError, ValueError):
        await callback.answer("Некорректная страница", show_alert=True)
        return

    payload = tutu_search_cache.get(search_key)
    archived = payload is None
    if archived:
        try:
            payload = discovery_archive.get(search_key)
        except Exception:
            logger.exception("Could not load display-only search archive")
    if not payload:
        await callback.answer("Архив результатов недоступен. Повторите поиск.", show_alert=True)
        return
    offers = payload.get("offers") or []
    if not payload or not payload.get("offers"):
        await callback.answer("Результаты поиска не найдены.", show_alert=True)
        return
    # Old display-only archives did not have a kind; keep those readable.
    meta=payload.get("meta") or {}
    message=getattr(callback,"message",None)
    markup=getattr(message,"reply_markup",None)
    if (not message or meta.get("kind") not in (None,"discover")
            or not can_open_result(payload,callback)
            or (markup and not any(b.callback_data==callback.data for row in markup.inline_keyboard for b in row))
            or not 0<=index<len(offers)):
        await callback.answer("Карточка устарела или поиск недоступен.",show_alert=True)
        return
    if isinstance(message,Message) and not markup:
        await callback.answer("Карточка устарела.",show_alert=True)
        return
    lock=(getattr(getattr(callback,"from_user",None),"id",None),getattr(getattr(message,"chat",None),"id",None),getattr(message,"message_id",None))
    if lock in _ACTIVE_DISCOVERY_CHECKOUT:
        await callback.answer("Проверяю выбранный рейс…")
        return
    card = _format_discovery_card(offers[index], index, len(offers))
    if archived:
        card += ("\n\n⚠️ Это сохранённые результаты. Цена и доступность "
                 "определяются Туту при открытии ссылки; перед оплатой проверьте их.")
        unverified = (payload.get("meta") or {}).get("unverified") or 0
        if unverified:
            card += (f" При этом {unverified} непроверенных маршрутов: "
                     "среди них может быть более дешёвый билет.")
    await callback.message.edit_text(
        card,
        disable_web_page_preview=True,
        reply_markup=_discovery_keyboard(search_key, offers, index),
    )
    await callback.answer()


def _discovery_route(offer,meta):
    """Use the original search route, never guess from an airport or a country name."""
    origin=meta.get("origin")
    dest=(offer.get("_discovery") or {}).get("destination_code")
    summary=offer.get("booking_summary") or {}
    if not dest:
        dest=summary.get("search_destination")
    if not all(isinstance(v,str) and re.fullmatch(r"[A-Z]{3}",v) for v in (origin,dest)) or origin==dest:
        return None
    return {**meta,"origin":origin,"destination":dest,"mode":"avia",
            "party":{"adults":1,"children":0,"infants":0}}


async def _selected_discovery_offer(callback: CallbackQuery) -> tuple[dict,dict] | None:
    try:
        _, key, raw_index = (callback.data or "").split(":", 2)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",key) or not re.fullmatch(r"[0-9]{1,5}",raw_index):
            raise ValueError
        index = int(raw_index)
    except (ValueError, TypeError):
        await callback.answer("Некорректный билет", show_alert=True)
        return None
    try:
        payload = tutu_search_cache.get(key) or discovery_archive.get(key)
    except Exception:
        logger.exception("Could not open saved discovery offer")
        payload = None
    meta=(payload or {}).get("meta") or {}
    message=callback.message
    markup=getattr(message,"reply_markup",None)
    if (not payload or not message or meta.get("kind")!="discover"
            or meta.get("owner_id")!=callback.from_user.id or meta.get("chat_id")!=message.chat.id
            or not can_open_result(payload,callback)
            or not markup or not any(b.callback_data==callback.data for row in markup.inline_keyboard for b in row)):
        await callback.answer("Поиск недоступен или карточка устарела. Повторите поиск.",show_alert=True)
        return None
    offers=payload.get("offers") or []
    if not 0<=index<len(offers) or not isinstance(offers[index],dict):
        await callback.answer("Билет недоступен в сохранённых результатах.",show_alert=True)
        return None
    return offers[index],meta


_ACTIVE_DISCOVERY_CHECKOUT=set()


async def _open_discovery_checkout(callback, *, use_profile=True):
    selected=await _selected_discovery_offer(callback)
    if selected is None:
        return
    offer,meta=selected
    from bot.handlers.travel import open_selected_travel_offer, _travel_site_link
    from bot.services.travel_checkout import valid_date
    route=_discovery_route(offer,meta)
    if not valid_date(offer,meta.get("departure_date")):
        await callback.answer("Дата рейса прошла или не подтверждена. Повторите поиск.",show_alert=True)
        return
    if route is None:
        # Legacy archive rows may lack the destination code. Never reconstruct
        # a checkout ref or silently select a different airport/route.
        await callback.answer()
        await callback.message.answer("Для сохранённого билета не хватает данных повторной проверки. Выполните новый поиск.")
        await _travel_site_link(callback,offer,"avia",meta,verified=False)
        return
    lock=(callback.from_user.id,callback.message.chat.id,getattr(callback.message,"message_id",None))
    if lock in _ACTIVE_DISCOVERY_CHECKOUT:
        await callback.answer("Проверяю выбранный рейс…")
        return
    _ACTIVE_DISCOVERY_CHECKOUT.add(lock)
    try:
        await open_selected_travel_offer(callback,offer,"avia",route,use_profile=use_profile)
    finally:
        _ACTIVE_DISCOVERY_CHECKOUT.discard(lock)


@router.callback_query(F.data.startswith("discbuy:"))
async def discovery_buy_link(callback: CallbackQuery):
    # Existing primary buttons now share the protected checkout path.
    await _open_discovery_checkout(callback)


@router.callback_query(F.data.startswith("discbook:"))
async def discovery_book_with_profile(callback: CallbackQuery):
    # Backward compatibility for already sent cards.
    await _open_discovery_checkout(callback)


@router.callback_query(F.data.startswith("discsite:"))
async def discovery_site(callback: CallbackQuery):
    await _open_discovery_checkout(callback,use_profile=False)


def _format_date(value: str) -> str:
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return value


def _format_discovery_card(offer: dict, index: int, total: int) -> str:
    discovery = offer.get("_discovery") or {}
    country = html.escape(str(discovery.get("country") or "Страна не определена"))
    city = html.escape(str(discovery.get("city") or "Город не определён"))
    return (
        f"<b>Вариант {index + 1} из {total}</b> · по цене среди проверенных\n\n"
        f"🌍 <b>{country} — {city}</b>\n"
        f"🎟 <b>Только туда</b>\n\n"
        f"{_format_offer(offer)}\n\n"
        "⚠️ Цена подтверждена на момент поиска, но может измениться до оформления. "
        "Перед оплатой проверьте итоговую стоимость и условия тарифа."
    )


def _discovery_keyboard(
    search_key: str,
    offers: list[dict],
    index: int,
) -> InlineKeyboardMarkup:
    offer = offers[index]
    rows: list[list[InlineKeyboardButton]] = []
    checkout_ref = offer.get("checkout_ref")
    checkout_ref = checkout_ref if isinstance(checkout_ref,dict) else {}
    if checkout_ref or offer.get("offer_id"):
        rows.append([InlineKeyboardButton(text="Купить билет",style="success",
            callback_data=f"discbuy:{search_key}:{index}")])
        rows.append([InlineKeyboardButton(text="Оформить на сайте Туту",
            callback_data=f"discsite:{search_key}:{index}")])

    previous_cb = f"discpage:{search_key}:{index - 1}" if index > 0 else "calnoop"
    next_cb = f"discpage:{search_key}:{index + 1}" if index + 1 < len(offers) else "calnoop"
    if len(offers)>1:
        rows.append([
            InlineKeyboardButton(text="◀️", callback_data=previous_cb),
            InlineKeyboardButton(text=f"{index + 1}/{len(offers)}", callback_data="calnoop"),
            InlineKeyboardButton(text="▶️", callback_data=next_cb),
        ])

    search_url = offer.get("search_results_url") or checkout_ref.get("search_results_url")
    from bot.handlers.travel import _ground_url
    extras=[]
    if _ground_url(search_url):
        extras.append(InlineKeyboardButton(text="Все рейсы", url=_ground_url(search_url)))

    country_code = str((offer.get("_discovery") or {}).get("country_code") or "").upper()
    if re.fullmatch(r"[A-Z]{2}",country_code):
        extras.append(InlineKeyboardButton(text="Виза и документы",callback_data=f"entry:{country_code}"))
    if extras:
        rows.append(extras)

    rows.append([
        InlineKeyboardButton(text="Новый поиск", callback_data="menu:discover")
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)
