import asyncio
import gzip
import logging
import os
import re
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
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
from bot.services.tutu_mcp import CheckoutNotSent, tutu_mcp, avia_party_counts
from bot.services.ground_booking import checked_ground_payload, ground_count, refresh_bus
from bot.services.rail_seatmap import full_car, common_fares, ticketed_category, ticketed_fares, free_infant_eligible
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

@asynccontextmanager
async def lifespan(_app: FastAPI):
    await startup()
    try:
        yield
    finally:
        await shutdown()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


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
    profile_ids: list[str] | None = None
    family_review: bool = False
    bus_child_fare_confirmed: bool = False
    birth_citizenship_confirmed: bool = False
    rail_infant: bool = False
    review_full: bool = False
    expected_version: int


class BookingConfirmation(ProfileSelection):
    profile_ids: list[str] | None = None
    family_review: bool = False
    bus_child_fare_confirmed: bool = False
    birth_citizenship_confirmed: bool = False
    rail_infant: bool = False
    confirmed: bool
    reviewed_full: bool = False
    confirmation_token: str
    reviewed_profile: ProfileInput | None = None  # Legacy clients may still submit the full form.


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


_PASSPORTS_WITH_EXPIRY = {"FOREIGN_PASSPORT", "BELARUSIAN_PASSPORT"}
_PROFILE_DOCUMENT_TYPES = _PASSPORTS_WITH_EXPIRY | {"RUSSIAN_PASSPORT", "BIRTH_CERTIFICATE"}


def _validated_profile(data: ProfileInput) -> dict:
    if not data.storage_consent:
        raise HTTPException(422, "Нужно подтвердить сохранение данных в зашифрованном профиле")
    if data.document_type not in _PROFILE_DOCUMENT_TYPES:
        raise HTTPException(422, "Выберите паспорт или свидетельство о рождении РФ")
    russian = data.document_type in {"RUSSIAN_PASSPORT", "BIRTH_CERTIFICATE"}
    letters = "А-Яа-яЁё" if russian else "A-Za-z"
    name_re = re.compile(rf"[{letters}]+(?:[ '\-][{letters}]+)*")
    alphabet = "русскими буквами (как в документе)" if russian else "латиницей (как в документе)"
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
        expires_at = date.fromisoformat(data.expires_at or "") if data.document_type in _PASSPORTS_WITH_EXPIRY else None
    except ValueError as exc:
        raise HTTPException(422, "Проверьте даты") from exc
    today = date.today()
    if birthday > today or birthday.year < today.year - 120:
        raise HTTPException(422, "Проверьте дату рождения")
    if expires_at is not None and expires_at <= today:
        raise HTTPException(422, "Срок действия паспорта уже истёк")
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
    elif data.document_type == "BELARUSIAN_PASSPORT":
        if not re.fullmatch(r"[A-Z0-9]{4,30}", document_number):
            raise HTTPException(422, "Введите номер паспорта Беларуси латинскими буквами и цифрами")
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
        "consent": {"storage": True, "version": 1, "accepted_at": datetime.now(timezone.utc).isoformat()},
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
        "single_booking_supported": flat["document_type"] not in {"BIRTH_CERTIFICATE", "BELARUSIAN_PASSPORT"} and _age_on(date.fromisoformat(flat["birthday"]), date.today()) >= 18,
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
MAX_DOCUMENTS = MAX_PROFILES * len(_PROFILE_DOCUMENT_TYPES)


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


def _require_supported_checkout_document(profile: dict) -> None:
    if _document_type(profile) == "BELARUSIAN_PASSPORT":
        raise HTTPException(409, "Паспорт Беларуси сохранён в профиле. Оформите билет с этим документом на сайте Туту: автоподстановка пока недоступна.")


def _validate_booking_passenger(profile: dict, payload: dict, *, allow_rail_minor=False, allow_bus_minor=False) -> None:
    if payload.get("product") not in ("rail", "bus"):
        return _validate_air_passenger(profile, payload)
    _validate_saved_profile(profile)
    _require_supported_checkout_document(profile)
    try:
        ref = checked_ground_payload(payload)
        departure = date.fromisoformat(ref["departure_at"][:10])
        arrival = date.fromisoformat(payload["offer_summary"]["arrival_at"][:10])
        birthday = date.fromisoformat(profile["passenger"]["birthday"])
        expires = profile["passenger"]["document"].get("expires_at")
        age = _age_on(birthday, departure)
        if age < 0:
            raise ValueError("Invalid age")
        minor_allowed = (allow_rail_minor and payload.get("product") == "rail") or (
            allow_bus_minor and payload.get("product") == "bus" and payload.get("family_bus") is True)
        if age < 18 and not minor_allowed:
            raise ValueError("Adult only")
        if _document_type(profile) == "BIRTH_CERTIFICATE" and not (minor_allowed and age < 14):
            raise ValueError("Unsupported birth certificate for this passenger")
        if expires and date.fromisoformat(expires) <= max(departure, arrival):
            raise ValueError("Document expires")
    except (ValueError, KeyError, TypeError):
        raise HTTPException(409, "Проверьте возраст пассажира, тип и срок документа, дату поездки. При необходимости оформите на сайте.") from None


async def _recheck_ground(payload: dict) -> dict | None:
    if payload.get("product") == "bus":
        try:
            return await refresh_bus(payload,tutu_mcp)
        except Exception:
            raise HTTPException(409,"Не удалось подтвердить тот же автобус и цену группы. Повторите поиск.") from None
    if payload.get("product") != "rail":
        return
    from decimal import Decimal
    try:
        ref = checked_ground_payload(payload)
        raw = await tutu_mcp.get_rail_seatmap(payload["details_ref"], car_number=str(ref["car_number"]), view="full")
        car = full_car(raw, str(ref["car_number"]))
        price = common_fares(car, [str(n) for n in ref["seat_numbers"]]).get(ref["fare_type"])
        if price is None or price != Decimal(str(payload["offer_summary"]["price_amount"])):
            raise ValueError("Changed fare")
    except Exception:
        raise HTTPException(409, "Не удалось подтвердить место и тариф. Вернитесь к выбору мест и проверьте цену заново.") from None


def _validate_air_passenger(profile: dict, payload: dict, *, group=False, birth_citizenship=False, allow_belarus_air=False) -> None:
    _validate_saved_profile(profile)
    if not allow_belarus_air or group:
        _require_supported_checkout_document(profile)
    birth_certificate=_document_type(profile)=="BIRTH_CERTIFICATE"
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
    if birth_certificate and not (group and birth_citizenship and payload.get("offer_summary",{}).get("domestic_ru") is True and all(0<=_age_on(birthday,d)<14 for d in travel_dates)):
        raise HTTPException(409,"Свидетельство допускается для граждан РФ младше 14 лет на подтверждённом внутреннем маршруте. Проверьте гражданство, маршрут и возраст.")
    if age < 0 or (age < 18 and not group):
        raise HTTPException(409, "Для несовершеннолетнего выберите поездку со взрослым или оформите на сайте Туту.")
    if group and any(_avia_category(_age_on(birthday,d)) != _avia_category(age) for d in travel_dates):
        raise HTTPException(409,"Возрастная категория меняется во время поездки. Оформите билет на сайте Туту.")
    expires = profile["passenger"]["document"].get("expires_at")
    if expires and date.fromisoformat(expires) <= max(travel_dates):
        raise HTTPException(409, "Документ истекает до завершения поездки. Обновите профиль.")


def _avia_category(age):
    if age<0:
        raise ValueError("Invalid age")
    return "INFANT" if age<2 else "CHILD" if age<12 else "ADULT"


def _safe_avia_offer(checkout_ref: dict, *, group=False) -> dict:
    if not isinstance(checkout_ref,dict) or (checkout_ref.get("product_type") or checkout_ref.get("transport") or "avia")!="avia":
        raise HTTPException(409,"Некорректное предложение авиабилета.")
    if (checkout_ref.get("is_multi_pnr") or checkout_ref.get("checkout_parts") or checkout_ref.get("return_departure_at") or checkout_ref.get("is_round_trip")) and not group:
        raise HTTPException(409,"Для сложного маршрута требуется полная сверка всех сегментов.")
    if checkout_ref.get("is_round_trip") and not checkout_ref.get("return_departure_at"):
        raise HTTPException(409,"Не подтверждён обратный рейс.")
    allowed = {
        "offer_hash", "departure_geo_city_id", "arrival_geo_city_id", "departure_at",
        "service_class", "passengers_full", "passengers_child", "passengers_infant",
        "return_departure_at", "card_id", "result_id", "departure_avia_id", "arrival_avia_id",
    }
    clean = {key: value for key, value in checkout_ref.items() if key in allowed and value is not None}
    required = {"offer_hash", "departure_geo_city_id", "arrival_geo_city_id", "departure_at"}
    if not required.issubset(clean) or any(not clean.get(k) for k in required) or not isinstance(clean["offer_hash"],(str,dict)) or any(type(clean[k]) not in (str,int) for k in ("departure_geo_city_id","arrival_geo_city_id")) or not isinstance(clean["departure_at"],str):
        raise HTTPException(409, "Предложение не содержит данных для безопасного оформления")
    try:
        counts=avia_party_counts(clean)
    except ValueError:
        raise HTTPException(409,"Некорректный состав поиска.") from None
    if sum(counts)>1 and not group:
        raise HTTPException(409,"Групповое оформление этого предложения недоступно.")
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
    if payload.get("product") in ("rail", "bus"):
        try:
            offer = checked_ground_payload(payload)
        except (ValueError, KeyError, TypeError):
            raise HTTPException(409, "Предложение устарело или неполное.") from None
        return {"passenger": {**profile["passenger"], "voyager_type": "ADULT"},
                "customer": dict(profile["customer"]), "offer": offer,
                "summary": payload["offer_summary"], "product": payload["product"]}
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
    return {"passenger": passenger, "customer": customer, "offer": offer, "summary": summary,
            **({"live_avia":True} if not rail and payload.get("require_live_avia") is True else {})}


def _validate_group_avia_itinerary(ref, summary):
    """Check all timestamps; never present a partial return or an expired itinerary."""
    segments=summary.get("segments")
    if not isinstance(segments,list) or not segments:
        raise ValueError("Missing segments")
    def stamp(value):
        if not isinstance(value,str) or "T" not in value:
            raise ValueError("Missing flight time")
        parsed=datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError("Missing timezone")
        return parsed
    first=stamp(ref["departure_at"])
    if first<=datetime.now(first.tzinfo):
        raise ValueError("Flight already departed")
    if stamp(segments[0]["departure_at"])!=first:
        raise ValueError("Departure mismatch")
    previous=None
    for seg in segments:
        dep=stamp(seg["departure_at"])
        arr=stamp(seg["arrival_at"])
        if arr<=dep or (previous is not None and dep<previous):
            raise ValueError("Impossible flight chronology")
        previous=arr
    if ref.get("return_departure_at"):
        back=stamp(ref["return_departure_at"])
        indices=[i for i,seg in enumerate(segments) if stamp(seg["departure_at"])==back]
        if len(indices)!=1 or indices[0]<1 or stamp(summary["return_arrival_at"])!=previous:
            raise ValueError("Invalid return leg")
        if stamp(summary["arrival_at"])!=stamp(segments[indices[0]-1]["arrival_at"]):
            raise ValueError("Outbound arrival mismatch")
    elif stamp(summary["arrival_at"])!=previous:
        raise ValueError("Arrival mismatch")


def _group_avia_selection(collection,data,payload):
    ref=_safe_avia_offer(payload.get("checkout_ref") or {},group=True)
    counts=avia_party_counts(ref)
    ids=data.profile_ids or [data.profile_id]
    if not data.family_review or data.rail_infant or len(ids)!=sum(counts) or len(set(ids))!=len(ids):
        raise HTTPException(422,"Выберите всех пассажиров для состава поиска и сверьте данные.")
    profiles=[_selected_profile(collection,key) for key in ids]
    if len({_person_key(key,p) for key,p in zip(ids,profiles)})!=len(ids):
        raise HTTPException(422,"Выберите разных пассажиров.")
    departure=date.fromisoformat(ref["departure_at"][:10])
    passengers=[]
    docs=set()
    ages=[]
    customer=None
    for profile in profiles:
        _validate_air_passenger(profile,payload,group=True,birth_citizenship=data.birth_citizenship_confirmed)
        age=_age_on(date.fromisoformat(profile["passenger"]["birthday"]),departure)
        ages.append(age)
        passenger={**profile["passenger"],"voyager_type":_avia_category(age)}
        doc=passenger["document"]
        identity=(doc["document_type"],re.sub(r"[\s-]+","",doc["number"]).upper())
        if identity in docs:
            raise HTTPException(422,"Один документ выбран для нескольких пассажиров.")
        docs.add(identity)
        if doc["document_type"] in ("RUSSIAN_PASSPORT","BIRTH_CERTIFICATE"):
            names=profile.get("avia_names") or {}
            if not names.get("first_name") or not names.get("last_name"):
                raise HTTPException(422,"Укажите точное написание имени для авиабилета латиницей.")
            passenger.update({k:names.get(k) for k in ("first_name","last_name","middle_name")})
        if customer is None:
            customer={**profile["customer"],**{k:passenger.get(k) for k in ("first_name","last_name","middle_name")}}
        passengers.append(passenger)
    actual=tuple(sum(p["voyager_type"]==kind for p in passengers) for kind in ("ADULT","CHILD","INFANT"))
    if actual!=counts or ages[0]<18 or sum(a>=18 for a in ages)<counts[2]:
        raise HTTPException(422,"Состав по возрасту не совпадает с поиском или недостаточно взрослых сопровождающих. Первым выберите взрослого получателя.")
    summary=payload.get("offer_summary") or {}
    from decimal import Decimal
    try:
        amount=Decimal(str(summary["price_amount"]))
        if not amount.is_finite() or not 0<amount<=10000000 or summary["price_currency"]!="RUB":
            raise ValueError("Invalid price")
        if summary["departure_at"]!=ref["departure_at"] or summary["from"] in ("","—",None) or summary["to"] in ("","—",None) or summary.get("service_class")!=ref.get("service_class","Y"):
            raise ValueError("Invalid trip")
        if not summary["segments"] or any(not all(seg.get(k) not in (None,"","—") for k in ("from","to","flight","departure_at","arrival_at")) for seg in summary["segments"]):
            raise ValueError("Incomplete segments")
        if (payload["checkout_ref"].get("is_multi_pnr") or payload["checkout_ref"].get("checkout_parts") or summary.get("self_transfer")) and (summary.get("self_transfer") is not True or len(summary["segments"])<2):
            raise ValueError("Missing self-transfer review")
        if ref.get("return_departure_at") and (summary.get("return_departure_at")!=ref["return_departure_at"] or len(summary["segments"])<2 or not any(seg["departure_at"]==ref["return_departure_at"] for seg in summary["segments"][1:])):
            raise ValueError("Missing return review")
        _validate_group_avia_itinerary(ref,summary)
    except Exception:
        raise HTTPException(409,"Не удалось подтвердить маршрут, класс и цену группы.") from None
    return ids,profiles,{"product":"avia","group_avia":True,"offer":ref,"summary":summary,
                         "passengers":passengers,"customer":customer,
                         "birth_citizenship_confirmed":bool(data.birth_citizenship_confirmed and any(p["document"]["document_type"]=="BIRTH_CERTIFICATE" for p in passengers))}


def _booking_selection(collection, data, payload, *, assistant_belarus_air=False):
    """The submitted order is the seat assignment, not a set of passengers."""
    mode=payload.get("product")
    # Assistant exact-seat quotes have their own trusted product_type contract.
    # Do not interpret that rail reference as an aviation offer.
    if mode is None and payload.get("product_type")=="rail":
        if data.rail_infant or data.profile_ids not in (None,[data.profile_id]):
            raise HTTPException(422,"Для этого предложения выберите одного взрослого пассажира.")
        profile=_selected_profile(collection,data.profile_id)
        _validate_air_passenger(profile,payload)
        return [data.profile_id],[profile],_booking_snapshot(profile,payload)
    if mode in ("rail","bus"):
        try:
            count=ground_count(payload)
        except (ValueError,TypeError,KeyError):
            raise HTTPException(409,"Предложение устарело.") from None
    else:
        count=sum(avia_party_counts(_safe_avia_offer(payload.get("checkout_ref") or {},group=True)))
        raw_ref=payload.get("checkout_ref") or {}
        if count>1 or raw_ref.get("is_multi_pnr") or raw_ref.get("checkout_parts") or raw_ref.get("return_departure_at") or (payload.get("offer_summary") or {}).get("self_transfer"):
            return _group_avia_selection(collection,data,payload)
    infant=data.rail_infant
    if infant:
        if mode!="rail" or not data.family_review or count>=9:
            raise HTTPException(422,"Бесплатный билет без места доступен только в семейном оформлении поезда.")
        count+=1
    ids=data.profile_ids if data.profile_ids is not None else [data.profile_id]
    if len(ids)!=count or len(set(ids))!=count or (count==1 and ids[0]!=data.profile_id):
        raise HTTPException(422,"Выберите отдельного пассажира для каждого места.")
    if count==1:
        profile=_selected_profile(collection,ids[0])
        by_air = assistant_belarus_air and mode in (None, "avia") and payload.get("product_type") in (None, "avia") and _document_type(profile) == "BELARUSIAN_PASSPORT"
        if by_air:
            _validate_air_passenger(profile, payload, allow_belarus_air=True)
        else:
            _validate_booking_passenger(profile,payload)
        snapshot=_booking_snapshot(profile,payload)
        if by_air:
            # Keep the saved document type intact. Tutu documents FOREIGN_PASSPORT
            # as its generic non-Russian passport kind; do not guess a gateway code.
            document = snapshot["passenger"]["document"]
            snapshot["passenger"]["document"] = {**document, "document_type": "FOREIGN_PASSPORT"}
        return ids,[profile],snapshot
    if mode not in ("rail","bus"):
        raise HTTPException(409,"Групповое оформление этого предложения недоступно.")
    profiles=[_selected_profile(collection,key) for key in ids]
    if len({_person_key(key,p) for key,p in zip(ids,profiles)})!=count:
        raise HTTPException(422,"Выбран один человек с разными документами. Выберите разных пассажиров.")
    departure=date.fromisoformat(payload["checkout_ref"]["departure_at"][:10])
    ages=[_age_on(date.fromisoformat(p["passenger"]["birthday"]),departure) for p in profiles]
    if ages[0]<18:
        raise HTTPException(422,"Первым выберите взрослого получателя билетов.")
    family_rail=mode=="rail" and (infant or any(age<18 for age in ages))
    ref=checked_ground_payload(payload)
    family_bus=mode=="bus" and ref["passengers_child"]>0
    if family_bus:
        if not data.family_review or not data.bus_child_fare_confirmed:
            raise HTTPException(422,"Подтвердите, что проверили возрастные условия детского тарифа у перевозчика.")
        # Adult/minor is a conservative document/party guard, NOT a carrier's child-fare age limit.
        # The user explicitly selects the priced child slots; never infer or switch a tariff.
        adult_count=ref["passengers_adult"]
        if any(age<18 for age in ages[:adult_count]) or any(not 0<=age<18 for age in ages[adult_count:]):
            raise HTTPException(422,"Выберите сначала взрослых, затем детей по детским тарифам. Проверьте возраст на дату поездки.")
    documents=set()
    for i,profile in enumerate(profiles):
        _validate_booking_passenger(profile,payload,allow_rail_minor=family_rail,
                                    allow_bus_minor=family_bus and i>=ref["passengers_adult"])
        doc=profile["passenger"]["document"]
        identity=(doc["document_type"], re.sub(r"[\s-]+","",doc["number"]).upper())
        if identity in documents:
            raise HTTPException(422,"Один документ выбран для нескольких пассажиров. Проверьте профили.")
        documents.add(identity)
    snapshot={"product":mode,"offer":checked_ground_payload(payload),
              "summary":payload["offer_summary"],"passengers":[{**p["passenger"],"voyager_type":"ADULT"} for p in profiles],
              "customer":dict(profiles[0]["customer"])}
    if family_bus:
        snapshot["family_bus"]=True
        snapshot["bus_child_fare_confirmed"]=True
        for passenger in snapshot["passengers"][ref["passengers_adult"]:]:
            passenger["voyager_type"]="CHILD"
    if family_rail:
        if not data.family_review:
            raise HTTPException(409,"Обновите форму, чтобы увидеть детский тариф и подтвердить все места.")
        snapshot["family_rail"]=True
        if infant:
            snapshot["rail_infant"]=True
    return ids,profiles,snapshot


async def _quote_family_rail(snapshot,payload):
    """Quote current child/adult seat assignments before hashing the confirmation."""
    if not snapshot.get("family_rail"):
        return
    try:
        ref=checked_ground_payload(payload)
        raw=await tutu_mcp.get_rail_seatmap(payload["details_ref"],car_number=str(ref["car_number"]),view="full")
        car=full_car(raw,str(ref["car_number"]))
        departure=date.fromisoformat(ref["departure_at"][:10])
        passengers=snapshot["passengers"]
        assignments=[]
        per_seat=[]
        for number,passenger in zip(ref["seat_numbers"],passengers):
            age=_age_on(date.fromisoformat(passenger["birthday"]),departure)
            category=ticketed_category(age,raw.get("passenger_requirements"))
            # A minor with a paid seat is never implicitly converted to a free baby.
            passenger["voyager_type"]=category
            assignments.append((str(number),category))
            amount=ticketed_fares(car,[(str(number),category)]).get(ref["fare_type"])
            if amount is None:
                raise ValueError("Seat/category fare unavailable")
            per_seat.append(str(amount))
        if snapshot.get("rail_infant"):
            baby=passengers[-1]
            age=_age_on(date.fromisoformat(baby["birthday"]),departure)
            if not free_infant_eligible(age,raw.get("passenger_requirements")):
                raise ValueError("Free infant fare unavailable")
            baby["voyager_type"]="INFANT"
            per_seat.append("0")
        total=ticketed_fares(car,assignments).get(ref["fare_type"])
        if total is None:
            raise ValueError("Common fare unavailable")
        snapshot["summary"]={**payload["offer_summary"],"price_amount":str(total),
                             "price_preliminary":True,"price_basis":"selected_passengers",
                             "seat_prices":per_seat}
    except Exception:
        raise HTTPException(409,"Не удалось подтвердить семейный тариф для выбранных мест. Проверьте места и документы или оформите на Туту.") from None


async def _recheck_group_avia(snapshot):
    """Fail closed on stale fare; never substitute a different flight or variant."""
    from decimal import Decimal
    from bot.handlers.tutu import _booking_summary
    ref=snapshot["offer"]
    summary=snapshot["summary"]
    a,c,i=avia_party_counts(ref)
    try:
        from bot.services.travel_checkout import valid_date
        if not valid_date({"departure_at":ref["departure_at"]},ref["departure_at"][:10]):
            raise ValueError("Departure passed")
        expected_price=Decimal(str(summary["price_amount"]))
        if summary.get("price_currency")!="RUB" or not expected_price.is_finite() or not 0<expected_price<=10_000_000:
            raise ValueError("Unconfirmed price")
        def query_place(value):
            codes={a or b for a,b in re.findall(r"\(([A-Z]{3})\)|,\s*([A-Z]{3})(?:\s|,|$)",value)}
            return next(iter(codes)) if len(codes)==1 else value
        raw=await tutu_mcp.search_avia_all(summary.get("search_origin") or query_place(summary["from"]),summary.get("search_destination") or query_place(summary["to"]),ref["departure_at"][:10],adults=a,children=c,infants=i,**({"return_date":ref["return_departure_at"][:10]} if ref.get("return_departure_at") else {}))
        matches=[]
        for item in raw.get("offers") or []:
            candidate=item.get("checkout_ref") or {}
            try:
                current=_safe_avia_offer(candidate,group=True)
            except HTTPException:
                continue
            if any(current.get(k)!=ref.get(k) for k in ("departure_geo_city_id","arrival_geo_city_id","departure_at","service_class","return_departure_at")) or avia_party_counts(current)!=(a,c,i):
                continue
            try:
                now=_booking_summary(item)
            except (ValueError,TypeError,AttributeError,KeyError):
                continue
            if snapshot.get("birth_citizenship_confirmed") and now.get("domestic_ru") is not True:
                continue
            if any(now.get(k)!=summary.get(k) for k in ("from","to","departure_at","arrival_at","segments","service_class","fare_family","baggage","price_currency","self_transfer","return_departure_at","return_arrival_at","fare_conditions")):
                continue
            if current.get("offer_hash")!=ref.get("offer_hash") and (not summary.get("fare_conditions") or (raw.get("meta") or {}).get("complete") is not True):
                continue
            if Decimal(str(now["price_amount"]))==expected_price:
                matches.append(current)
        if len(matches)!=1:
            raise ValueError("Offer changed or not unique")
        return matches[0]
    except Exception:
        raise HTTPException(409,"Не удалось подтвердить тот же авиабилет и его цену. Повторите поиск.") from None


def _selection_fingerprint(snapshot,ids,owner):
    selection={"selected_profile_id":ids[0]} if len(ids)==1 else {"selected_profile_ids":ids}
    return _profile_crypto().fingerprint({**snapshot,**selection},owner_id=owner,purpose="booking-snapshot")


def _review_profile(profile,passenger,customer):
    review=_flatten_profile(profile)
    for key in ("first_name","last_name","middle_name"):
        review[f"document_{key}"]=review[key]
        review[key]=passenger.get(key) or ""
        review[f"customer_{key}"]=customer.get(key) or ""
    review["email"]=customer["email"]
    review["phone"]=customer["phone"]
    return review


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
async def assistant_pairing_js(request: Request):
    _enabled_pairing_bot()
    path = Path(__file__).parent / "static" / "assistant_pairing.js"
    # This file is static; no credentials or user data are compressed.
    headers = {"Vary": "Accept-Encoding"}
    encodings = {}
    for entry in request.headers.get("accept-encoding", "").lower().split(","):
        coding, _, params = entry.strip().partition(";")
        if coding in ("gzip", "*"):
            match = re.fullmatch(r"\s*q\s*=\s*(0(?:\.\d+)?|1(?:\.0+)?)\s*", params)
            encodings[coding] = not params or bool(match and float(match[1]) > 0)
    if encodings.get("gzip", encodings.get("*", False)):
        return Response(gzip.compress(path.read_bytes(), compresslevel=9, mtime=0),
                        media_type="application/javascript",
                        headers={**headers, "Content-Encoding": "gzip"})
    return FileResponse(path, media_type="application/javascript", headers=headers)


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
async def assistant_pair_start(request: Request, response: Response, reconnect: bool = False):
    bot = _enabled_pairing_bot()
    if request.cookies.get(OWNER_REVIEW_COOKIE):
        raise HTTPException(403, "Пары создаются в браузере помощника")
    _rate_limit(f"assistant-pair:{request.client.host if request.client else 'unknown'}", 40)
    cookie = request.cookies.get(ASSISTANT_COOKIE, "")
    if not reconnect and await assistant_pairing.owner_for_checkout(cookie):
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
    try:
        owner = await asyncio.wait_for(
            assistant_pairing.owner_for_checkout(request.cookies.get(ASSISTANT_COOKIE, "")), timeout=6,
        )
    except asyncio.TimeoutError:
        raise HTTPException(503, "Проверка подключения не ответила. Повторите проверку.") from None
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


class AssistantChatConfirm(AssistantQuoteSelection):
    profile_id: str = Field(min_length=1, max_length=80)
    confirmation_token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    confirmed: bool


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
    result = {"review_url": f"{EXPECTED_ORIGIN}/assistant/review#quote={data.quote_id}"}
    if _chat_order_allowed(owner):
        result["chat_order"] = True
    return result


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


@app.post("/api/assistant/preview")
async def assistant_public_preview(data: AssistantQuoteSelection, request: Request):
    _enabled_pairing_bot()
    _rate_limit(f"assistant-preview:{request.client.host if request.client else 'unknown'}", 40)
    offer = await assistant_booking.preview(data.quote_id)
    if not offer:
        raise HTTPException(404, "Предложение истекло или больше не доступно для просмотра")
    return {"offer": offer}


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
    return await _confirm_assistant_order(data, request, session, _assistant_owner_session)


def _chat_order_allowed(owner: int) -> bool:
    # First-party pilot only; do not extend previously approved guest grants.
    from bot.handlers.admin import ADMIN_IDS
    return owner in ADMIN_IDS


async def _assistant_chat_order_session(request: Request, quote_id: str, *, allow_receipt: bool = False):
    _enabled_pairing_bot()
    token = request.cookies.get(ASSISTANT_COOKIE, "")
    owner = await assistant_pairing.owner_for_checkout(token)
    if owner is None:
        raise HTTPException(401, "Сначала подключите помощника")
    if not _chat_order_allowed(owner) or request.cookies.get(OWNER_REVIEW_COOKIE):
        raise HTTPException(403, "Этот способ оформления недоступен")
    _rate_limit(f"assistant-chat-order:{owner}", 20)
    session = await assistant_booking.chat_session(token, quote_id, receipt=allow_receipt)
    if not session or session["telegram_id"] != owner:
        raise HTTPException(409, "Предложение истекло или разовое подключение не было завершено")
    return session


def _chat_document(profile):
    mask = _mask_profile(profile)
    return {key: mask[key] for key in ("name", "document_type", "document", "email")}


@app.post("/api/assistant/order/manual-avia")
async def assistant_manual_avia(data: AssistantQuoteSelection, request: Request):
    # The user selected this flight, but the public Tutu link never gets any
    # passenger data. Only the provider's ordinary form sets document/country.
    session = await _assistant_chat_order_session(request, data.quote_id)
    if session["checkout_state"] != "DRAFT" or session["payload"].get("product_type") == "rail":
        raise HTTPException(409, "Нужен новый авиабилет, по которому ещё не начато оформление")
    current = await _reprice_assistant_offer(session["payload"])
    latest = await _assistant_chat_order_session(request, data.quote_id)
    if latest["checkout_state"] != "DRAFT" or latest["payload"] != session["payload"]:
        raise HTTPException(409, "Состояние билета изменилось. Обновите поиск.")
    allowed = {
        "offer_hash", "departure_geo_city_id", "arrival_geo_city_id", "departure_at",
        "service_class", "passengers_full", "passengers_child", "passengers_infant",
        "card_id", "result_id", "departure_avia_id", "arrival_avia_id",
    }
    raw = _safe_avia_offer(current["checkout_ref"])
    lookup = {k: v for k, v in raw.items() if k in allowed}
    try:
        fallback = current.get("manual_search_url", "")
        if "\\" in fallback or any(c.isspace() for c in fallback):
            raise ValueError("Invalid avia search URL")
        fallback = _validate_payment_url(fallback)
        parsed_fallback = urlparse(fallback)
        if parsed_fallback.hostname not in {"avia.tutu.ru", "www.tutu.ru", "tutu.ru"}:
            raise ValueError("Unknown avia search host")
        # create_checkout_link for avia returns a URL; it neither holds nor registers.
        result = await asyncio.wait_for(tutu_mcp.create_checkout_link({
            "product_type": "avia", "search_results_url": fallback, **lookup,
        }), timeout=20)
        candidate = str(result.get("checkout_url") or "")
        if "\\" in candidate or any(c.isspace() for c in candidate):
            raise ValueError("Invalid avia link")
        url = urlparse(candidate)
        if (result.get("kind") == "deeplink" and url.scheme == "https"
                and url.hostname == "mtp-deeplink.tutu.ru" and url.port in (None, 443)
                and url.username is None and url.password is None and not url.fragment
                and url.path.rstrip("/") == "/api/v1/deeplink/explicit/avia"):
            return {"checkout_url": candidate, "offer": current["offer_summary"]}
        raise ValueError("No exact avia checkout link")
    except Exception:
        raise HTTPException(409, "Туту не дал прямую ссылку на этот рейс. Обновите поиск или откройте Туту.") from None


@app.post("/api/assistant/order/documents")
async def assistant_chat_documents(data: AssistantQuoteSelection, request: Request):
    session = await _assistant_chat_order_session(request, data.quote_id)
    if session["checkout_state"] not in {"DRAFT", "READY"}:
        raise HTTPException(409, "Оформление уже начато")
    loaded = await _load_profile(session["telegram_id"])
    collection, version = loaded or ({}, 0)
    rail = session["payload"].get("product_type") == "rail"
    profiles = []
    for key, profile in _profiles(collection).items():
        mask = _mask_profile(profile)
        by_air = (not rail and mask["document_type"] == "BELARUSIAN_PASSPORT"
                  and mask["age_years"] >= 18)
        if by_air or (mask["single_booking_supported"] and (rail or mask["avia_ready"])):
            profiles.append({"id": key, **_chat_document(profile)})
    return {"profile_version": version, "profiles": profiles}


@app.post("/api/assistant/order/prepare")
async def assistant_chat_prepare(data: AssistantOwnerPrepare, request: Request):
    session = await _assistant_chat_order_session(request, data.quote_id)
    if session["checkout_state"] not in {"DRAFT", "READY"}:
        raise HTTPException(409, "Оформление уже начато")
    current = await _reprice_assistant_offer(session["payload"])
    session = await _assistant_chat_order_session(request, data.quote_id)
    if not await assistant_booking.replace_review_price(session, current):
        raise HTTPException(409, "Предложение истекло или оформление уже началось")
    return await _prepare_saved_booking(
        BookingPrepare(profile_id=data.profile_id, expected_version=data.expected_version, review_full=False),
        {**session, "payload": current, "checkout_state": "DRAFT"}, masked_chat=True,
    )


@app.post("/api/assistant/order/confirm")
async def assistant_chat_confirm(data: AssistantChatConfirm, request: Request):
    session = await _assistant_chat_order_session(request, data.quote_id)
    if not data.confirmed:
        raise HTTPException(422, "Подтвердите конкретный заказ в чате")
    return await _confirm_assistant_order(data, request, session, _assistant_chat_order_session, masked_chat=True)


async def _confirm_assistant_order(data, request, session, get_session, *, masked_chat=False):
    if session["checkout_state"] != "READY":
        raise HTTPException(409, "Оформление уже начато или завершено")
    current = await _reprice_assistant_offer(session["payload"])
    updated = await get_session(request, data.quote_id)
    if updated["payload"] != session["payload"] or updated["checkout_state"] != "READY":
        raise HTTPException(409, "Данные сверки изменились")
    if current["offer_summary"] != session["payload"]["offer_summary"]:
        summary = current["offer_summary"]
        raise HTTPException(409, {
            "code": "PRICE_CHANGED", "message": "Цена изменилась. Сверьте её заново.",
            "price": {"amount": summary["price_amount"], "currency": summary["price_currency"]},
        })
    await _confirm_saved_booking(
        BookingConfirmation(profile_id=data.profile_id, confirmation_token=data.confirmation_token,
                            confirmed=True, reviewed_full=not masked_chat),
        updated, refreshed_assistant_ref=current["checkout_ref"], masked_chat=masked_chat,
    )
    # The provider call can outlive the review or its grant. Release only the
    # persisted result, after rechecking the same owner/browser binding.
    receipt = await get_session(request, data.quote_id, allow_receipt=True)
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
    if session["payload"].get("product") in ("rail","bus"):
        try:
            ref = {"transport":session["payload"]["product"], **checked_ground_payload(session["payload"])}
        except (ValueError,KeyError,TypeError):
            raise HTTPException(409, "Предложение устарело.") from None
    else:
        _safe_avia_offer(ref,group=True)
    family_bus=session["payload"].get("family_bus") is True
    if family_bus:
        fresh=await _recheck_ground(session["payload"])
        if not isinstance(fresh,dict):
            raise HTTPException(409,"Не удалось подтвердить выбранный автобус. Повторите поиск.")
        ref={"transport":"bus",**fresh}
    async def followup():
        from bot.services.purchase_followup import safe_schedule
        payload = session["payload"]
        await safe_schedule(session["telegram_id"], payload.get("product") or "avia",
                            payload.get("offer_summary"))
    try:
        result = await tutu_mcp.create_checkout_link(ref)
        if result.get("kind")=="deeplink_parts":
            if family_bus:
                raise ValueError("Unexpected split family bus checkout")
            parts=result.get("checkout_parts") or []
            expected=ref.get("checkout_parts")
            if not isinstance(parts,list) or len(parts)<2 or (isinstance(expected,list) and len(expected)!=len(parts)):
                raise ValueError("Incomplete separate-ticket links")
            links=[]
            for i,part in enumerate(parts,1):
                url=_validate_payment_url(str(part.get("checkout_url") or ""))
                route=" → ".join(str(part.get(k) or "").strip() for k in ("from","to")) if part.get("from") and part.get("to") else ""
                links.append({"url":url,"label":f"Билет {i} из {len(parts)}"+(" · "+route[:180] if route else "")})
            await followup()
            return {"parts":links,"self_transfer":True}
        url = _validate_payment_url(str(result.get("checkout_url") or result.get("search_results_url") or ""))
    except Exception:
        raise HTTPException(502, "Не удалось получить ссылку. Повторите поиск.") from None
    redirect = (result.get("kind") in ("search_redirect", "deeplink_parts")
                or not result.get("checkout_url")
                or result.get("checkout_url")==result.get("search_results_url"))
    if not redirect and not family_bus:
        await followup()
    return {"url": url, "search_redirect": redirect}


@app.post("/api/booking/prepare")
async def api_prepare_booking(data: BookingPrepare, request: Request):
    session = await _session(request, csrf=True, rate_limit=True)
    return await _prepare_saved_booking(data, session)


async def _prepare_saved_booking(data: BookingPrepare, session: dict, *, masked_chat=False):
    if session["purpose"] != "booking" or session.get("checkout_state") not in {"DRAFT", "READY"}:
        raise HTTPException(409, "Создание или повторное подтверждение брони недоступно")
    await _require_no_previous_attempt(session)
    if not data.review_full and not masked_chat:
        raise HTTPException(422, "Откройте полные данные для сверки перед подтверждением")
    loaded = await _load_profile(session["telegram_id"])
    if not loaded:
        raise HTTPException(409, "Сначала сохраните профиль")
    collection, profile_version = loaded
    if data.expected_version != profile_version:
        raise HTTPException(409, "Список изменился. Откройте форму заново.")
    ids,profiles,snapshot = _booking_selection(
        collection, data, session["payload"], assistant_belarus_air=masked_chat,
    )
    profile=profiles[0]
    await _quote_family_rail(snapshot,session["payload"])
    snapshot_hash = _selection_fingerprint(snapshot,ids,session["telegram_id"])
    if snapshot.get("group_avia") or snapshot.get("live_avia"):
        await _recheck_group_avia(snapshot)
    elif not snapshot.get("family_rail"):
        await _recheck_ground(session["payload"])
    confirmation_token = secrets.token_urlsafe(32)
    prepared = await prepare_booking(
        session["launch_id"], session["telegram_id"], snapshot_hash, profile_version,
        hashlib_sha256(confirmation_token),
    )
    if not prepared:
        raise HTTPException(409, "Состояние оформления изменилось. Откройте форму заново.")
    if masked_chat:
        return {"booking_state": "READY", "profile_masked": _chat_document(profile),
                "offer_summary": snapshot["summary"], "confirmation_token": confirmation_token}
    passengers=snapshot.get("passengers") or [snapshot["passenger"]]
    reviews=[_review_profile(p,passenger,snapshot["customer"]) for p,passenger in zip(profiles,passengers)]
    for i,review in enumerate(reviews):
        seats=snapshot["offer"].get("seat_numbers") or []
        review["seat_number"]=seats[i] if i<len(seats) else None
        review["buyer"]=i==0
        review["voyager_type"]=passengers[i]["voyager_type"]
        if snapshot.get("family_rail"):
            review["seat_price"]=snapshot["summary"]["seat_prices"][i]
        if snapshot.get("family_bus"):
            review["age_on_departure"]=_age_on(date.fromisoformat(passengers[i]["birthday"]),
                date.fromisoformat(snapshot["offer"]["departure_at"][:10]))
    return {
        "booking_state":"READY",
        "profile_masked":_mask_profile(profile),
        "offer_summary":snapshot["summary"],
        "confirmation_token":confirmation_token,
        "review":reviews[0],
        "reviews":reviews,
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


async def _confirm_saved_booking(data: BookingConfirmation, session: dict, *, refreshed_assistant_ref: dict | None = None, masked_chat: bool = False):
    _rate_limit(f"confirm-user:{session['telegram_id']}", 4)
    if masked_chat and (not session.get("assistant_browser_hash") or not _chat_order_allowed(session["telegram_id"])):
        raise HTTPException(403, "Этот способ оформления недоступен")
    if session["purpose"] != "booking" or not data.confirmed or not (data.reviewed_full or masked_chat):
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
    ids,profiles,snapshot = _booking_selection(
        collection, data, session["payload"], assistant_belarus_air=masked_chat,
    )
    profile=profiles[0]
    if data.reviewed_profile is not None:
        if len(ids)!=1:
            raise HTTPException(422,"Сверьте весь состав пассажиров.")
        reviewed = _validated_profile(data.reviewed_profile)
        if _flatten_profile(reviewed) != _flatten_profile(profile):
            raise HTTPException(409, "Полные данные отличаются от профиля. Исправьте профиль и подтвердите заново.")
    await _quote_family_rail(snapshot,session["payload"])
    snapshot_hash = _selection_fingerprint(snapshot,ids,session["telegram_id"])
    if snapshot.get("group_avia") or snapshot.get("live_avia"):
        fresh_ref = await _recheck_group_avia(snapshot)
    else:
        fresh_ref = None if snapshot.get("family_rail") else await _recheck_ground(session["payload"])
    if session.get("assistant_browser_hash"):
        if refreshed_assistant_ref is None:
            raise HTTPException(409,"Подтвердите актуальное предложение ассистента.")
        if session["payload"].get("product_type")=="rail":
            transport_offer={"rail_offer":_safe_rail_offer(refreshed_assistant_ref,snapshot["summary"])}
        else:
            transport_offer={"avia_offer":_safe_avia_offer(refreshed_assistant_ref)}
    else:
        product=snapshot.get("product","avia")
        transport_offer={f"{product}_offer":fresh_ref if isinstance(fresh_ref,dict) and product in ("bus","avia") else snapshot["offer"]}
    if snapshot.get("family_bus") and not isinstance(fresh_ref,dict):
        raise HTTPException(409,"Не удалось подтвердить актуальное семейное предложение. Повторите поиск.")
    started = await begin_booking_invocation(
        session["launch_id"], session["telegram_id"], data.confirmation_token,
        snapshot_hash, profile_version,
        **({"assistant_browser_hash": session["assistant_browser_hash"]} if session.get("assistant_browser_hash") else {}),
        **({"assistant_chat": True} if masked_chat else {}),
    )
    if not started:
        raise HTTPException(409, "Подтверждение устарело или данные изменились. Перечитайте сведения заново.")
    phase = "provider_call"
    try:
        result = await tutu_mcp.register_checkout_passengers(
            passengers=snapshot.get("passengers") or [snapshot["passenger"]],
            customer=snapshot["customer"],
            **transport_offer,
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
    # Provider success is already durable. A follow-up failure must never
    # change the checkout outcome or trigger another registration.
    from bot.services.purchase_followup import safe_schedule
    payload = session["payload"]
    await safe_schedule(
        session["telegram_id"],
        payload.get("product") or payload.get("product_type") or "avia",
        snapshot.get("summary"),
    )
    return safe_result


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
