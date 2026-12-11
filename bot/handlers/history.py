import html
import logging
import re
from datetime import date

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from bot.services.city_resolver import city_resolver
from bot.utils.formatters import format_date_short
from bot.keyboards.common_kb import history_entry_keyboard
from database.crud import get_search_history, get_owned_search_entry

logger = logging.getLogger(__name__)
router = Router()
PAGE_SIZE = 5


@router.message(Command("history"))
async def cmd_history(message: Message, state: FSMContext):
    await state.clear()
    await _show_history(message)


@router.callback_query(F.data == "menu:history")
async def cb_history(callback: CallbackQuery, state: FSMContext):
    if not callback.message or callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Личная история доступна только в личном чате.", show_alert=True)
        return
    await state.clear()
    await callback.answer()
    await _show_history(callback.message, edit=True)


@router.callback_query(F.data.startswith("history:page:"))
async def cb_history_page(callback: CallbackQuery, state: FSMContext):
    if not callback.message or callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Личная история доступна только в личном чате.", show_alert=True)
        return
    raw = (callback.data or "").split(":")[-1]
    if not raw.isascii() or not raw.isdigit() or len(raw) > 8:
        await callback.answer("Страница недоступна.", show_alert=True)
        return
    await state.clear()
    await callback.answer()
    await _show_history(callback.message, edit=True, page=int(raw))


def _is_one_way_route(entry) -> bool:
    return (entry.search_type == "route" and not getattr(entry, "return_date", None)
            and all(isinstance(code, str) and re.fullmatch(r"[A-Z]{3}", code)
                    for code in (entry.origin, entry.destination))
            and entry.origin != entry.destination)


@router.callback_query(F.data.startswith("history:repeat:"))
@router.callback_query(F.data.startswith("history:dated:"))
async def cb_history_repeat(callback: CallbackQuery, state: FSMContext):
    if not callback.message or callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Личная история доступна только в личном чате.", show_alert=True)
        return
    raw = (callback.data or "").split(":")[-1]
    if not raw.isascii() or not raw.isdigit() or len(raw) > 10 or int(raw) > 2147483647:
        await callback.answer("Запись недоступна.", show_alert=True)
        return
    try:
        entry = await get_owned_search_entry(callback.from_user.id, int(raw))
    except Exception:
        logger.warning("Could not load owned search entry; details suppressed")
        await callback.answer("Не удалось открыть запись. Попробуйте позже.", show_alert=True)
        return
    if entry is None or not _is_one_way_route(entry):
        await callback.answer("Запись недоступна.", show_alert=True)
        return
    if (callback.data or "").startswith("history:dated:"):
        departure=getattr(entry,"depart_date",None)
        if not isinstance(departure,date) or departure<date.today():
            await callback.answer("Дата поездки прошла. Выберите новую дату.",show_alert=True)
            return
        from bot.handlers.travel import start_party_search
        await state.clear()
        await callback.answer()
        await start_party_search(callback.message,state,"avia",entry.origin,entry.destination,
                                 departure.isoformat(),callback.from_user.id,edit=True)
        return
    from bot.handlers.search import open_route_calendar
    await state.clear()
    await callback.answer()
    await open_route_calendar(callback.message, state, entry.origin, entry.destination)


def _history_card(entries, page: int, has_next: bool):
    lines = ["<b>📜 История поиска</b>", f"Страница {page + 1}", ""]
    rows = []
    for index, entry in enumerate(entries, 1):
        origin_name = city_resolver.get_city_name(entry.origin)
        if entry.search_type == "route" and entry.destination:
            route = f"{origin_name} → {city_resolver.get_city_name(entry.destination)}"
        else:
            route = f"Дешёвые из {origin_name}"
        date_short = entry.depart_date.strftime("%d.%m.%Y") if entry.depart_date else None
        date_str = f" · {format_date_short(str(entry.depart_date))}" if entry.depart_date else ""
        if getattr(entry, "return_date", None):
            date_str += f" — {format_date_short(str(entry.return_date))}"
            date_short += f"-{entry.return_date:%d.%m.%Y}" if date_short else ""
        created = entry.created_at.strftime("%d.%m %H:%M") if entry.created_at else ""
        lines.append(f"<b>{index}. {html.escape(route)}</b>{html.escape(date_str)}")
        lines.append(f"{entry.results_count} рез. · {created}")
        buttons = history_entry_keyboard(entry.origin, entry.destination, date_short).inline_keyboard
        if _is_one_way_route(entry):
            repeat = InlineKeyboardButton(text=f"{index}. Повторить поиск", callback_data=f"history:repeat:{entry.id}")
        else:
            repeat = buttons[0][0].model_copy(update={"text": f"{index}. Повторить поиск"})
        row = [repeat]
        if len(buttons) > 1:
            row.extend(button.model_copy(update={"text": f"{index}. " + ("⭐" if i == 0 else "🔔")}) for i, button in enumerate(buttons[1]))
        if _is_one_way_route(entry) and isinstance(entry.depart_date,date) and entry.depart_date>=date.today():
            rows.append([InlineKeyboardButton(text=f"{index}. На {entry.depart_date:%d.%m} — найти билеты",
                callback_data=f"history:dated:{entry.id}")])
        rows.append(row)
    if not entries:
        lines.append("История поиска пуста." if page == 0 else "На этой странице больше нет записей.")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="← Новее", callback_data=f"history:page:{page-1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text="Старее →", callback_data=f"history:page:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="🚆 🚌 🚉 Наземный транспорт",callback_data="groundhistory:open")])
    rows.append([InlineKeyboardButton(text="🔍 Новый поиск", callback_data="menu:search")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_history(message: Message, edit: bool = False, page: int = 0):
    if message.chat.type != "private":
        await message.answer("История поиска доступна только в личном чате.")
        return
    try:
        entries = await get_search_history(message.chat.id, limit=PAGE_SIZE + 1, offset=page * PAGE_SIZE)
    except Exception:
        logger.warning("Could not load search history; details suppressed")
        text = "Не удалось открыть историю. Попробуйте позже."
        if edit:
            await message.edit_text(text)
        else:
            await message.answer(text)
        return
    text, markup = _history_card(entries[:PAGE_SIZE], page, len(entries) > PAGE_SIZE)
    if edit:
        await message.edit_text(text, reply_markup=markup)
    else:
        await message.answer(text, reply_markup=markup)
