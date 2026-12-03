import asyncio
import logging
import os
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from bot.config import BOT_TOKEN, PASSENGER_WEBAPP_URL
from bot.services.passenger_crypto import ProfileCrypto
from bot.services.passenger_profile_store import (
    authenticate_web_session,
    acknowledge_no_previous_booking,
    previous_booking_attempt,
    begin_booking_invocation,
    delete_passenger_profile,
    ensure_checkout_unique_index,
    exchange_web_launch,
    finish_booking,
    get_profile_envelope,
    prepare_booking,
    purge_expired_web_data,
    rotate_session_csrf,
    save_profile_envelope,
    save_party_counts,
)
from bot.services.telegram_web_auth import validate_telegram_init_data
from bot.services.tutu_mcp import CheckoutNotSent, tutu_mcp
from database.database import async_session_maker, init_db
from bot.services.assistant_pairing import AssistantPairing, GRANT_TTL, pairing_bot_username
from bot.services.assistant_quotes import AssistantQuotes
from bot.services.assistant_rail import AssistantRailQuotes, RailSeatUnavailable, _REQUIRED as _RAIL_REQUIRED, _REF_FIELDS as _RAIL_FIELDS
from bot.services.assistant_booking import AssistantBooking

logger = logging.getLogger("passenger_web")
EXPECTED_ORIGIN = f"{urlparse(PASSENGER_WEBAPP_URL).scheme}://{urlparse(PASSENGER_WEBAPP_URL).netloc}"
COOKIE_NAME = "__Host-aticket_profile_session"
SESSION_SECONDS = 15 * 60
ALLOWED_PAYMENT_HOSTS = {
    item.strip().lower()
    for item in os.getenv(
        "TUTU_PAYMENT_HOSTS",
        "tutu.ru,www.tutu.ru,avia.tutu.ru,checkout.tutu.ru,secure.tutu.ru",
    ).split(",")
    if item.strip()
}

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(RequestValidationError)
async def safe_request_validation_error(_request: Request, _error: RequestValidationError):
    # FastAPI's default 422 response can echo the rejected passport field as `input`.
    return JSONResponse({"detail": "Проверьте формат заполненных полей"}, status_code=422)


crypto: ProfileCrypto | None = None
_rate: dict[str, deque[float]] = defaultdict(deque)
_purge_task: asyncio.Task | None = None


class SessionExchange(BaseModel):
    token: str
    init_data: str


class ProfileInput(BaseModel):
    first_name: str
    last_name: str
    middle_name: str | None = None
    avia_first_name: str | None = None
    avia_last_name: str | None = None
    avia_middle_name: str | None = None
    birthday: str
    sex: str
    document_type: str
    document_number: str
    expires_at: str | None = None
    email: str
    phone: str
    storage_consent: bool


class ProfileWrite(ProfileInput):
    profile_id: str | None = None  # None adds a document.
    document_for: str | None = None  # Explicit link to another document of the same passenger.
    expected_version: int


class PartySelection(BaseModel):
    person_ids: list[str]
    expected_version: int


class ProfileSelection(BaseModel):
    profile_id: str = "primary"


class ProfileRemoval(ProfileSelection):
    expected_version: int


class DeleteProfiles(BaseModel):
    expected_version: int


class BookingRecovery(BaseModel):
    previous_id: int
    provider_confirmed_no_order: bool = False


class BookingPrepare(ProfileSelection):
    review_full: bool = False
    expected_version: int


class BookingConfirmation(ProfileSelection):
    confirmed: bool
    reviewed_full: bool = False
    confirmation_token: str
    reviewed_profile: ProfileInput | None = None  # Legacy clients may still submit the full form.


@app.on_event("startup")
async def startup() -> None:
    global crypto, _purge_task
    crypto = ProfileCrypto.from_environment()
    await init_db()
    await ensure_checkout_unique_index()
    await purge_expired_web_data()
    await assistant_pairing.purge()
    _purge_task = asyncio.create_task(_purge_loop())


async def _purge_loop() -> None:
    while True:
        await asyncio.sleep(3600)
        try:
            await purge_expired_web_data()
            await assistant_pairing.purge()
        except Exception:
            logger.error("Passenger profile retention purge failed; details suppressed")


@app.on_event("shutdown")
async def shutdown() -> None:
    if _purge_task:
        _purge_task.cancel()
        try:
            await _purge_task
        except asyncio.CancelledError:
            pass


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    try:
        if int(request.headers.get("content-length", "0")) > 8192:
            return JSONResponse({"detail": "Запрос слишком большой"}, status_code=413)
    except ValueError:
        return JSONResponse({"detail": "Некорректная длина запроса"}, status_code=400)
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        if request.headers.get("origin") != EXPECTED_ORIGIN:
            return JSONResponse({"detail": "Недопустимый источник запроса"}, status_code=403)
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "Межсайтовый запрос отклонён"}, status_code=403)
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            return JSONResponse({"detail": "Требуется application/json"}, status_code=415)
        chunks = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > 8192:
                return JSONResponse({"detail": "Запрос слишком большой"}, status_code=413)
            chunks.append(chunk)
        request._body = b"".join(chunks)
    try:
        response = await call_next(request)
    except Exception:
        logger.error("Passenger web request failed; details suppressed")
        response = JSONResponse({"detail": "Внутренняя ошибка. Повторите позже."}, status_code=500)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'self'; script-src 'self'; "
        "connect-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors https://web.telegram.org https://*.telegram.org"
    )
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    return response


def _profile_crypto() -> ProfileCrypto:
    if crypto is None:
        raise RuntimeError("Passenger profile crypto is not initialized")
    return crypto


def _rate_limit(key: str, limit: int = 20) -> None:
    now = time.time()
    bucket = _rate[key]
    while bucket and bucket[0] <= now - 60:
        bucket.popleft()
    if len(bucket) >= limit:
        raise HTTPException(429, "Слишком много запросов. Подождите минуту.")
    bucket.append(now)


async def _session(request: Request, *, csrf: bool = False, rate_limit: bool = False) -> dict:
    raw_session = request.cookies.get(COOKIE_NAME, "")
    if not raw_session:
        raise HTTPException(401, "Сессия истекла. Откройте форму заново из бота.")
    raw_csrf = request.headers.get("x-csrf-token", "") if csrf else None
    session = await authenticate_web_session(raw_session, raw_csrf)
    if not session:
        raise HTTPException(401, "Сессия истекла. Откройте форму заново из бота.")
    if rate_limit:
        _rate_limit(f"launch:{session['launch_id']}")
    return session


def _clean_text(value: str | None, *, min_len: int = 0, max_len: int = 100) -> str:
    text = " ".join((value or "").strip().split())
    if len(text) < min_len or len(text) > max_len:
        raise HTTPException(422, "Проверьте длину заполненных полей")
    return text


def _validated_profile(data: ProfileInput) -> dict:
    if not data.storage_consent:
        raise HTTPException(422, "Нужно подтвердить сохранение данных в зашифрованном профиле")
    if data.document_type not in {"FOREIGN_PASSPORT", "RUSSIAN_PASSPORT", "BIRTH_CERTIFICATE"}:
        raise HTTPException(422, "Выберите паспорт или свидетельство о рождении РФ")
    russian = data.document_type in {"RUSSIAN_PASSPORT", "BIRTH_CERTIFICATE"}
    letters = "А-Яа-яЁё" if russian else "A-Za-z"
    name_re = re.compile(rf"[{letters}]+(?:[ '\-][{letters}]+)*")
    alphabet = "русскими буквами (как в документе)" if russian else "латиницей (как в загранпаспорте)"
    first_name = _clean_text(data.first_name, min_len=2, max_len=60)
    last_name = _clean_text(data.last_name, min_len=2, max_len=60)
    middle_name = _clean_text(data.middle_name, max_len=60) or None
    if not all(name_re.fullmatch(value) for value in (first_name, last_name)):
        raise HTTPException(422, f"Имя и фамилия должны быть {alphabet}")
    if middle_name and not name_re.fullmatch(middle_name):
        raise HTTPException(422, f"Отчество должно быть {alphabet} или оставлено пустым")
    first_name, last_name = first_name.upper(), last_name.upper()
    middle_name = middle_name.upper() if middle_name else None
    avia_names = {}
    if russian:
        raw = {key: _clean_text(getattr(data, f"avia_{key}"), max_len=60)
               for key in ("first_name", "last_name", "middle_name")}
        if any(raw.values()):
            latin = re.compile(r"[A-Za-z]+(?:[ '\-][A-Za-z]+)*")
            if (not all(len(raw[key]) >= 2 and latin.fullmatch(raw[key])
                        for key in ("first_name", "last_name"))
                    or (raw["middle_name"] and not latin.fullmatch(raw["middle_name"]))):
                raise HTTPException(422, "Для авиабилетов укажите имя и фамилию латиницей; отчество — если требуется перевозчиком")
            avia_names = {key: value.upper() or None for key, value in raw.items()}
    if data.sex not in {"MALE", "FEMALE"}:
        raise HTTPException(422, "Выберите пол пассажира")
    try:
        birthday = date.fromisoformat(data.birthday)
        expires_at = date.fromisoformat(data.expires_at or "") if data.document_type == "FOREIGN_PASSPORT" else None
    except ValueError as exc:
        raise HTTPException(422, "Проверьте даты") from exc
    today = date.today()
    if birthday > today or birthday.year < today.year - 120:
        raise HTTPException(422, "Проверьте дату рождения")
    if expires_at is not None and expires_at <= today:
        raise HTTPException(422, "Срок действия загранпаспорта уже истёк")
    document_number = re.sub(r"\s+", "", data.document_number).upper()
    if data.document_type == "RUSSIAN_PASSPORT":
        if not re.fullmatch(r"[0-9]{10}", document_number):
            raise HTTPException(422, "Введите 10 цифр серии и номера паспорта РФ")
    elif data.document_type == "BIRTH_CERTIFICATE":
        # Russian civil birth certificate: Roman series (Latin), Cyrillic letters,
        # six digits. Retain the official displayed spelling; never transliterate.
        document_number = re.sub(r"[‐‑‒–—−]", "-", document_number)
        parts = re.fullmatch(r"([IVXLCDM]{1,10})-?([А-ЯЁ]{2})-?([0-9]{6})", document_number)
        if not parts:
            raise HTTPException(422, "Введите серию и номер свидетельства РФ: например II-МЮ-123456 (римские цифры латиницей, две русские буквы и шесть цифр)")
        document_number = "-".join(parts.groups())
    elif not re.fullmatch(r"[A-Z0-9<]{4,30}", document_number):
        raise HTTPException(422, "Проверьте номер загранпаспорта")
    email = _clean_text(data.email, min_len=5, max_len=254).lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(422, "Проверьте email")
    phone = re.sub(r"[\s()\-]", "", data.phone)
    if not re.fullmatch(r"\+?[0-9]{10,15}", phone):
        raise HTTPException(422, "Телефон должен содержать от 10 до 15 цифр")
    return {
        "version": 1,
        **({"avia_names": avia_names} if avia_names else {}),
        "passenger": {
            "first_name": first_name,
            "last_name": last_name,
            "middle_name": middle_name,
            "birthday": birthday.isoformat(),
            "sex": data.sex,
            # Fare category is trip-specific and must not be persisted as ADULT.
            "document": {
                "document_type": data.document_type,
                "number": document_number,
                **({"expires_at": expires_at.isoformat()} if expires_at else {}),
            },
        },
        "customer": {
            "first_name": first_name,
            "last_name": last_name,
            "middle_name": middle_name,
            "email": email,
            "phone": phone,
            "time_zone": "Europe/Moscow",
        },
        "consent": {"storage": True, "version": 1, "accepted_at": datetime.utcnow().isoformat()},
    }


def _flatten_profile(profile: dict) -> dict:
    passenger = profile.get("passenger") or {}
    document = passenger.get("document") or {}
    customer = profile.get("customer") or {}
    return {
        "first_name": passenger.get("first_name", ""),
        "last_name": passenger.get("last_name", ""),
        "middle_name": passenger.get("middle_name") or "",
        **{f"avia_{key}": (profile.get("avia_names") or {}).get(key) or ""
           for key in ("first_name", "last_name", "middle_name")},
        "birthday": passenger.get("birthday", ""),
        "sex": passenger.get("sex", ""),
        "document_type": document.get("document_type", "FOREIGN_PASSPORT"),
        "document_number": document.get("number", ""),
        "expires_at": document.get("expires_at", ""),
        "email": customer.get("email", ""),
        "phone": customer.get("phone", ""),
    }


def _validate_saved_profile(profile: dict) -> None:
    # Validate persisted data again: an otherwise unchanged passport may expire.
    if (profile.get("consent") or {}).get("storage") is not True:
        raise HTTPException(409, "Сохраните профиль с действующим согласием заново")
    _validated_profile(ProfileInput(**_flatten_profile(profile), storage_consent=True))


def _age_on(birthday: date, on_date: date) -> int:
    return on_date.year - birthday.year - ((on_date.month, on_date.day) < (birthday.month, birthday.day))


def _mask_profile(profile: dict) -> dict:
    flat = _flatten_profile(profile)
    number = flat["document_number"]
    return {
        "name": f"{flat['last_name']} {flat['first_name'][:1]}." + (f" {flat['middle_name'][:1]}." if flat["middle_name"] else ""),
        "birth_year": flat["birthday"][:4],
        "document": f"••••••{number[-4:]}",
        "document_type": flat["document_type"],
        "avia_ready": flat["document_type"] == "FOREIGN_PASSPORT" or bool(flat["avia_first_name"] and flat["avia_last_name"]),
        "single_booking_supported": flat["document_type"] != "BIRTH_CERTIFICATE" and _age_on(date.fromisoformat(flat["birthday"]), date.today()) >= 18,
        "age_years": _age_on(date.fromisoformat(flat["birthday"]), date.today()),
        "expires_at": flat["expires_at"],
        "email": re.sub(r"(^.).*(@.*$)", r"\1•••\2", flat["email"]),
        "phone": f"••••{flat['phone'][-4:]}",
    }


async def _load_profile(telegram_id: int) -> tuple[dict, int] | None:
    row = await get_profile_envelope(telegram_id)
    if not row:
        return None
    try:
        return _profile_crypto().decrypt(row[0], owner_id=telegram_id), row[1]
    except Exception as exc:
        logger.error("Could not decrypt passenger profile; details suppressed")
        raise HTTPException(500, "Не удалось открыть профиль. Обратитесь к администратору.") from exc


# The legacy primary profile stays readable; additional profiles are encrypted
# field-by-field in the same owner-bound envelope. No database migration.
MAX_PROFILES = 9
MAX_DOCUMENTS = MAX_PROFILES * 3


def _person_key(key: str, profile: dict) -> str:
    # Old entries have no explicit relationship. Never infer one from name or birth date.
    return profile.get("person_id") or key


def _same_person_documents(profiles: dict, key: str) -> list[tuple[str, dict]]:
    person = _person_key(key, profiles[key])
    return [(other_key, item) for other_key, item in profiles.items()
            if _person_key(other_key, item) == person]


def _same_identity(first: dict, second: dict) -> bool:
    return all(first["passenger"].get(field) == second["passenger"].get(field)
               for field in ("birthday", "sex"))


def _document_type(profile: dict) -> str:
    return profile["passenger"]["document"]["document_type"]


def _profiles(collection: dict | None) -> dict:
    if collection is None:
        return {}
    primary = {key: value for key, value in collection.items() if key != "additional_profiles"}
    return {"primary": primary, **collection.get("additional_profiles", {})}


def _pack_profiles(profiles: dict) -> dict:
    items = dict(profiles)
    primary = items.pop("primary")
    return {**primary, **({"additional_profiles": items} if items else {})}


def _selected_profile(collection: dict, profile_id: str) -> dict:
    profile = _profiles(collection).get(profile_id)
    if profile is None:
        raise HTTPException(404, "Пассажир не найден. Обновите список.")
    return profile


def _party_people(collection: dict | None, day: date) -> list[dict]:
    people = {}
    for key, profile in _profiles(collection).items():
        person = _person_key(key, profile)
        passenger = profile["passenger"]
        age = _age_on(date.fromisoformat(passenger["birthday"]), day)
        if age < 0:
            continue
        if person not in people:
            people[person] = {"id": person, "name": f"{passenger['first_name']} {passenger['last_name'][:1]}.", "age": age}
    return list(people.values())


def _party_counts_for_people(mode: str, people: list[dict], ids: list[str]) -> dict:
    by_id = {p["id"]: p for p in people}
    if not ids or len(ids) != len(set(ids)) or any(key not in by_id for key in ids):
        raise HTTPException(422, "Выберите пассажиров без повторов")
    if len(ids) > (8 if mode == "bus" else 9):
        raise HTTPException(422, "Превышено допустимое число пассажиров")
    ages = [by_id[key]["age"] for key in ids]
    if mode == "avia":
        counts = {"adults": sum(a >= 12 for a in ages), "children": sum(2 <= a < 12 for a in ages), "infants": sum(a < 2 for a in ages)}
        if not counts["adults"] or counts["infants"] > counts["adults"]:
            raise HTTPException(422, "Выберите пассажира от 12 лет; не более одного младенца на взрослого тарифа. Условия сопровождения уточняйте у перевозчика.")
        return counts
    if mode not in {"bus", "railway", "etrain"}:
        raise HTTPException(422, "Вид транспорта недоступен")
    # Rail supports only adult-seat search; bus child-fare thresholds vary.
    # Return seat counts conservatively; the bot lets the user adjust fares.
    return {"adults": len(ages), "children": 0, "infants": 0}


async def _write_collection(owner: int, profiles: dict, expected_version: int, launch_id: int) -> int:
    try:
        envelope = _profile_crypto().encrypt(_pack_profiles(profiles), owner_id=owner)
    except ValueError:
        raise HTTPException(422, "Не удалось сохранить коллекцию документов. Проверьте объём данных.") from None
    try:
        return await save_profile_envelope(owner, envelope, expected_version=expected_version, launch_id=launch_id)
    except ValueError:
        raise HTTPException(409, "Список изменился. Откройте форму заново.") from None


def _validate_air_passenger(profile: dict, payload: dict) -> None:
    _validate_saved_profile(profile)
    if _document_type(profile) == "BIRTH_CERTIFICATE":
        raise HTTPException(409, "Свидетельство сохранено. Для ребёнка используйте групповое оформление, когда оно станет доступно, или сайт Туту. Текущий режим одного взрослого не поддерживает этот документ.")
    try:
        ref = payload["checkout_ref"]
        departure = date.fromisoformat(ref["departure_at"][:10])
        travel_dates = [departure]
        if ref.get("return_departure_at"):
            travel_dates.append(date.fromisoformat(ref["return_departure_at"][:10]))
        for segment in (payload.get("offer_summary") or {}).get("segments", []):
            travel_dates.append(date.fromisoformat(segment["departure_at"][:10]))
            if segment.get("arrival_at"):
                travel_dates.append(date.fromisoformat(segment["arrival_at"][:10]))
    except (ValueError, KeyError, TypeError):
        raise HTTPException(409, "Не удалось определить даты поездки. Повторите поиск.") from None
    birthday = date.fromisoformat(profile["passenger"]["birthday"])
    age = _age_on(birthday, departure)
    if age < 18:
        raise HTTPException(409, "Для несовершеннолетнего используйте оформление на сайте Туту. Групповое оформление с отдельным взрослым получателем пока не подключено.")
    expires = profile["passenger"]["document"].get("expires_at")
    if expires and date.fromisoformat(expires) <= max(travel_dates):
        raise HTTPException(409, "Документ истекает до завершения поездки. Обновите профиль.")


def _safe_avia_offer(checkout_ref: dict) -> dict:
    if checkout_ref.get("is_multi_pnr") or checkout_ref.get("checkout_parts"):
        raise HTTPException(409, "Отдельные билеты нельзя оформить одним подтверждением. Перейдите на Туту.")
    allowed = {
        "offer_hash", "departure_geo_city_id", "arrival_geo_city_id", "departure_at",
        "service_class", "passengers_full", "passengers_child", "passengers_infant",
        "return_departure_at", "card_id", "result_id", "departure_avia_id", "arrival_avia_id",
    }
    clean = {key: value for key, value in checkout_ref.items() if key in allowed and value is not None}
    required = {"offer_hash", "departure_geo_city_id", "arrival_geo_city_id", "departure_at"}
    if not required.issubset(clean):
        raise HTTPException(409, "Предложение не содержит данных для безопасного оформления")
    if int(clean.get("passengers_full", 1)) != 1 or int(clean.get("passengers_child", 0)) or int(clean.get("passengers_infant", 0)):
        raise HTTPException(409, "Автооформление сейчас поддерживает одного взрослого пассажира")
    return clean


def _safe_rail_offer(ref: dict, summary: dict) -> dict:
    allowed = {*_RAIL_FIELDS, "car_number", "seat_numbers", "fare_type"}
    clean = {k: v for k, v in ref.items() if k in allowed and v is not None}
    if not _RAIL_REQUIRED.issubset(clean):
        raise HTTPException(409, "Не удалось подтвердить поезд и место")
    if (clean.get("fare_type") != "REFUNDABLE" or summary.get("transport") != "rail"
            or clean.get("train_number") != summary.get("train_number")
            or clean.get("car_number") != summary.get("car_number")
            or clean.get("seat_numbers") != [summary.get("seat_number")]):
        raise HTTPException(409, "Вагон, место или тариф изменились")
    try:
        if datetime.fromisoformat(clean["departure_at"]) != datetime.fromisoformat(summary["departure_at"]):
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise HTTPException(409, "Время поезда изменилось") from None
    return clean


def _booking_snapshot(profile: dict, payload: dict) -> dict:
    summary = payload.get("offer_summary") or {}
    if not summary.get("from") or not summary.get("to") or summary.get("price_amount") is None:
        raise HTTPException(409, "Не удалось подтвердить маршрут и цену. Повторите поиск.")
    segments = summary.get("segments") or []
    if not segments or any(not (s.get("from") and s.get("to") and s.get("flight") and s.get("departure_at")) for s in segments):
        raise HTTPException(409, "Не удалось подтвердить все рейсы маршрута. Оформите билет на Туту.")
    rail = payload.get("product_type") == "rail"
    ref = payload.get("checkout_ref") or {}
    offer = _safe_rail_offer(ref, summary) if rail else _safe_avia_offer(ref)
    if summary.get("departure_at") != offer["departure_at"]:
        raise HTTPException(409, "Время выбранного предложения изменилось. Повторите поиск.")
    passenger = {**profile["passenger"], "voyager_type": "ADULT"}
    customer = dict(profile["customer"])
    if not rail and (passenger.get("document") or {}).get("document_type") == "RUSSIAN_PASSPORT":
        names = profile.get("avia_names") or {}
        if not names.get("first_name") or not names.get("last_name"):
            raise HTTPException(422, "Туту требует латиницу для авиабилетов. Откройте «Изменить или добавить пассажира», выберите паспорт РФ и сохраните написание для авиабилетов либо оформите на сайте.")
        # Never transliterate; send only the spelling the passenger supplied and reviews.
        names = {key: names.get(key) for key in ("first_name", "last_name", "middle_name")}
        passenger.update(names)
        customer.update(names)
    return {"passenger": passenger, "customer": customer, "offer": offer, "summary": summary}


def _validate_payment_url(value: str) -> str:
    if not value or any(ord(char) < 32 for char in value):
        raise ValueError("Invalid payment URL")
    parsed = urlparse(value)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid payment URL port") from exc
    host = (parsed.hostname or "").encode("idna").decode("ascii").lower()
    if parsed.scheme != "https" or parsed.username or parsed.password or port not in {None, 443} or host not in ALLOWED_PAYMENT_HOSTS:
        raise ValueError("Untrusted payment URL")
    return value


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
async def index():
    path = Path(__file__).parent / "templates" / "passenger_profile.html"
    return HTMLResponse(path.read_text(encoding="utf-8"))


@app.get("/privacy", response_class=HTMLResponse)
async def passenger_privacy_page():
    path = Path(__file__).parent / "templates" / "passenger_privacy.html"
    return HTMLResponse(path.read_text(encoding="utf-8"))


@app.get("/assets/passenger-privacy.css")
async def passenger_privacy_css():
    return FileResponse(Path(__file__).parent / "static" / "passenger_privacy.css", media_type="text/css")


@app.get("/assets/app.css")
async def app_css():
    return FileResponse(Path(__file__).parent / "static" / "passenger_profile.css", media_type="text/css")


@app.get("/assets/app.js")
async def app_js():
    return FileResponse(Path(__file__).parent / "static" / "passenger_profile.js", media_type="application/javascript")


@app.get("/assets/telegram-web-app.js")
async def telegram_web_app_js() -> FileResponse:
    return FileResponse(Path(__file__).parent / "static" / "telegram-web-app.js", media_type="application/javascript")


assistant_pairing = AssistantPairing(async_session_maker)
assistant_quotes = AssistantQuotes(async_session_maker, tutu_mcp.search_avia)
assistant_rail_quotes = AssistantRailQuotes(async_session_maker, tutu_mcp.search_rail, tutu_mcp.rail_seatmap)
assistant_booking = AssistantBooking(async_session_maker)
ASSISTANT_COOKIE = "__Host-aticket_assistant_checkout"
OWNER_REVIEW_COOKIE = "__Host-aticket_owner_review"


def _enabled_pairing_bot() -> str:
    name = pairing_bot_username()
    if name is None:
        raise HTTPException(404, "Подключение пока недоступно")
    return name


@app.get("/assistant", response_class=HTMLResponse)
async def assistant_pairing_page():
    _enabled_pairing_bot()
    path = Path(__file__).parent / "templates" / "assistant_pairing.html"
    return HTMLResponse(path.read_text(encoding="utf-8"))


@app.get("/assets/assistant-pairing.js")
async def assistant_pairing_js():
    _enabled_pairing_bot()
    return FileResponse(Path(__file__).parent / "static" / "assistant_pairing.js", media_type="application/javascript")


class AssistantOwnerInvitation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    invitation: str = Field(min_length=32, max_length=32)


@app.get("/assistant/review", response_class=HTMLResponse)
async def assistant_owner_review_page(request: Request):
    _enabled_pairing_bot()
    if request.cookies.get(ASSISTANT_COOKIE):
        raise HTTPException(403, "Откройте подтверждение в своём браузере, не в браузере помощника")
    path = Path(__file__).parent / "templates" / "assistant_owner_review.html"
    return HTMLResponse(path.read_text(encoding="utf-8"))


@app.get("/assets/assistant-owner-review.js")
async def assistant_owner_review_js():
    _enabled_pairing_bot()
    return FileResponse(Path(__file__).parent / "static" / "assistant_owner_review.js", media_type="application/javascript")


@app.get("/assets/assistant-owner-review.css")
async def assistant_owner_review_css():
    _enabled_pairing_bot()
    return FileResponse(Path(__file__).parent / "static" / "assistant_owner_review.css", media_type="text/css")


@app.post("/api/assistant/owner/redeem")
async def assistant_owner_redeem(data: AssistantOwnerInvitation, request: Request, response: Response):
    _enabled_pairing_bot()
    if request.cookies.get(ASSISTANT_COOKIE):
        raise HTTPException(403, "Откройте ссылку в своём браузере")
    _rate_limit(f"assistant-owner-redeem:{request.client.host if request.client else 'unknown'}", 40)
    token = await assistant_pairing.redeem_owner_invitation(data.invitation)
    if token is None:
        raise HTTPException(401, "Ссылка истекла или уже использована")
    response.set_cookie(
        OWNER_REVIEW_COOKIE, token, secure=True, httponly=True, samesite="strict",
        path="/", max_age=int(GRANT_TTL.total_seconds()),
    )
    return {"connected": True}


@app.get("/api/assistant/owner/status")
async def assistant_owner_status(request: Request):
    _enabled_pairing_bot()
    if request.cookies.get(ASSISTANT_COOKIE):
        raise HTTPException(403, "Откройте подтверждение в своём браузере")
    binding = await assistant_pairing.review_binding(request.cookies.get(OWNER_REVIEW_COOKIE, ""))
    return {"connected": binding is not None}


@app.post("/api/assistant/pair")
async def assistant_pair_start(request: Request, response: Response):
    bot = _enabled_pairing_bot()
    if request.cookies.get(OWNER_REVIEW_COOKIE):
        raise HTTPException(403, "Пары создаются в браузере помощника")
    _rate_limit(f"assistant-pair:{request.client.host if request.client else 'unknown'}", 40)
    cookie = request.cookies.get(ASSISTANT_COOKIE, "")
    if await assistant_pairing.owner_for_checkout(cookie):
        raise HTTPException(409, "Браузер уже подключён")
    challenge = await assistant_pairing.start()
    response.set_cookie(
        ASSISTANT_COOKIE, challenge.browser_token, secure=True, httponly=True, samesite="strict",
        path="/", max_age=int(GRANT_TTL.total_seconds()),
    )
    return {
        "telegram_url": f"https://t.me/{bot}?start=ap_{challenge.approval_token}",
        "code": challenge.display_code,
    }


@app.get("/api/assistant/status")
async def assistant_pair_status(request: Request):
    _enabled_pairing_bot()
    owner = await assistant_pairing.owner_for_checkout(request.cookies.get(ASSISTANT_COOKIE, ""))
    return {"connected": owner is not None}


class AssistantFlightSearch(BaseModel):
    # No offer, price, owner, or passport field can be supplied by the browser.
    model_config = ConfigDict(extra="forbid")
    origin: str = Field(min_length=2, max_length=70)
    destination: str = Field(min_length=2, max_length=70)
    departure_date: str = Field(min_length=10, max_length=10)


@app.post("/api/assistant/flight-search")
async def assistant_search_flights(data: AssistantFlightSearch, request: Request):
    _enabled_pairing_bot()
    cookie = request.cookies.get(ASSISTANT_COOKIE, "")
    owner = await assistant_pairing.owner_for_checkout(cookie)
    if owner is None:
        raise HTTPException(401, "Сначала подключите браузер")
    _rate_limit(f"assistant-search-owner:{owner}", 6)
    try:
        quotes = await asyncio.wait_for(
            assistant_quotes.search(cookie, data.origin, data.destination, data.departure_date),
            timeout=30,
        )
    except PermissionError:
        raise HTTPException(401, "Доступ отозван или истёк") from None
    except ValueError:
        raise HTTPException(422, "Проверьте аэропорты, города и дату") from None
    except Exception:
        logger.warning("Assistant flight search failed; details suppressed")
        raise HTTPException(502, "Не удалось получить предложения Туту") from None
    return {"quotes": quotes}


class AssistantRailSearch(AssistantFlightSearch):
    train_number: str = Field(min_length=2, max_length=4)
    car_number: str = Field(pattern=r"^[0-9]{1,4}$")
    seat_number: str = Field(pattern=r"^[0-9]{1,4}$")


@app.post("/api/assistant/rail-search")
async def assistant_search_rail(data: AssistantRailSearch, request: Request):
    _enabled_pairing_bot()
    cookie = request.cookies.get(ASSISTANT_COOKIE, "")
    owner = await assistant_pairing.owner_for_checkout(cookie)
    if owner is None:
        raise HTTPException(401, "Сначала подключите браузер")
    _rate_limit(f"assistant-search-owner:{owner}", 6)
    try:
        quote = await asyncio.wait_for(assistant_rail_quotes.quote(
            cookie, data.origin, data.destination, data.departure_date,
            data.train_number, data.car_number, data.seat_number,
        ), timeout=35)
    except PermissionError:
        raise HTTPException(401, "Доступ отозван или истёк") from None
    except RailSeatUnavailable:
        raise HTTPException(409, "Не удалось подтвердить поезд, тариф или доступность места") from None
    except ValueError:
        raise HTTPException(422, "Проверьте города, дату, поезд, вагон и место") from None
    except Exception:
        logger.warning("Assistant rail search failed; details suppressed")
        raise HTTPException(502, "Не удалось получить предложения Туту") from None
    return {"quotes": [quote]}


class AssistantQuoteSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quote_id: str = Field(pattern=r"^[A-Za-z0-9_-]{32}$")


class AssistantOwnerPrepare(AssistantQuoteSelection):
    profile_id: str = Field(min_length=1, max_length=80)
    expected_version: int


class AssistantOwnerConfirm(AssistantQuoteSelection):
    profile_id: str = Field(min_length=1, max_length=80)
    confirmation_token: str = Field(min_length=32, max_length=64)
    confirmed: bool
    reviewed_full: bool


@app.post("/api/assistant/select")
async def assistant_select_quote(data: AssistantQuoteSelection, request: Request):
    _enabled_pairing_bot()
    token = request.cookies.get(ASSISTANT_COOKIE, "")
    owner = await assistant_pairing.owner_for_checkout(token)
    if owner is None:
        raise HTTPException(401, "Сначала подключите браузер")
    _rate_limit(f"assistant-selection-owner:{owner}", 6)
    if not await assistant_booking.select(token, data.quote_id):
        raise HTTPException(409, "Предложение истекло или принадлежит другому браузеру")
    return {"review_url": f"{EXPECTED_ORIGIN}/assistant/review#quote={data.quote_id}"}


async def _assistant_owner_session(request: Request, quote_id: str, *, allow_receipt: bool = False) -> dict:
    _enabled_pairing_bot()
    if request.cookies.get(ASSISTANT_COOKIE):
        raise HTTPException(403, "Откройте подтверждение в своём браузере")
    binding = await assistant_pairing.review_binding(request.cookies.get(OWNER_REVIEW_COOKIE, ""))
    if not binding:
        raise HTTPException(401, "Подключите личный браузер")
    owner, browser = binding
    _rate_limit(f"assistant-owner-review:{owner}", 20)
    session = None
    if allow_receipt:
        session = await assistant_booking.owner_receipt(browser, owner, quote_id)
    if session is None:
        session = await assistant_booking.owner_session(browser, owner, quote_id)
    if session is None:
        raise HTTPException(409, "Предложение истекло или принадлежит другой сессии")
    return session


def _assistant_payment(session: dict) -> dict:
    if session["checkout_state"] != "SUCCEEDED" or not session.get("result_encrypted"):
        return {}
    result = _profile_crypto().decrypt(
        session["result_encrypted"], owner_id=session["telegram_id"], purpose="checkout-result",
    )
    expires = result.get("expires_at")
    # Honor an explicit provider expiry without guessing a timezone/format.
    if isinstance(expires, str):
        try:
            expiry = datetime.fromisoformat(expires)
        except ValueError:
            pass
        else:
            if expiry.utcoffset() is not None and expiry <= datetime.now(expiry.tzinfo):
                return {"expires_at": expires}
    return {"pay_url": _validate_payment_url(result["pay_url"]), "expires_at": expires}


@app.post("/api/assistant/owner/quote")
async def assistant_owner_quote(data: AssistantQuoteSelection, request: Request):
    session = await _assistant_owner_session(request, data.quote_id, allow_receipt=True)
    if session["checkout_state"] == "SUCCEEDED":
        return {
            "offer": session["payload"]["offer_summary"], "profile_version": 0,
            "state": "SUCCEEDED", "profiles": [], **_assistant_payment(session),
        }
    loaded = await _load_profile(session["telegram_id"])
    collection, version = loaded or ({}, 0)
    return {
        "offer": session["payload"]["offer_summary"], "profile_version": version,
        "state": session["checkout_state"],
        "profiles": [{"id": key, **_mask_profile(profile)} for key, profile in _profiles(collection).items()],
    }


async def _reprice_assistant_offer(payload):
    try:
        quotes = assistant_rail_quotes if payload.get("product_type") == "rail" else assistant_quotes
        current = await asyncio.wait_for(quotes.reprice(payload), timeout=35 if quotes is assistant_rail_quotes else 25)
    except RailSeatUnavailable:
        raise HTTPException(409, "Подтвердить место больше не удалось. Бронь не отправлена.") from None
    except Exception:
        raise HTTPException(502, "Не удалось обновить предложение. Бронь не отправлена.") from None
    if current is None:
        raise HTTPException(409, "Не удалось однозначно сверить рейс и тариф. Бронь не отправлена.")
    return current


@app.post("/api/assistant/owner/prepare")
async def assistant_owner_prepare(data: AssistantOwnerPrepare, request: Request):
    session = await _assistant_owner_session(request, data.quote_id)
    if session["checkout_state"] not in {"DRAFT", "READY"}:
        raise HTTPException(409, "Бронь уже начала оформляться")
    current = await _reprice_assistant_offer(session["payload"])
    session = await _assistant_owner_session(request, data.quote_id)
    if not await assistant_booking.replace_review_price(session, current):
        raise HTTPException(409, "Предложение истекло или оформление уже началось")
    session = {**session, "payload": current, "checkout_state": "DRAFT"}
    return await _prepare_saved_booking(
        BookingPrepare(profile_id=data.profile_id, expected_version=data.expected_version, review_full=True),
        session,
    )


@app.post("/api/assistant/owner/confirm")
async def assistant_owner_confirm(data: AssistantOwnerConfirm, request: Request):
    session = await _assistant_owner_session(request, data.quote_id)
    if not data.confirmed or not data.reviewed_full:
        raise HTTPException(422, "Подтвердите проверенные данные")
    if session["checkout_state"] != "READY":
        raise HTTPException(409, "Оформление уже начато или завершено")
    current = await _reprice_assistant_offer(session["payload"])
    if current["offer_summary"] != session["payload"]["offer_summary"]:
        raise HTTPException(409, {"code": "PRICE_CHANGED", "message": "Цена изменилась. Сверьте её заново."})
    updated = await _assistant_owner_session(request, data.quote_id)
    if updated["payload"] != session["payload"] or updated["checkout_state"] != "READY":
        raise HTTPException(409, "Данные сверки изменились")
    await _confirm_saved_booking(
        BookingConfirmation(profile_id=data.profile_id, confirmation_token=data.confirmation_token,
                            confirmed=True, reviewed_full=True),
        updated, refreshed_assistant_ref=current["checkout_ref"],
    )
    # The provider call can outlive the review or its grant. Release only the
    # persisted result, after rechecking the same owner/browser binding.
    receipt = await _assistant_owner_session(request, data.quote_id, allow_receipt=True)
    payment = _assistant_payment(receipt)
    return {
        "ok": True, "state": "ready" if "pay_url" in payment else "unavailable", **payment,
    }


@app.post("/api/assistant/receipt")
async def assistant_receipt(data: AssistantQuoteSelection, request: Request):
    _enabled_pairing_bot()
    token = request.cookies.get(ASSISTANT_COOKIE, "")
    owner = await assistant_pairing.owner_for_checkout(token)
    if owner is None:
        raise HTTPException(401, "Сначала подключите браузер")
    _rate_limit(f"assistant-receipt:{owner}", 30)
    session = await assistant_booking.receipt(token, data.quote_id)
    if session is None:
        raise HTTPException(404, "Оформление не найдено или истекло")
    state = session["checkout_state"]
    if state == "SUCCEEDED":
        payment = _assistant_payment(session)
        if "pay_url" in payment:
            return {"state": "ready", **payment}
        if "expires_at" in payment:
            return {"state": "expired", **payment}
    if state in {"UNKNOWN", "FAILED_DEFINITE"}:
        return {"state": "unknown" if state == "UNKNOWN" else "failed"}
    return {"state": "waiting"}


@app.post("/api/session/exchange")
async def api_exchange(data: SessionExchange, response: Response, request: Request):
    # The TLS stream dispatcher may hide the real client IP. Keep this a broad
    # coarse backstop and enforce a tighter limit on verified Telegram identity.
    _rate_limit(f"exchange-ip:{request.client.host if request.client else 'unknown'}", 600)
    if len(data.token) < 32 or len(data.token) > 128:
        raise HTTPException(401, "Ссылка запуска недействительна")
    try:
        identity = validate_telegram_init_data(data.init_data, BOT_TOKEN)
    except ValueError:
        raise HTTPException(401, "Подтверждение Telegram не прошло проверку") from None
    _rate_limit(f"exchange-user:{identity.user_id}", 8)
    raw_session = secrets.token_urlsafe(32)
    raw_csrf = secrets.token_urlsafe(24)
    context = await exchange_web_launch(
        data.token,
        identity.user_id,
        identity.init_hash,
        raw_session,
        raw_csrf,
        session_minutes=SESSION_SECONDS // 60,
    )
    if not context:
        raise HTTPException(401, "Ссылка устарела, уже использована или принадлежит другому пользователю")
    response.set_cookie(
        COOKIE_NAME,
        raw_session,
        max_age=SESSION_SECONDS,
        secure=True,
        httponly=True,
        samesite="strict",
        path="/",
    )
    return {"ok": True, "csrf": raw_csrf}


async def _previous_attempt(session: dict) -> dict | None:
    if session.get("purpose") != "booking" or not session.get("checkout_hash"):
        return None
    return await previous_booking_attempt(session["telegram_id"], session["checkout_hash"], session["launch_id"])


async def _require_no_previous_attempt(session: dict) -> None:
    if await _previous_attempt(session):
        raise HTTPException(409, "Сначала проверьте состояние предыдущей брони.")


@app.get("/api/context")
async def api_context(request: Request):
    session = await _session(request)
    loaded = await _load_profile(session["telegram_id"])
    if session["purpose"] == "party":
        payload = session["payload"]
        day = date.fromisoformat(payload["day"])
        if day < date.today():
            raise HTTPException(409, "Дата поездки прошла. Начните новый поиск.")
        return {"purpose": "party", "mode": payload["mode"], "day": payload["day"],
                "people": _party_people(loaded[0] if loaded else None, day),
                "profile_version": loaded[1] if loaded else 0}
    base = {
        "purpose": session["purpose"],
        "has_profile": loaded is not None,
        "profile_masked": _mask_profile(loaded[0]) if loaded else None,
        "profiles": [{"id": key, "person_id": _person_key(key, value), **_mask_profile(value)} for key, value in _profiles(loaded[0] if loaded else None).items()],
        "profile_version": loaded[1] if loaded else 0,
    }
    if session["purpose"] != "booking":
        return base
    state = session.get("checkout_state") or "DRAFT"
    if state == "SUCCEEDED" and session.get("result_encrypted"):
        result = _profile_crypto().decrypt(
            session["result_encrypted"], owner_id=session["telegram_id"], purpose="checkout-result"
        )
        return {**base, "booking_state": state, "booking_result": result,
                "offer_summary": session["payload"].get("offer_summary")}
    if state in {"DRAFT", "READY"}:
        previous = await _previous_attempt(session)
        if previous:
            return {**base, "booking_state": "PREVIOUS_ATTEMPT",
                    "previous_attempt": previous,
                    "offer_summary": session["payload"].get("offer_summary")}
    if state in {"INVOKING", "UNKNOWN", "SUCCEEDED", "FAILED_DEFINITE", "USER_CLEARED"}:
        return {**base, "booking_state": "FAILED_DEFINITE" if state == "FAILED_DEFINITE" else "UNKNOWN",
                "offer_summary": session["payload"].get("offer_summary")}
    if not loaded:
        return {**base, "booking_state": "NEEDS_PROFILE", "offer_summary": session["payload"].get("offer_summary")}
    return {**base, "booking_state": "DRAFT", "offer_summary": session["payload"].get("offer_summary")}


@app.post("/api/party/select")
async def api_party_select(data: PartySelection, request: Request):
    session = await _session(request, csrf=True, rate_limit=True)
    if session["purpose"] != "party":
        raise HTTPException(403, "Откройте выбор пассажиров из поиска.")
    payload = session["payload"]
    day = date.fromisoformat(payload["day"])
    if day < date.today():
        raise HTTPException(409, "Дата поездки прошла.")
    loaded = await _load_profile(session["telegram_id"])
    if not loaded or loaded[1] != data.expected_version:
        raise HTTPException(409, "Профили изменились. Откройте выбор заново.")
    counts = _party_counts_for_people(payload["mode"], _party_people(loaded[0], day), data.person_ids)
    if not await save_party_counts(session["telegram_id"], session["launch_id"], loaded[1], counts):
        raise HTTPException(409, "Сессия истекла или профили изменились. Откройте выбор заново.")
    return {"ok": True}


@app.post("/api/session/csrf")
async def api_session_csrf(request: Request):
    await _session(request, rate_limit=True)
    csrf = secrets.token_urlsafe(24)
    if not await rotate_session_csrf(request.cookies.get(COOKIE_NAME, ""), csrf):
        raise HTTPException(401, "Сессия истекла")
    return {"csrf": csrf}


@app.post("/api/booking/recover")
async def api_recover_booking(data: BookingRecovery, request: Request):
    session = await _session(request, csrf=True, rate_limit=True)
    if session["purpose"] != "booking" or session.get("checkout_state") not in {"DRAFT", "READY"} or not data.provider_confirmed_no_order:
        raise HTTPException(409, "Подтвердите отсутствие предыдущего заказа в Туту.")
    _rate_limit(f"recover-user:{session['telegram_id']}", 4)
    if not await acknowledge_no_previous_booking(session["telegram_id"], session["launch_id"], data.previous_id):
        raise HTTPException(409, "Предыдущая бронь ещё не может быть разблокирована. Проверьте её состояние в Туту. После неопределённой попытки должно пройти не менее трёх минут.")
    return {"ok": True}


@app.post("/api/booking/site-link")
async def api_booking_site_link(request: Request):
    """Ordinary checkout without passenger data. Never call the registration tool."""
    session = await _session(request, csrf=True, rate_limit=True)
    if session["purpose"] != "booking" or session.get("checkout_state") not in {"DRAFT", "READY"}:
        raise HTTPException(409, "Оформление уже начато. Проверьте прежнюю бронь.")
    await _require_no_previous_attempt(session)
    ref = session["payload"].get("checkout_ref") or {}
    _safe_avia_offer(ref)
    try:
        result = await tutu_mcp.create_checkout_link(ref)
        url = _validate_payment_url(str(result.get("checkout_url") or result.get("search_results_url") or ""))
    except Exception:
        raise HTTPException(502, "Не удалось получить ссылку. Повторите поиск.") from None
    return {"url": url, "search_redirect": result.get("kind") == "search_redirect"}


@app.post("/api/booking/prepare")
async def api_prepare_booking(data: BookingPrepare, request: Request):
    session = await _session(request, csrf=True, rate_limit=True)
    return await _prepare_saved_booking(data, session)


async def _prepare_saved_booking(data: BookingPrepare, session: dict):
    if session["purpose"] != "booking" or session.get("checkout_state") not in {"DRAFT", "READY"}:
        raise HTTPException(409, "Создание или повторное подтверждение брони недоступно")
    await _require_no_previous_attempt(session)
    if not data.review_full:
        raise HTTPException(422, "Откройте полные данные для сверки перед подтверждением")
    loaded = await _load_profile(session["telegram_id"])
    if not loaded:
        raise HTTPException(409, "Сначала сохраните профиль")
    collection, profile_version = loaded
    if data.expected_version != profile_version:
        raise HTTPException(409, "Список изменился. Откройте форму заново.")
    profile = _selected_profile(collection, data.profile_id)
    _validate_air_passenger(profile, session["payload"])
    snapshot = _booking_snapshot(profile, session["payload"])
    snapshot_hash = _profile_crypto().fingerprint({**snapshot, "selected_profile_id": data.profile_id}, owner_id=session["telegram_id"], purpose="booking-snapshot")
    confirmation_token = secrets.token_urlsafe(32)
    prepared = await prepare_booking(
        session["launch_id"], session["telegram_id"], snapshot_hash, profile_version,
        hashlib_sha256(confirmation_token),
    )
    if not prepared:
        raise HTTPException(409, "Состояние оформления изменилось. Откройте форму заново.")
    review = _flatten_profile(profile)
    # Even an older Mini App reads first_name/last_name/middle_name.
    # Those fields MUST reflect the actual confirmed provider payload.
    for key in ("first_name", "last_name", "middle_name"):
        review[f"document_{key}"] = review[key]
        review[key] = snapshot["passenger"].get(key) or ""
        review[f"customer_{key}"] = snapshot["customer"].get(key) or ""
    return {
        "booking_state": "READY",
        "profile_masked": _mask_profile(profile),
        "offer_summary": session["payload"].get("offer_summary"),
        "confirmation_token": confirmation_token,
        "review": review,
    }


def hashlib_sha256(value: str) -> str:
    import hashlib
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@app.post("/api/profile")
async def api_save_profile(data: ProfileWrite, request: Request):
    session = await _session(request, csrf=True, rate_limit=True)
    if session["purpose"] == "party":
        raise HTTPException(403, "Изменение и чтение документов недоступны в режиме выбора пассажиров.")
    owner = session["telegram_id"]
    loaded = await _load_profile(owner)
    profiles = _profiles(loaded[0] if loaded else None)
    if data.expected_version != (loaded[1] if loaded else 0):
        raise HTTPException(409, "Список изменился. Откройте форму заново.")
    profile = _validated_profile(data)
    key = data.profile_id
    if key is not None and key not in profiles:
        raise HTTPException(404, "Пассажир не найден")
    # New duplicate documents must not turn one traveller into two. Allow
    # editing an unchanged legacy document so old data can still be corrected.
    def identity(item):
        doc = item["passenger"]["document"]
        return doc["document_type"], re.sub(r"[\s\-‐‑‒–—−]", "", doc["number"]).upper()
    unchanged = key is not None and identity(profiles[key]) == identity(profile)
    if not unchanged and any(other_key != key and identity(item) == identity(profile)
                             for other_key, item in profiles.items()):
        raise HTTPException(409, "Этот документ уже сохранён. Выберите существующего пассажира и документ.")
    if key is not None and profiles[key].get("avia_names") and data.document_type in {"RUSSIAN_PASSPORT", "BIRTH_CERTIFICATE"}:
        if not {"avia_first_name", "avia_last_name", "avia_middle_name"}.issubset(data.model_fields_set):
            raise HTTPException(409, "Форма устарела. Закройте её и откройте заново, чтобы сохранить написание для авиабилетов.")
    if data.document_for is not None:
        if key is not None or data.document_for not in profiles:
            raise HTTPException(422, "Выберите существующего пассажира для добавления документа")
        source = profiles[data.document_for]
        related = _same_person_documents(profiles, data.document_for)
        if not _same_identity(source, profile):
            raise HTTPException(422, "Дата рождения и пол должны совпадать с данными выбранного пассажира")
        if any(_document_type(item) == data.document_type for _, item in related):
            raise HTTPException(409, "Документ этого типа уже сохранён у пассажира. Измените существующий документ.")
        person_id = source.get("person_id") or secrets.token_hex(16)
        # Materialize the explicit link before the primary entry can be reassigned.
        for other_key, item in related:
            profiles[other_key] = {**item, "person_id": person_id}
        profile["person_id"] = person_id
    elif key is not None:
        related = [(other_key, item) for other_key, item in _same_person_documents(profiles, key) if other_key != key]
        if any(not _same_identity(item, profile) for _, item in related):
            raise HTTPException(422, "Дата рождения и пол связанных документов должны совпадать. Сначала удалите ошибочную связь или документ.")
        if any(_document_type(item) == data.document_type for _, item in related):
            raise HTTPException(409, "Документ этого типа уже сохранён у пассажира.")
        if profiles[key].get("person_id"):
            profile["person_id"] = profiles[key]["person_id"]
    else:
        people = {_person_key(other_key, item) for other_key, item in profiles.items()}
        if len(people) >= MAX_PROFILES:
            raise HTTPException(422, "Можно сохранить до 9 пассажиров")
        profile["person_id"] = secrets.token_hex(16)
    if key is None:
        if len(profiles) >= MAX_DOCUMENTS:
            raise HTTPException(422, "Достигнут лимит сохранённых документов")
        key = "primary" if not profiles else secrets.token_hex(16)
    profiles[key] = profile
    version = await _write_collection(owner, profiles, data.expected_version, session["launch_id"])
    return {"ok": True, "id": key, "profile_version": version, "profile_masked": _mask_profile(profile)}


@app.post("/api/profile/read")
async def api_read_profile(data: ProfileSelection, request: Request):
    session = await _session(request, csrf=True, rate_limit=True)
    if session["purpose"] == "party":
        raise HTTPException(403, "Изменение и чтение документов недоступны в режиме выбора пассажиров.")
    loaded = await _load_profile(session["telegram_id"])
    if not loaded:
        raise HTTPException(404, "Пассажир не найден")
    return {"profile": _flatten_profile(_selected_profile(loaded[0], data.profile_id)), "profile_version": loaded[1]}


@app.post("/api/profile/remove")
async def api_remove_profile(data: ProfileRemoval, request: Request):
    session = await _session(request, csrf=True, rate_limit=True)
    if session["purpose"] == "party":
        raise HTTPException(403, "Изменение и чтение документов недоступны в режиме выбора пассажиров.")
    owner = session["telegram_id"]
    loaded = await _load_profile(owner)
    if not loaded or loaded[1] != data.expected_version:
        raise HTTPException(409, "Список изменился. Откройте форму заново.")
    profiles = _profiles(loaded[0])
    if data.profile_id not in profiles:
        raise HTTPException(404, "Пассажир не найден")
    if len(profiles) == 1:
        raise HTTPException(409, "Для удаления последнего пассажира используйте удаление всех данных")
    del profiles[data.profile_id]
    if "primary" not in profiles:
        profiles["primary"] = profiles.pop(next(iter(profiles)))
    version = await _write_collection(owner, profiles, data.expected_version, session["launch_id"])
    return {"ok": True, "profile_version": version}


@app.delete("/api/profile")
async def api_delete_profile(data: DeleteProfiles, request: Request, response: Response):
    session = await _session(request, csrf=True, rate_limit=True)
    if session["purpose"] == "party":
        raise HTTPException(403, "Изменение и чтение документов недоступны в режиме выбора пассажиров.")
    _rate_limit(f"delete-user:{session['telegram_id']}", 4)
    try:
        deleted = await delete_passenger_profile(session["telegram_id"], expected_version=data.expected_version, launch_id=session["launch_id"])
    except ValueError:
        raise HTTPException(409, "Список изменился или сессия истекла. Откройте форму заново.") from None
    response.delete_cookie(COOKIE_NAME, path="/", secure=True, httponly=True, samesite="strict")
    return {"ok": True, "deleted": deleted, "backup_notice": "Удалено из рабочей базы. Ранее созданные резервные копии могут храниться до окончания срока их хранения."}


@app.post("/api/booking/confirm")
async def api_confirm_booking(data: BookingConfirmation, request: Request):
    session = await _session(request, csrf=True, rate_limit=True)
    return await _confirm_saved_booking(data, session)


async def _confirm_saved_booking(data: BookingConfirmation, session: dict, *, refreshed_assistant_ref: dict | None = None):
    _rate_limit(f"confirm-user:{session['telegram_id']}", 4)
    if session["purpose"] != "booking" or not data.confirmed or not data.reviewed_full:
        raise HTTPException(422, "Нужно явно подтвердить пассажира, контакты, рейс и цену")
    if session.get("checkout_state") == "SUCCEEDED" and session.get("result_encrypted"):
        return _profile_crypto().decrypt(
            session["result_encrypted"], owner_id=session["telegram_id"], purpose="checkout-result"
        )
    if session.get("checkout_state") == "FAILED_DEFINITE":
        raise HTTPException(409, {"code": "BOOKING_NOT_SENT", "message": "Предыдущий запрос не отправлен. Вернитесь к поиску и откройте новое оформление."})
    if session.get("checkout_state") not in {"DRAFT", "READY"}:
        raise HTTPException(409, "Повтор предыдущего запроса заблокирован; проверьте email и обратитесь в поддержку.")
    await _require_no_previous_attempt(session)
    loaded = await _load_profile(session["telegram_id"])
    if not loaded:
        raise HTTPException(409, "Сначала сохраните профиль пассажира")
    collection, profile_version = loaded
    profile = _selected_profile(collection, data.profile_id)
    _validate_air_passenger(profile, session["payload"])
    if data.reviewed_profile is not None:
        reviewed = _validated_profile(data.reviewed_profile)
        if _flatten_profile(reviewed) != _flatten_profile(profile):
            raise HTTPException(409, "Полные данные отличаются от профиля. Исправьте профиль и подтвердите заново.")
    snapshot = _booking_snapshot(profile, session["payload"])
    snapshot_hash = _profile_crypto().fingerprint({**snapshot, "selected_profile_id": data.profile_id}, owner_id=session["telegram_id"], purpose="booking-snapshot")
    started = await begin_booking_invocation(
        session["launch_id"], session["telegram_id"], data.confirmation_token,
        snapshot_hash, profile_version,
        **({"assistant_browser_hash": session["assistant_browser_hash"]} if session.get("assistant_browser_hash") else {}),
    )
    if not started:
        raise HTTPException(409, "Подтверждение устарело или данные изменились. Перечитайте сведения заново.")
    phase = "provider_call"
    try:
        if session["payload"].get("product_type") == "rail":
            transport_offer = {"rail_offer": _safe_rail_offer(
                refreshed_assistant_ref or snapshot["offer"], snapshot["summary"]
            )}
        else:
            transport_offer = {"avia_offer": _safe_avia_offer(refreshed_assistant_ref)
                if refreshed_assistant_ref else snapshot["offer"]}
        result = await tutu_mcp.register_checkout_passengers(
            passengers=[snapshot["passenger"]], customer=snapshot["customer"], **transport_offer,
        )
        phase = "payment_url"
        pay_url = _validate_payment_url(str(result.get("pay_url") or ""))
        safe_result = {
            "ok": True,
            "pay_url": pay_url,
            "expires_at": result.get("pay_url_expires_at"),
            "notice": "Ссылка одноразовая. Не пересылайте её и открывайте самостоятельно.",
        }
        phase = "persist_result"
        encrypted = _profile_crypto().encrypt(
            safe_result, owner_id=session["telegram_id"], purpose="checkout-result"
        )
        await finish_booking(session["launch_id"], "SUCCEEDED", encrypted)
        return safe_result
    except CheckoutNotSent:
        await finish_booking(session["launch_id"], "FAILED_DEFINITE")
        logger.warning("Booking not sent; launch_id=%s", session["launch_id"])
        raise HTTPException(503, {"code": "BOOKING_NOT_SENT", "message": "Запрос на создание брони не отправлен в Туту. Вернитесь к поиску и попробуйте оформить новый билет или откройте сайт Туту."}) from None
    except Exception:
        await finish_booking(session["launch_id"], "UNKNOWN")
        logger.error("Sensitive booking result is unknown; launch_id=%s phase=%s", session["launch_id"], phase)
        raise HTTPException(
            502,
            "Не удалось однозначно определить результат Туту. Повтор заблокирован, чтобы не создать дубль. Проверьте email и обратитесь в поддержку.",
        ) from None


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "bot.passenger_web:app",
        host="127.0.0.1",
        port=int(os.getenv("PASSENGER_WEB_PORT", "8790")),
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        access_log=False,
        log_level="warning",
    )
