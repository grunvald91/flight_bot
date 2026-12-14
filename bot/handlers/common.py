import html
import logging
import os
import time

from aiogram import Router, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, BufferedInputFile, CopyTextButton
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext

from bot.config import PASSENGER_WEBAPP_URL
from bot.services.assistant_pairing import AssistantPairing, guest_invites_enabled, guest_privacy_url, pairing_bot_username
from bot.keyboards.common_kb import (DOT_CONNECT_BUTTON, main_menu_keyboard, cheap_menu_keyboard, more_menu_keyboard, search_input_keyboard, trip_menu_keyboard)
from database.database import async_session_maker
from database.models import User
from sqlalchemy import select

logger = logging.getLogger(__name__)

router = Router()


WELCOME_TEXT = (
    "<b>✈️ A_TicketBot — билеты и путешествия</b>\n\n"
    "Куда отправимся? Найдите билет, выгодную дату или сравните транспорт. "
    "Сохранённые маршруты, пассажиры и оповещения — в «☰ Ещё»."
)
HELP_TEXT = (
    "<b>Как пользоваться A_TicketBot</b>\n\n"
    "Выберите нужную функцию кнопками под полем ввода или откройте «☰ Ещё».\n"
    "Авиабилеты, сравнение транспорта, отели, поездка целиком, дешёвые направления, "
    "поиск на месяц и оповещения доступны через меню.\n\n"
    "В «☰ Ещё» нажмите «📖 Помощь», чтобы увидеть подробные шаги.\n\n"
    "Дополнительно: <code>@{bot_username} Москва-Стамбул 15.03</code> — inline-поиск в любом чате."
)


GUIDE_SECTIONS = (
    ("Начало работы", "Откройте личный чат A_TicketBot. В главном меню четыре кнопки: найти билеты, дешёвые билеты, сравнить транспорт и «☰ Ещё». В «☰ Ещё» находятся пассажиры, оповещения, избранное, история поиска, мои билеты, отели, расчёт поездки, настройки и помощь. Во время ввода доступны «⬅️ Назад» и «🏠 Меню». «Найти билеты» запускает пошаговый поиск в чате без переключения в inline-режим."),
    ("🔍 Найти билеты", "Сначала выберите самолёт, поезд, автобус или электричку. Выберите один из пяти последних уникальных маршрутов или введите пункты отправления и назначения, затем выберите дату в календаре. Поиск без даты доступен для одного взрослого на самолёте. После выбора даты укажите количество пассажиров вручную или выберите сохранённых людей в защищённой форме и нажмите «Применить выбор». Для самолёта возрастная категория рассчитывается на дату вылета; для автобуса детский тариф уточняется вручную. Для самолёта и автобуса цены запрашиваются на всю группу с детскими тарифами, для поезда — на выбранное число взрослых мест с уточнением детского тарифа при выборе вагона, для электрички — тариф одного билета и расписание. Групповой поиск не заменяется ценой одного пассажира. Групповое оформление пока на сайте Туту. Остальные поиски доступны в «☰ Ещё» → «📜 История поиска», где можно повторить поиск. Можно использовать русские названия и IATA-коды. При поиске на дату сначала показываются предложения Туту с возможностью оформления по сохранённому профилю. Кнопка «Сравнить цены на Aviasales» открывает компактную выдачу Aviasales. Без даты или при недоступности Туту используется Aviasales. Все найденные предложения Aviasales отображаются в одной карточке: фильтры «Все», «Прямые», «Пересадки», сортировка по цене и времени, страницы и соседние даты. Нажмите номер рейса для подробностей, покупки, оповещения или избранного. Возврат к списку не создаёт новое сообщение."),
    ("🚦 Сравнить транспорт", "Введите город отправления, город назначения и дату. Бот сравнит самолёт, поезд, автобус и электричку по минимальной цене и времени в пути из выдачи Туту и покажет конкретные дешёвые варианты с доступными ссылками. Минимальная цена и минимальное время могут относиться к разным рейсам. Если вида транспорта нет в выдаче, это не означает, что он не существует. Расчёт для одного взрослого."),
    ("🧭 Поездка целиком и отели", "Откройте «☰ Ещё». Для отеля выберите «🏨 Найти отель», введите город, даты заезда и выезда. Для общего бюджета выберите «🧳 Рассчитать поездку», введите города, даты отправления и возвращения. Бот сравнит транспорт в обе стороны и подберёт проживание на весь период для одного взрослого. Это предварительная оценка без дополнительных расходов, а не пакетная бронь."),
    ("⚡ Дешёвые за границу", "Откройте «🔥 Дешёвые билеты» → «⚡ Дешёвые за границу». Укажите город вылета, страну или «🌍 Все страны», затем дату. Бот покажет найденные недорогие зарубежные направления. Выбирайте города, переключайте фильтр «Без пересадок» и проверяйте конкретные предложения. Где доступна кнопка «ℹ️ Виза и документы», откройте её для справки о въезде. Перед поездкой сверяйте требования с официальными источниками."),
    ("📅 Дешёвые на месяц", "Откройте «🔥 Дешёвые билеты» → «📅 Цены на месяц». Введите город вылета и город или страну прибытия. Бот покажет календарь ориентировочных цен за одного взрослого на 30 дней. Переключайте календарь и список по цене, фильтр «Без пересадок». Выберите дату, а при поиске по стране — также город, затем состав пассажиров для актуального поиска. Для конкретного города можно включить слежение за ценой на 30 дней. Поиск по стране не равен оповещению по всем её городам."),
    ("🔔 Оповещения", "В личном чате откройте «☰ Ещё» → «🔔 Мои оповещения» → «➕ Новое оповещение». Выберите вид транспорта и введите города. Для авиабилетов можно выбрать конкретную дату или ближайшие 30 дней, а при конкретной дате — возвращение или билет в одну сторону. Для поездов, автобусов и электричек укажите дату поездки в одну сторону. Выберите целевую цену, введите свою сумму или пропустите. Под авиапредложением нажмите «🔔 Следить за ценой»: маршрут и известные даты уже заполнены. В результатах сравнения транспорта выберите «Следить» для поезда, автобуса или электрички; в расчёте поездки — отдельно туда или обратно. Для наземного транспорта слежение доступно на конкретную дату, цены берутся из Туту отдельно по виду транспорта. Для авиабилетов используется Aviasales. Выберите целевую цену или пропустите её; слежение проверяет минимальную цену маршрута, не конкретный рейс.\n\nПроверка запланирована каждый час. Уведомление срабатывает при снижении на установленный минимум или при первом достижении целевой цены (в том числе если первая найденная цена уже не выше цели). Целевая цена не блокирует отдельные уведомления о снижении. Повтор при неизменной цене не гарантируется. Если источник не вернул цену, прежняя цена сохраняется.\n\nВ карточке оповещения доступны: включение уведомлений, пауза, возобновление, «Проверить сейчас», целевая цена, минимальное снижение и удаление. В «⚙️ Общие настройки» можно управлять всеми оповещениями, фильтром прямых рейсов, минимальным снижением и проверить доставку тестового сообщения."),
    ("👤 Данные пассажира", "В «☰ Ещё» выберите «👤 Пассажиры» → «🔐 Открыть защищённую форму». В личном чате можно сохранить до 9 пассажиров и несколько документов каждого: внутренний паспорт РФ, загранпаспорт, паспорт Беларуси и свидетельство о рождении РФ. ФИО вводится как в документе: для паспорта РФ и свидетельства — русскими буквами, для загранпаспорта и паспорта Беларуси — латиницей. Паспорт Беларуси можно сохранить отдельно, но билет с ним пока оформляется на сайте без автоподстановки. Свидетельство можно сохранить для ребёнка. Семейное оформление доступно для поддерживаемых авиамаршрутов и поездов; допустимость документа проверяется перед оформлением. Для ребёнка укажите контакты взрослого получателя билета. Для авиабилетов через Туту с паспортом РФ отдельно сохраните проверенное латинское написание имени и фамилии (отчество — если требуется перевозчиком). При добавлении другого документа ФИО вводится заново, без автоматической транслитерации. Не отправляйте документы и персональные данные обычными сообщениями. Для добавления документа тому же человеку выберите его запись и нажмите «Добавить документ выбранного пассажира». Старые отдельные записи не объединяются автоматически. В предложении Туту нажмите «Купить билет», проверьте автоматически подставленные данные, выберите нужный документ и подтвердите оформление в защищённой форме. Можно также оформить на сайте без подстановки. Автооформление доступно для поддерживаемых авиабилетов, поездов и автобусов; неподдерживаемые предложения оформляются на сайте. Через ассистента действуют отдельные ограничения доступных предложений. Неоплаченная бронь создаётся после отдельного подтверждения; оплата — отдельный шаг."),
    ("🎫 Мои билеты", "Перед оплатой проверьте email получателя: оформленные билеты будут отправлены на этот адрес поставщиком. Если письмо не пришло, проверьте «Спам» и заказ у поставщика. После перехода к оформлению выбранного предложения бот может через пять минут спросить, удалось ли купить билет. Ответьте «Да» только если купили именно указанный маршрут; это ваше подтверждение, а не проверка оплаты. В «☰ Ещё» → «🎫 Мои билеты» можно посмотреть подтверждённые поездки или удалить их. Напоминания за 24 и 6 часов отправляются, если до отправления достаточно времени и известен часовой пояс. Для поездок с известными часовыми поясами кнопка «В календарь» отправит файл .ics с сохранённым расписанием; откройте его в приложении календаря. Файл не обновляется автоматически. Бот пока не отслеживает фактические задержки и отмены: сверяйте статус у перевозчика или продавца. Удаление поездки отменяет будущие напоминания, но не отменяет билет."),
    ("⭐ Избранные маршруты, 📜 История и ⚙️ Настройки", "Нажмите «В избранное» в подходящем результате. В «☰ Ещё» откройте «⭐ Избранное», чтобы повторить поиск, следить за ценой или удалить маршрут. В «☰ Ещё» → «📜 История поиска» доступны сохранённые поиски. В «☰ Ещё» → «⚙️ Настройки» можно изменить фильтр прямых рейсов, уведомления и минимальное снижение цены."),
    ("Inline-поиск в любом чате", "Дополнительно можно использовать имя бота в поле ввода и запрос: Москва-Стамбул; Москва-Стамбул 15.03; Москва-Стамбул 15.03-22.03; Москва; избранные. Выберите результат из списка Telegram. В личном чате для пошагового поиска удобнее кнопки."),
    ("Важно о ценах и доступности", "Aviasales и Туту — разные источники; цена, наличие и охват могут различаться. Кэшированные цены не гарантируют доступность билета. Если карточка HTML не отображается, используйте обычную выдачу, когда бот предлагает её. При покупке проверяйте дату, маршрут, багаж, условия тарифа и итоговую стоимость на сайте оформления."),
)


assistant_pairing = AssistantPairing(async_session_maker)


def _private_telegram_id(message: Message) -> int | None:
    if message.chat.type != "private" or not message.from_user or message.chat.id != message.from_user.id:
        return None
    return message.from_user.id


async def _assistant_access(telegram_id: int) -> bool:
    from bot.handlers.admin import ADMIN_IDS
    return bool(pairing_bot_username() and (
        telegram_id in ADMIN_IDS
        or (guest_invites_enabled() and await assistant_pairing.guest_allowed(telegram_id))
        or await assistant_pairing.self_service_allowed(telegram_id)
    ))


def _dot_guide(*, allowed: bool, issue: bool = False, self_open: bool = False) -> tuple[str, InlineKeyboardMarkup | None]:
    prompt = (f"Открой {PASSENGER_WEBAPP_URL}/assistant, начни подключение. "
              "Покажи ссылку и шестизначный код; подтвержу в Telegram. "
              "Не запрашивай паспорт и коды в чате. Не оформляй и не оплачивай без подтверждения.")
    if allowed:
        status = "Твой аккаунт допущен к подключению."
    elif self_open:
        status = "Нажми «Получить ссылку для Dot». Бот выдаст её сразу."
    elif guest_invites_enabled():
        status = "Подключение по приглашению. Сначала открой персональную ссылку от владельца."
    else:
        status = "Гостевое подключение пока закрыто. Ниже инструкция для тех, кому уже выдан доступ."
    guide = (
        "<b>Подключить Dot в ChatGPT</b>\n\n" + status +
        "\n\n1. В ChatGPT открой личный чат со своим Dot. Перешли ему фразу ниже, чтобы он открыл страницу в своём браузере. "
        "Не начинай подключение из браузера, где будешь подтверждать данные пассажира."
        "\n2. Открой в Telegram ссылку, которую покажет Dot. Сверь код из его браузера и нажми «Разрешить». "
        "Затем открой «Открыть личное подтверждение» на своём устройстве. Эту личную ссылку не пересылай."
        "\n3. Если нужно, сохрани документ здесь: «Ещё» → «Пассажиры». "
        "В следующий раз попроси Dot подобрать билет. Проверь поездку и документы в личной форме; оплати на Туту сам."
        "\n\nПаспорт вводи только в защищённой форме, не в переписке. Отозвать доступ: /disconnect_assistant."
        "\n\n<b>Фраза для Dot:</b>\n<pre>" + html.escape(prompt) + "</pre>"
    )
    buttons = []
    if self_open:
        buttons.append([InlineKeyboardButton(text="Получить ссылку для Dot", callback_data="assistant:self_request")])
    notice = f"{PASSENGER_WEBAPP_URL}/privacy" if self_open else (
        guest_privacy_url() if guest_invites_enabled() else None
    )
    if notice:
        buttons.append([InlineKeyboardButton(text="Как хранятся данные", url=notice)])
    if issue:
        buttons.append([InlineKeyboardButton(text="Создать приглашение", callback_data="assistant:issue_guest")])
    own_prompt = ("Создай моё защищённое хранилище пассажиров на моём сервере с HTTPS, "
                  "шифрованием и входом владельца. Подключи Dot с ограниченными правами. "
                  "Документы не передавай в чат; заказ только после подтверждения. "
                  "Проверь интеграцию на тестовых данных.")
    guide += ("\n\n<b>Своё хранилище вместо готового</b>\n"
              "Можно развернуть отдельный сервис на своём VPS, домашнем сервере или защищённом хостинге. "
              "Для облачного браузера Dot нужен доступный HTTPS-адрес с действительным сертификатом. "
              "Платный домен не обязателен: подойдёт выделенный HTTPS-поддомен хостинга. "
              "Потребуются закрытая база данных, шифрование, ключи вне базы, резервные копии, "
              "вход владельца и возможность отозвать доступ. Паспортные данные не отправляйте в чат или GitHub. "
              "Сервис должен отдельно реализовать безопасное оформление билетов; произвольное хранилище "
              "пока нельзя напрямую подключить к этому боту.\n\n"
              "<b>Запрос для создания собственного хранилища:</b>\n<pre>"
              + html.escape(own_prompt) + "</pre>")
    copy_row = []
    if len(prompt) <= 256:
        copy_row.append(InlineKeyboardButton(text="Копировать готовое", copy_text=CopyTextButton(text=prompt)))
    copy_row.append(InlineKeyboardButton(text="Копировать своё", copy_text=CopyTextButton(text=own_prompt)))
    buttons.append(copy_row)
    return guide, InlineKeyboardMarkup(inline_keyboard=buttons)


@router.message(F.text.in_({DOT_CONNECT_BUTTON, "🤖 Подключить Dot в ChatGPT"}))
@router.message(Command("assistant_guide"))
async def show_dot_guide(message: Message):
    from bot.handlers.admin import ADMIN_IDS
    telegram_id = _private_telegram_id(message)
    if telegram_id is None:
        return
    guide, markup = _dot_guide(
        allowed=await _assistant_access(telegram_id),
        issue=guest_invites_enabled() and telegram_id in ADMIN_IDS,
        self_open=bool(pairing_bot_username() and await assistant_pairing.self_service_enabled()),
    )
    await message.answer(guide, reply_markup=markup, disable_web_page_preview=True)


def _own_private_callback(callback: CallbackQuery) -> bool:
    return (isinstance(callback.message, Message) and callback.message.chat.type == "private"
            and callback.message.chat.id == callback.from_user.id)


@router.callback_query(F.data == "assistant:self_request")
async def request_dot_link(callback: CallbackQuery):
    if not _own_private_callback(callback):
        await callback.answer("Открой личный чат с ботом.", show_alert=True)
        return
    if not pairing_bot_username() or not await assistant_pairing.request_self_service(callback.from_user.id):
        await callback.answer("Автоматическая выдача сейчас выключена.", show_alert=True)
        return
    url = f"{PASSENGER_WEBAPP_URL}/assistant"
    prompt = (f"Открой {url} в своём браузере, нажми «Начать подключение» "
              "и покажи мне ссылку и код для сверки. Я подтвержу связь в Telegram.")
    await callback.answer("Ссылка готова")
    await callback.message.answer(
        "Ссылка для твоего Dot:\n<pre>" + html.escape(prompt) + "</pre>"
        "Подтверди связь с того же Telegram-аккаунта. Личную ссылку, которую бот пришлёт после "
        "подтверждения, открывай только сам. Не отправляй паспорт и коды в чат с Dot.",
        disable_web_page_preview=True,
    )


async def _show_dot_access_settings(message: Message, *, enabling: bool = False):
    enabled = await assistant_pairing.self_service_enabled()
    rows = []
    if not enabled and enabling:
        text = ("<b>Открыть автовыдачу ссылок?</b>\n\n"
                "Любой, кто попросит ссылку в личном чате с ботом, сможет подключить свой Dot. "
                "Это не семейный режим. Перед включением убедись, что сервис готов принимать "
                "данные посторонних пользователей. "
                f'<a href="{html.escape(PASSENGER_WEBAPP_URL, quote=True)}/privacy">Политика обработки данных</a>.')
        rows.append([InlineKeyboardButton(text="Подтверждаю, включить", callback_data="assistant:self_enable")])
        back = "assistant:self_settings"
    else:
        text = ("<b>Автовыдача ссылок на Dot</b>\n\n"
                f"Сейчас: <b>{'включена' if enabled else 'выключена'}</b>. "
                "Ссылки выдаются только по запросу в личном чате. Выключение остановит новые "
                "запросы и отзовёт связи, созданные через автовыдачу. Уже созданные брони не отменяются.")
        rows.append([InlineKeyboardButton(
            text="Выключить автовыдачу" if enabled else "Включить автовыдачу",
            callback_data="assistant:self_disable" if enabled else "assistant:self_preview",
        )])
        back = "settings:main"
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=back)])
    await message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                            disable_web_page_preview=True)


@router.callback_query(F.data.in_({"assistant:self_settings", "assistant:self_preview",
                                  "assistant:self_enable", "assistant:self_disable"}))
async def manage_dot_self_service(callback: CallbackQuery, state: FSMContext):
    from bot.handlers.admin import ADMIN_IDS
    if not _own_private_callback(callback) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Настройка доступна только владельцу.", show_alert=True)
        return
    action = callback.data
    if action == "assistant:self_enable" and not pairing_bot_username():
        await callback.answer("Подключение Dot недоступно.", show_alert=True)
        return
    now = time.time()
    if action == "assistant:self_preview":
        await state.update_data(dot_enable_message=callback.message.message_id, dot_enable_until=now + 300)
    if action == "assistant:self_enable":
        recent = await state.get_data()
        if (recent.get("dot_enable_message") != callback.message.message_id
                or recent.get("dot_enable_until", 0) <= now):
            await callback.answer("Подтверждение устарело. Открой настройку заново.", show_alert=True)
            return
    if action in {"assistant:self_enable", "assistant:self_disable"}:
        await state.update_data(dot_enable_message=None, dot_enable_until=0)
        await assistant_pairing.set_self_service_enabled(action == "assistant:self_enable", callback.from_user.id)
    await callback.answer()
    await _show_dot_access_settings(callback.message, enabling=action == "assistant:self_preview")


@router.callback_query(F.data == "assistant:issue_guest")
async def issue_dot_invite(callback: CallbackQuery):
    from bot.handlers.admin import ADMIN_IDS
    if (not isinstance(callback.message, Message) or callback.message.chat.type != "private"
            or callback.message.chat.id != callback.from_user.id
            or callback.from_user.id not in ADMIN_IDS or not guest_invites_enabled()):
        await callback.answer("Приглашения недоступны", show_alert=True)
        return
    token = await assistant_pairing.issue_guest_invite(callback.from_user.id)
    url = f"https://t.me/{pairing_bot_username()}?start=ag_{token}"
    await callback.answer("Приглашение создано")
    await callback.message.answer(
        "Перешли эту ссылку одному человеку. Она действует 24 часа и сработает один раз. "
        "Доступ гостя действует 14 дней; права администратора не выдаются.\n" + url,
        disable_web_page_preview=True,
    )


@router.message(Command("assistant_revoke_guest"))
async def revoke_dot_guest(message: Message):
    from bot.handlers.admin import ADMIN_IDS
    telegram_id = _private_telegram_id(message)
    if telegram_id is None or telegram_id not in ADMIN_IDS:
        return
    parts = (message.text or "").split(maxsplit=1)
    value = parts[1] if len(parts) == 2 else ""
    if not value.isascii() or not value.isdecimal() or len(value) > 16 or int(value) in ADMIN_IDS:
        await message.answer("Укажи Telegram ID гостя: /assistant_revoke_guest 123456789")
        return
    removed = await assistant_pairing.revoke_guest(int(value))
    await message.answer(
        "Допуск и связи помощника отозваны. Профиль пассажира не удалён." if removed else "Гость не найден."
    )


async def _start_guest_invitation(message: Message, token: str) -> None:
    telegram_id = _private_telegram_id(message)
    if telegram_id is None:
        return
    if not guest_invites_enabled() or not await assistant_pairing.redeem_guest_invite(token, telegram_id):
        await message.answer("Приглашение недоступно: оно могло истечь или уже быть использовано.")
        return
    await message.answer("Приглашение принято. Права администратора не выдавались.")
    await show_dot_guide(message)


async def _start_assistant_pairing(message: Message, approval: str) -> None:
    telegram_id = _private_telegram_id(message)
    if telegram_id is None:
        return
    if not await _assistant_access(telegram_id):
        await message.answer("Подключение помощника пока недоступно для этого аккаунта. Нужна действующая ссылка-приглашение.")
        return
    code = await assistant_pairing.approval_preview(approval)
    if code is None:
        await message.answer("Код истёк или уже использован. Запросите новый в том же браузере.")
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Разрешить", callback_data=f"assistant:allow:{approval}")
    ]])
    await message.answer(
        f"Подключить браузер помощника? Код: <code>{code}</code>. "
        "Сверьте его с кодом в браузере, который вы сами открыли. "
        "Разрешение действует до 14 дней: только подготовка оплаты, без чтения паспорта и списаний. "
        "Отзыв: /disconnect_assistant.",
        reply_markup=keyboard,
    )


@router.callback_query(F.data.startswith("assistant:allow:"))
async def confirm_assistant_pairing(callback: CallbackQuery):
    from bot.handlers.admin import ADMIN_IDS
    if (
        not isinstance(callback.message, Message)
        or callback.message.chat.type != "private"
        or callback.message.chat.id != callback.from_user.id
        or not await _assistant_access(callback.from_user.id)
    ):
        await callback.answer("Подключение недоступно", show_alert=True)
        return
    approval = callback.data.removeprefix("assistant:allow:")
    telegram_id = callback.from_user.id
    guest = (telegram_id not in ADMIN_IDS and guest_invites_enabled()
             and await assistant_pairing.guest_allowed(telegram_id))
    invitation = await assistant_pairing.approve_for_owner_browser(
        approval, telegram_id, guest=guest, self_service=telegram_id not in ADMIN_IDS and not guest,
    )
    await callback.answer("Браузер подключён" if invitation else "Запрос истёк или уже использован", show_alert=True)
    if invitation:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="Открыть личное подтверждение",
                url=f"{PASSENGER_WEBAPP_URL}/assistant/review#invite={invitation}",
            )
        ]])
        await callback.message.edit_text(
            "Браузер помощника подключён. Теперь один раз откройте личное подтверждение на своём устройстве. "
            "Не пересылайте эту ссылку и не открывайте её в браузере помощника. Она действует 10 минут. "
            "Отозвать доступ: /disconnect_assistant.",
            reply_markup=keyboard,
        )



@router.message(Command("disconnect_assistant"))
async def revoke_assistant_pairing(message: Message):
    if message.chat.type == "private" and message.from_user:
        count = await assistant_pairing.revoke_owner(message.from_user.id)
        await message.answer("Доступ помощника отозван." if count else "Подключённых браузеров нет.")


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2 and parts[1].startswith("ag_"):
        await _start_guest_invitation(message, parts[1][3:])
        return
    if len(parts) == 2 and parts[1].startswith("ap_"):
        await _start_assistant_pairing(message, parts[1][3:])
        return
    await state.clear()
    await _ensure_user(message.from_user.id, message.from_user.username, message.from_user.first_name)

    bot_info = await message.bot.get_me()
    text = WELCOME_TEXT.format(bot_username=bot_info.username)

    await message.answer(text, reply_markup=main_menu_keyboard(user_id=message.from_user.id))


@router.message(F.text.in_(("🏠 Главное меню", "🏠 Меню")))
async def persistent_home(message: Message, state: FSMContext):
    await state.clear()
    bot_info = await message.bot.get_me()
    await message.answer(
        WELCOME_TEXT.format(bot_username=bot_info.username),
        reply_markup=main_menu_keyboard(user_id=message.from_user.id),
    )


@router.message(F.text == "🔥 Дешёвые билеты")
async def persistent_cheap(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("<b>Найдём выгодное путешествие</b>\n\n"
                         "📅 <b>Цены на месяц</b>\nЗнаю направление — ищу дату\n\n"
                         "⚡ <b>Дешёвые за границу</b>\nХочу улететь выгодно — ищу страну или город",
                         reply_markup=cheap_menu_keyboard())


@router.message(F.text == "☰ Ещё")
async def persistent_more(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Дополнительные возможности:", reply_markup=more_menu_keyboard(message.from_user.id))


@router.message(F.text == "⬅️ Назад")
async def persistent_back(message: Message, state: FSMContext):
    from bot.keyboards.calendar_kb import calendar_keyboard
    from bot.states.search import (
        SearchStates, TutuSearchStates, InternationalDiscoveryStates, FastBrowseStates,
        MonthSearchStates, MultiTransportStates, HotelSearchStates, TripPlannerStates,
    )
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    current = await state.get_state()
    from bot.handlers.subscriptions import back_new_alert
    if await back_new_alert(message, state, current):
        return
    from bot.handlers.travel import back_ground, party_back
    from bot.states.search import PartySearchStates
    if current==PartySearchStates.choosing_party.state:
        await party_back(message,state)
        return
    if await back_ground(message,state,current):
        return
    steps = {}
    for group in (SearchStates, TutuSearchStates, MultiTransportStates, TripPlannerStates):
        steps[group.choosing_destination.state] = (group.choosing_origin, "Введите город отправления:", None)
    for group in (SearchStates, TutuSearchStates, MultiTransportStates):
        steps[group.choosing_date.state] = (group.choosing_destination, "Введите город назначения:", None)
    steps.update({
        InternationalDiscoveryStates.choosing_date.state: (InternationalDiscoveryStates.choosing_origin, "Введите город вылета:", None),
        FastBrowseStates.choosing_country.state: (FastBrowseStates.choosing_origin, "Введите город вылета:", None),
        FastBrowseStates.choosing_date.state: (FastBrowseStates.choosing_country, "Введите страну или выберите «Все страны»:", InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🌍 Все страны", callback_data="brc:any")]])),
        MonthSearchStates.choosing_destination.state: (MonthSearchStates.choosing_origin, "Введите город вылета:", None),
        HotelSearchStates.choosing_check_in.state: (HotelSearchStates.choosing_city, "Введите город проживания:", None),
        HotelSearchStates.choosing_check_out.state: (HotelSearchStates.choosing_check_in, "Выберите дату заезда:", calendar_keyboard("hotelcin")),
        TripPlannerStates.choosing_departure.state: (TripPlannerStates.choosing_destination, "Введите город назначения:", None),
        TripPlannerStates.choosing_return.state: (TripPlannerStates.choosing_departure, "Выберите дату отправления:", calendar_keyboard("tripout")),
    })
    if current == SearchStates.choosing_destination.state or (
        current == SearchStates.choosing_date.state and (await state.get_data()).get("from_recent_route")
    ):
        from bot.handlers.search import cmd_search
        await cmd_search(message, state)
        return
    if current in steps:
        previous, prompt, markup = steps[current]
        await state.set_state(previous)
        await message.answer(prompt, reply_markup=markup or search_input_keyboard())
        return
    if current in {FastBrowseStates.choosing_origin.state, InternationalDiscoveryStates.choosing_origin.state, MonthSearchStates.choosing_origin.state}:
        await persistent_cheap(message, state)
    elif current in {HotelSearchStates.choosing_city.state, TripPlannerStates.choosing_origin.state}:
        await persistent_more(message, state)
    elif current == TutuSearchStates.choosing_origin.state:
        await persistent_more(message, state)
    else:
        await persistent_home(message, state)


@router.message(F.text == "🔍 Найти билеты")
async def persistent_search(message: Message, state: FSMContext):
    from bot.handlers.travel import start_transport_picker
    await start_transport_picker(message,state)


@router.message(F.text.in_(("🟣 Поиск на Туту", "🟣 Билеты через Туту", "🟣 Поиск через Туту")))
async def persistent_tutu(message: Message, state: FSMContext):
    from bot.handlers.tutu import _start_tutu_search
    await _start_tutu_search(message, state)


@router.message(F.text == "🚦 Сравнить транспорт")
async def persistent_compare_transport(message: Message, state: FSMContext):
    from bot.handlers.travel import start_compare
    await start_compare(message, state)


@router.message(F.text.in_(("🧭 Поездка", "🧭 Поездка целиком")))
async def persistent_travel(message: Message, state: FSMContext):
    from bot.handlers.travel import cmd_travel
    await cmd_travel(message, state)


@router.message(F.text == "🏨 Найти отель")
async def persistent_hotel(message: Message, state: FSMContext):
    from bot.handlers.travel import start_hotels
    await start_hotels(message, state)


@router.message(F.text == "🧳 Рассчитать поездку")
async def persistent_trip_plan(message: Message, state: FSMContext):
    from bot.handlers.travel import start_trip
    await start_trip(message, state)


@router.message(F.text.in_(("🌍 Куда дешевле за границу", "🌍 Глубокий", "🌍 Подробный поиск")))
async def persistent_discover(message: Message, state: FSMContext):
    from bot.handlers.discover import _start_discovery
    await _start_discovery(message, state)

@router.message(F.text.in_(("⚡ Быстрый обзор направлений", "⚡ Быстрый", "⚡ Дешёвые за границу", "⚡ За границу")))
async def persistent_browse(message: Message, state: FSMContext):
    from bot.handlers.browse import _start_browse
    await _start_browse(message, state)


@router.message(F.text.in_(("📅 Дешёвые на месяц", "📅 На месяц", "📅 Цены на месяц")))
async def persistent_month(message: Message, state: FSMContext):
    from bot.handlers.month import _start as _start_month
    await _start_month(message, state)


@router.message(F.text.in_(("👤 Пассажир", "👤 Данные пассажира", "👤 Пассажиры")))
async def persistent_passenger_profile(message: Message, state: FSMContext):
    from bot.handlers.profile import _profile_message
    await state.clear()
    await _profile_message(message, message.from_user.id)


@router.message(F.text.in_(("⭐ Избранное", "⭐ Избранные маршруты")))
async def persistent_favorites(message: Message, state: FSMContext):
    from bot.handlers.favorites import _send_favorites
    await state.clear()
    await _send_favorites(message.bot, message.from_user.id)


@router.message(F.text.in_(("🔔 Слежение", "🔔 Оповещения", "🔔 Следить за ценой", "🔔 Мои оповещения")))
async def persistent_subscriptions(message: Message, state: FSMContext):
    from bot.handlers.subscriptions import cmd_subscriptions
    await cmd_subscriptions(message, state)


@router.message(F.text.in_(("📜 История", "📜 История поиска")))
async def persistent_history(message: Message, state: FSMContext):
    from bot.handlers.history import _show_history
    await state.clear()
    await _show_history(message)


@router.message(F.text == "⚙️ Настройки")
async def persistent_settings(message: Message, state: FSMContext):
    from bot.handlers.settings import cmd_settings
    await cmd_settings(message, state)


@router.message(F.text == "🛠 Админка")
async def persistent_admin(message: Message, state: FSMContext):
    from bot.handlers.admin import ADMIN_IDS, cmd_admin
    if message.from_user.id not in ADMIN_IDS:
        return
    await state.clear()
    await cmd_admin(message)


@router.callback_query(F.data == "menu:search")
async def cb_search_from_menu(callback: CallbackQuery, state: FSMContext):
    from bot.handlers.travel import start_transport_picker
    await callback.answer()
    await start_transport_picker(callback.message,state)


@router.message(Command("help"))
async def cmd_help(message: Message):
    bot_info = await message.bot.get_me()
    text = HELP_TEXT.format(bot_username=bot_info.username)
    await message.answer(text)


@router.message(Command("guide"))
@router.message(F.text.in_(("📖 Инструкция", "📖 Помощь")))
async def cmd_guide(message: Message, state: FSMContext):
    await state.clear()
    await _send_guide(message)


@router.callback_query(F.data == "menu:guide")
async def cb_guide(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await state.clear()
    await _send_guide(callback.message)


async def _send_guide(message: Message):
    for heading, body in GUIDE_SECTIONS:
        await message.answer(f"<b>{html.escape(heading)}</b>\n\n{html.escape(body)}", parse_mode="HTML")


@router.callback_query(F.data == "menu:back")
async def cb_back_to_menu(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    bot_info = await callback.bot.get_me()
    text = WELCOME_TEXT.format(bot_username=bot_info.username)
    await callback.answer()
    # Telegram edit_text accepts only inline markup. Send a new message with
    # the reply keyboard, and retire the contextual buttons when possible.
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await callback.message.answer(
        text,
        reply_markup=main_menu_keyboard(user_id=callback.from_user.id),
    )


async def _ensure_user(telegram_id: int, username: str | None, first_name: str | None):
    """Создаёт пользователя в БД если его ещё нет."""
    try:
        async with async_session_maker() as session:
            result = await session.execute(
                select(User).where(User.telegram_id == telegram_id)
            )
            user = result.scalar_one_or_none()
            if not user:
                session.add(User(
                    telegram_id=telegram_id,
                    username=username,
                    first_name=first_name,
                ))
                await session.commit()
    except Exception as e:
        logger.error("Failed to ensure user: %s", e)



@router.callback_query(F.data.startswith("pcheck:"))
async def purchase_check_answer(callback: CallbackQuery):
    from bot.services.purchase_followup import answer_purchase_check
    parts=(callback.data or "").split(":")
    if len(parts)!=3 or not _own_private_callback(callback):
        await callback.answer("Опрос недоступен.",show_alert=True)
        return
    try:
        ok=await answer_purchase_check(callback.from_user.id,parts[1],parts[2])
    except Exception:
        await callback.answer("Не удалось сохранить ответ. Попробуйте ещё раз.",show_alert=True)
        return
    if not ok:
        await callback.answer("Ответ уже сохранён или опрос устарел.",show_alert=True)
        return
    await callback.answer("Ответ сохранён.")
    text=("✅ Спасибо! Поездка сохранена в «Ещё» → «Мои билеты». Напоминания за 24 и 6 часов включены, если до отправления ещё есть время и известен часовой пояс."
          if parts[2]=="yes" else "Спасибо! Поездка не добавлена в список купленных.")
    try:
        original=callback.message.text or ""
        await callback.message.edit_text(original+"\n\n"+text,parse_mode=None,reply_markup=None)
    except Exception:
        # The answer is already durable. Avoid sending a duplicate message.
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass


async def _my_tickets_content(owner, page=0):
    from bot.services.purchase_followup import confirmed_trips, confirmed_trip_text, calendar_legs
    page_size = 5
    trips = await confirmed_trips(owner, limit=page_size + 1, offset=page * page_size)
    if not trips and page:
        return await _my_tickets_content(owner, 0)
    if not trips:
        return "🎫 Мои билеты\n\nЗдесь будут поездки, покупку которых вы подтвердили.", None
    lines = [f"🎫 Мои билеты · стр. {page + 1}", "Покупка подтверждена вами, не платёжной системой."]
    rows = []
    for i, trip in enumerate(trips[:page_size], page * page_size + 1):
        lines.append(f"{i}. {confirmed_trip_text(trip.trip)}")
        actions = []
        if calendar_legs(trip.trip):
            actions.append(InlineKeyboardButton(text=f"📅 В календарь {i}", callback_data=f"ptcal:{trip.token}"))
        actions.append(InlineKeyboardButton(text=f"Удалить {i}", callback_data=f"pticket:{trip.token}"))
        rows.append(actions)
    nav = []
    if page:
        nav.append(InlineKeyboardButton(text="‹ Назад", callback_data=f"ptpage:{page - 1}"))
    if len(trips) > page_size:
        nav.append(InlineKeyboardButton(text="Далее ›", callback_data=f"ptpage:{page + 1}"))
    if nav:
        rows.append(nav)
    return "\n\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("ptpage:"))
async def page_my_tickets(callback: CallbackQuery):
    raw = (callback.data or "").split(":", 1)[-1]
    if not _own_private_callback(callback) or not raw.isascii() or not raw.isdecimal() or len(raw) > 5:
        await callback.answer("Недоступно.", show_alert=True)
        return
    markup = callback.message.reply_markup
    if not markup or not any(button.callback_data == callback.data for row in markup.inline_keyboard for button in row):
        await callback.answer("Список уже изменился.", show_alert=True)
        return
    try:
        text, markup = await _my_tickets_content(callback.from_user.id, int(raw))
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=None)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            await callback.answer("Не удалось обновить список.", show_alert=True)
            return
    await callback.answer()


@router.message(F.text == "🎫 Мои билеты")
async def persistent_my_tickets(message: Message, state: FSMContext):
    owner = _private_telegram_id(message)
    if owner is None:
        return
    await state.clear()
    text, markup = await _my_tickets_content(owner)
    await message.answer(text, reply_markup=markup, parse_mode=None)


@router.callback_query(F.data.startswith("ptcal:"))
async def export_my_ticket_calendar(callback: CallbackQuery):
    from bot.services.purchase_followup import confirmed_trip, trip_calendar
    if not _own_private_callback(callback):
        await callback.answer("Недоступно.", show_alert=True)
        return
    token = (callback.data or "").split(":", 1)[-1]
    try:
        row = await confirmed_trip(callback.from_user.id, token)
        payload = trip_calendar(row.trip, row.token) if row else None
    except Exception:
        logger.warning("Calendar preparation failed; details suppressed")
        await callback.answer("Не удалось подготовить календарь. Попробуйте ещё раз.", show_alert=True)
        return
    if not payload:
        await callback.answer("Поездка недоступна или не хватает точных данных расписания.", show_alert=True)
        return
    await callback.answer()
    try:
        await callback.message.answer_document(
            BufferedInputFile(payload, filename="trip.ics"),
            caption="Откройте файл в календаре телефона. Это сохранённое расписание, не автоматическая синхронизация изменений.",
            parse_mode=None)
    except Exception:
        logger.warning("Calendar delivery failed; details suppressed")
        await callback.message.answer("Не удалось отправить файл календаря. Попробуйте ещё раз.", parse_mode=None)


@router.callback_query(F.data.startswith("pticket:"))
async def remove_my_ticket(callback: CallbackQuery):
    from bot.services.purchase_followup import remove_confirmed_trip
    if not _own_private_callback(callback):
        await callback.answer("Недоступно.", show_alert=True)
        return
    token = (callback.data or "").split(":", 1)[-1]
    if not await remove_confirmed_trip(callback.from_user.id, token):
        await callback.answer("Поездка уже удалена или недоступна.", show_alert=True)
        return
    await callback.answer("Поездка и её напоминания удалены.")
    text, markup = await _my_tickets_content(callback.from_user.id)
    await callback.message.edit_text(text, reply_markup=markup, parse_mode=None)
