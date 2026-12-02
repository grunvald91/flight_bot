from aiogram import F, Router
from aiogram.filters import BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from bot.keyboards.calendar_kb import calendar_keyboard

router = Router()


async def _calendar_active(purpose: str, state: FSMContext) -> bool:
    from bot.states.search import (SearchStates, TutuSearchStates, InternationalDiscoveryStates,
        FastBrowseStates, MultiTransportStates, HotelSearchStates, TripPlannerStates, GroundSearchStates)
    from bot.handlers.subscriptions import NewAlertStates, GROUND_LABELS
    expected = {
        "search": SearchStates.choosing_date, "tutu": TutuSearchStates.choosing_date,
        "discover": InternationalDiscoveryStates.choosing_date, "browse": FastBrowseStates.choosing_date,
        "travelcmp": MultiTransportStates.choosing_date, "ground": GroundSearchStates.choosing_date, "hotelcin": HotelSearchStates.choosing_check_in,
        "hotelcout": HotelSearchStates.choosing_check_out, "tripout": TripPlannerStates.choosing_departure,
        "tripback": TripPlannerStates.choosing_return, "alertdep": NewAlertStates.departure,
        "alertground": NewAlertStates.departure, "alertret": NewAlertStates.return_day,
    }.get(purpose)
    if expected is None or await state.get_state() != expected.state:
        return False
    if purpose in ("alertdep", "alertground"):
        ground = (await state.get_data()).get("alert_transport") in GROUND_LABELS
        return ground == (purpose == "alertground")
    return True


class StaleCalendarFilter(BaseFilter):
    async def __call__(self, callback: CallbackQuery, state: FSMContext) -> bool:
        parts = (callback.data or "").split(":")
        purpose = "search" if parts[0] == "search" else (parts[1] if len(parts) > 1 else "")
        return not await _calendar_active(purpose, state)


@router.callback_query((F.data.startswith("caldate:") | F.data.in_({"search:nodate", "search:cancel"})), StaleCalendarFilter())
async def stale_calendar(callback: CallbackQuery):
    await callback.answer("Этот календарь устарел. Используйте последний шаг поиска.", show_alert=True)


@router.callback_query(F.data == "calnoop")
async def calendar_noop(callback: CallbackQuery):
    await callback.answer()


@router.callback_query(F.data.startswith("calnav:"))
async def calendar_navigate(callback: CallbackQuery, state: FSMContext):
    try:
        _, purpose, year_month = (callback.data or "").split(":", 2)
        year, month = (int(value) for value in year_month.split("-", 1))
    except (TypeError, ValueError):
        await callback.answer("Не удалось открыть месяц", show_alert=True)
        return

    if not await _calendar_active(purpose, state):
        await stale_calendar(callback)
        return
    if not (1 <= month <= 12 and 1 <= year < 9999):
        await callback.answer("Не удалось открыть месяц", show_alert=True)
        return
    await callback.message.edit_reply_markup(
        reply_markup=calendar_keyboard(
            purpose,
            year,
            month,
            include_no_date=purpose == "search",
        )
    )
    await callback.answer()


@router.callback_query(F.data.startswith("calcancel:"))
async def calendar_cancel(callback: CallbackQuery, state: FSMContext):
    if not await _calendar_active((callback.data or "").split(":")[-1], state):
        await stale_calendar(callback)
        return
    await state.clear()
    await callback.message.edit_text("Поиск отменён.")
    await callback.answer()
