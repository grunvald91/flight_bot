import logging
import html
from datetime import date

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from bot.services.city_resolver import city_resolver
from bot.services.aviasales_api import aviasales_api
from bot.utils.formatters import format_price, format_date_full, format_transfers
from database.models import PriceSubscription
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


async def notify_price_drop(bot: Bot, telegram_id: int, sub: PriceSubscription,
                            current_price: int, ticket: dict, *, direct_only: bool = False):
    """Отправляет уведомление о снижении цены."""
    mode = getattr(sub, "transport", "avia")
    if mode in {"railway", "bus", "etrain"}:
        return await _notify_ground(bot, telegram_id, sub, current_price, ticket, mode)
    origin_name = html.escape(city_resolver.get_city_name(sub.origin))
    dest_name = html.escape(city_resolver.get_city_name(sub.destination))

    old_price_str = format_price(sub.last_price) if sub.last_price else "неизвестно"
    new_price_str = format_price(current_price)

    diff = ""
    if sub.last_price and sub.last_price > current_price:
        saved = sub.last_price - current_price
        diff = f"\n   Экономия: {format_price(saved)}"

    depart = format_date_full(ticket.get("departure_at", ""))
    stops = ticket.get("transfers", ticket.get("number_of_changes"))
    transfers = format_transfers(stops) if isinstance(stops, int) else "Пересадки не указаны"
    airline_code = ticket.get("airline", "")
    airline = html.escape(city_resolver.get_airline_name(airline_code) or "") if airline_code else ""

    departure = str(ticket.get("departure_at") or "")[:10]
    return_day = sub.return_date.isoformat() if sub.return_date else None
    search_link = aviasales_api.build_ticket_link(ticket, sub.origin, sub.destination, departure, return_day)
    title = "Цена снизилась!" if sub.last_price and current_price < sub.last_price else "Цена достигла вашего лимита!"

    # Информация о дате подписки
    sub_date_info = ""
    if sub.depart_date:
        sub_date_info = f"\n   Дата подписки: {sub.depart_date.strftime('%d.%m.%Y')}"
    else:
        sub_date_info = "\n   Мониторинг: ближайшие 30 дней"

    text = (
        f"🔔 <b>{title}</b>\n\n"
        f"   {origin_name} ({sub.origin}) -> {dest_name} ({sub.destination}){sub_date_info}\n"
        f"   Было: {old_price_str}\n"
        f"   Стало: <b>{new_price_str}</b>{diff}\n"
    )
    if return_day:
        text += f"   Обратно: {return_day}\n"
    text += "   Цена из кэша Aviasales; уточните перед покупкой.\n"
    if airline:
        text += f"   {airline}\n"
    if depart:
        text += f"   {depart}\n"
    text += f"   {transfers}\n"
    rows = []
    try:
        day = date.fromisoformat(departure).isoformat()
        rows.append([InlineKeyboardButton(text="Найти билеты на Туту", style="success",
            callback_data=f"subsearch:{sub.id}:{day}:{int(direct_only)}")])
    except ValueError:
        pass
    rows.extend([
        [InlineKeyboardButton(text="Проверить на Aviasales", url=search_link)],
        [InlineKeyboardButton(text="⚙️ Настроить оповещение", callback_data=f"subcard:{sub.id}")],
        [InlineKeyboardButton(text="🔔 Все оповещения", callback_data="sublist:open")],
    ])

    try:
        await bot.send_message(
            chat_id=telegram_id,
            text=text,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        logger.info("Price drop notification sent to %d: %s-%s", telegram_id, sub.origin, sub.destination)
        return True
    except Exception as e:
        logger.error("Failed to send notification to %d: %s", telegram_id, e)
        return False


async def _notify_ground(bot, telegram_id, sub, current_price, ticket, mode):
    label = {"railway": "🚆 Поезд", "bus": "🚌 Автобус", "etrain": "🚉 Электричка"}[mode]
    title = "Цена снизилась!" if sub.last_price and current_price < sub.last_price else "Цена достигла вашего лимита!"
    old = format_price(sub.last_price) if sub.last_price else "неизвестно"
    text = (f"🔔 <b>{title}</b>\n\n{label}\n"
            f"{html.escape(sub.origin)} → {html.escape(sub.destination)}\n"
            f"📅 {sub.depart_date:%d.%m.%Y}\n"
            f"Было: {old}\nСтало: <b>{format_price(current_price)}</b>\n"
            "Минимальная найденная цена маршрута на Туту для одного взрослого. Проверьте наличие перед покупкой.")
    rows = [[InlineKeyboardButton(text="Открыть расписание" if mode=="etrain" else "Найти билеты на Туту",
        style="success",callback_data=f"subtravel:{sub.id}")]]
    ref = ticket.get("checkout_ref") or {}
    ref = ref if isinstance(ref,dict) else {}
    for url in (ticket.get("search_results_url"), ref.get("search_results_url"), ref.get("fallback_url")):
        if not isinstance(url, str):
            continue
        try:
            parsed = urlsplit(url)
            if parsed.scheme == "https" and not parsed.username and not parsed.password and (
                parsed.hostname == "tutu.ru" or (parsed.hostname or "").endswith(".tutu.ru")
            ):
                rows.append([InlineKeyboardButton(text="Результаты на сайте Туту", url=url)])
                break
        except ValueError:
            continue
    rows.extend([
        [InlineKeyboardButton(text="⚙️ Настроить оповещение", callback_data=f"subcard:{sub.id}")],
        [InlineKeyboardButton(text="🔔 Все оповещения", callback_data="sublist:open")],
    ])
    try:
        await bot.send_message(chat_id=telegram_id, text=text, parse_mode="HTML",
            disable_web_page_preview=True, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        return True
    except Exception:
        logger.exception("Ground price notification failed for subscription %s", sub.id)
        return False
