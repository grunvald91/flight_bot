"""
Адаптер данных: сырой объект предложения -> модель отображения (CardView).

Принципы (из ТЗ):
  * ничего не додумываем: нет данных -> «Не указано»;
  * в модель попадает только белый список полей; паспорта, телефоны, e-mail,
    имена пассажиров и любые другие поля входного объекта игнорируются;
  * наличие единой ссылки оплаты (single_payment_link и т. п.) НЕ означает
    защищённой стыковки. Самостоятельной считается только пересадка с явным
    признаком connection.self_transfer = true;
  * условия не обобщаются: если сегменты различаются, это показывается как
    «Различается по сегментам», а детали выводятся по каждому сегменту.

Формат входного объекта (все поля необязательны, кроме directions):

{
  "id": "offer-123",
  "price": {"amount": 5992, "currency": "RUB"},   # итог за ВЕСЬ маршрут и ВСЕХ пассажиров
  "price_checked_at": "2026-12-03T14:37",           # локальное время поиска, если известно
  "trip_type": "one_way" | "round_trip",            # если нет: по числу направлений
  "passengers": {"adults": 1, "children": 0, "infants": 0},
  "directions": [
    {
      "duration_min": 225,                           # общая длительность от поставщика
      "segments": [
        {
          "carrier": "Аэрофлот", "flight_number": "SU-1127",
          "cabin": "economy",                        # economy|premium_economy|business|first
          "duration_min": 225,
          "dep": {"city": "Сочи", "airport": "Сочи", "iata": "AER",
                  "terminal": "B", "local": "2026-12-03T19:30"},
          "arr": {"city": "Москва", "airport": "Шереметьево", "iata": "SVO",
                  "terminal": "B", "local": "2026-12-03T23:15"},
          "carry_on": {"included": true, "weight_kg": 10},
          "baggage":  {"included": false},           # или {"included": true, "pieces": 1, "weight_kg": 23}
          "refundable": false, "exchangeable": false,
          "connection": {"layover_min": 130, "self_transfer": true}   # пересадка ПОСЛЕ этого сегмента
        }
      ]
    }
  ]
}
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

UNKNOWN = "Не указано"
SELF_TRANSFER_WARNING = "Самостоятельная пересадка. Стыковка не защищена"

CURRENCIES = {"RUB": "₽", "USD": "$", "EUR": "€", "KZT": "₸", "BYN": "Br", "TRY": "₺", "AED": "AED"}
CABINS = {
    "economy": "Эконом",
    "premium_economy": "Премиум-эконом",
    "business": "Бизнес",
    "first": "Первый",
}
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря"]

# после этого числа сегментов (всего по всем направлениям) автоматически включается компактный вид
AUTO_COMPACT_FROM_SEGMENTS = 2


# --------------------------------------------------------------------------
# Модель отображения
# --------------------------------------------------------------------------
@dataclass
class Point:
    city: str = UNKNOWN
    iata: str = ""
    airport: str = ""
    terminal: str = ""
    time: str = ""          # "19:30" или "" если неизвестно
    offset: int = 0         # смещение даты относительно вылета направления (+1, +2 ...)

    @property
    def show_airport(self) -> bool:
        """Название аэропорта показываем, если оно не дублирует город (например, «Стамбул»)."""
        return bool(self.airport) and self.airport.strip().lower() != self.city.strip().lower()

    @property
    def place_line(self) -> str:
        """IATA · терминал X (то, что показываем под городом)."""
        parts = []
        if self.iata:
            parts.append(self.iata)
        if self.terminal:
            parts.append(f"терминал {self.terminal}")
        return " · ".join(parts)


@dataclass
class Cond:
    """Одно условие. state: yes | no | unknown | mixed."""
    state: str
    value: str

    def key(self) -> tuple[str, str]:
        return (self.state, self.value)


@dataclass
class Segment:
    dep: Point
    arr: Point
    carrier: str = UNKNOWN
    flight: str = UNKNOWN
    duration: str = UNKNOWN
    cabin: str = UNKNOWN
    carry_on: Cond = field(default_factory=lambda: Cond("unknown", UNKNOWN))
    baggage: Cond = field(default_factory=lambda: Cond("unknown", UNKNOWN))
    refund: Cond = field(default_factory=lambda: Cond("unknown", UNKNOWN))
    exchange: Cond = field(default_factory=lambda: Cond("unknown", UNKNOWN))

    @property
    def route_codes(self) -> str:
        a = self.dep.iata or "?"
        b = self.arr.iata or "?"
        return f"{a} → {b}"

    @property
    def flight_label(self) -> str:
        if self.carrier == UNKNOWN and self.flight == UNKNOWN:
            return UNKNOWN
        if self.carrier == UNKNOWN:
            return self.flight
        if self.flight == UNKNOWN:
            return self.carrier
        return f"{self.carrier} · {self.flight}"


@dataclass
class Connection:
    """Пересадка между сегментами i и i+1."""
    city: str = UNKNOWN
    iata: str = ""
    layover: str = UNKNOWN          # «2 ч 10 мин» или «Не указано»
    layover_known: bool = False
    self_transfer: bool = False
    airport_change: str = ""        # «IST → SAW», если аэропорты прилёта и вылета различаются


@dataclass
class Direction:
    label: str
    date_label: str
    duration: str
    segments: list[Segment]
    connections: list[Connection]

    @property
    def direct(self) -> bool:
        return len(self.segments) == 1

    @property
    def stops(self) -> int:
        return max(len(self.segments) - 1, 0)

    @property
    def stops_label(self) -> str:
        n = self.stops
        return "Прямой" if n == 0 else f"{n} {plural(n, 'пересадка', 'пересадки', 'пересадок')}"

    @property
    def first(self) -> Point:
        return self.segments[0].dep

    @property
    def last(self) -> Point:
        return self.segments[-1].arr

    @property
    def has_self_transfer(self) -> bool:
        return any(c.self_transfer for c in self.connections)


@dataclass
class SegmentRow:
    """Строка таблицы «условия по сегментам» (только отличающиеся поля)."""
    title: str
    items: list[tuple[str, Cond]]


@dataclass
class CardView:
    offer_id: str
    mode: str                        # compact | detailed
    price: str
    currency: str
    trip_label: str
    trip_type: str
    price_scope: str
    pax_total: str
    pax_composition: str
    cabin: Cond
    directions: list[Direction]
    carry_on: Cond
    baggage: Cond
    refund: Cond
    exchange: Cond
    segment_rows: list[SegmentRow]
    price_note: str
    segment_count: int

    @property
    def has_self_transfer(self) -> bool:
        return any(d.has_self_transfer for d in self.directions)

    @property
    def conditions_differ(self) -> bool:
        return bool(self.segment_rows)

    def fingerprint(self) -> str:
        """Стабильный хеш видимого содержимого (ключ кеша)."""
        data = asdict(self)
        data["offer_id"] = ""            # id не рисуется, на картинку не влияет
        payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Вспомогательные функции
# --------------------------------------------------------------------------
def plural(n: int, one: str, few: str, many: str) -> str:
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return one
    if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        return few
    return many


def _s(v: Any) -> str:
    """Строка или '' (пустые значения и не-строки считаем отсутствием)."""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    return ""


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        number = float(v)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _bool(v: Any) -> Optional[bool]:
    return v if isinstance(v, bool) else None


def _parse_local(v: Any) -> Optional[dt.datetime]:
    """ISO-строка локального времени аэропорта. Часовой пояс отбрасываем: время уже местное."""
    s = _s(v)
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "")).replace(tzinfo=None)
    except ValueError:
        return None


def fmt_duration(minutes: Any) -> str:
    m = _num(minutes)
    if m is None or m < 0:
        return UNKNOWN
    m = int(round(m))
    h, mm = divmod(m, 60)
    if h and mm:
        return f"{h} ч {mm} мин"
    if h:
        return f"{h} ч"
    return f"{mm} мин"


def fmt_date(d: Optional[dt.datetime]) -> str:
    if d is None:
        return UNKNOWN
    return f"{d.day} {MONTHS[d.month - 1]}, {WEEKDAYS[d.weekday()]}"


def fmt_price(amount: Any) -> str:
    n = _num(amount)
    if n is None or n < 0:
        return UNKNOWN
    if abs(n - round(n)) < 0.005:
        return f"{int(round(n)):,}".replace(",", "\u00a0")
    return f"{n:,.2f}".replace(",", "\u00a0").replace(".", ",")


# --------------------------------------------------------------------------
# Условия
# --------------------------------------------------------------------------
def _cond_carry_on(raw: Any) -> Cond:
    if not isinstance(raw, dict) or _bool(raw.get("included")) is None:
        return Cond("unknown", UNKNOWN)
    if not raw["included"]:
        return Cond("no", "Нет")
    w = _num(raw.get("weight_kg"))
    return Cond("yes", f"{w:g} кг" if w else "Включена")


def _cond_baggage(raw: Any) -> Cond:
    if not isinstance(raw, dict) or _bool(raw.get("included")) is None:
        return Cond("unknown", UNKNOWN)
    if not raw["included"]:
        return Cond("no", "Нет")
    pieces, w = _num(raw.get("pieces")), _num(raw.get("weight_kg"))
    parts = []
    if pieces:
        p = int(pieces)
        parts.append(f"{p} {plural(p, 'место', 'места', 'мест')}")
    if w:
        parts.append(f"{w:g} кг")
    return Cond("yes", " · ".join(parts) if parts else "Включён")


def _cond_bool(raw: Any, yes: str, no: str) -> Cond:
    b = _bool(raw)
    if b is None:
        return Cond("unknown", UNKNOWN)
    return Cond("yes", yes) if b else Cond("no", no)


# --------------------------------------------------------------------------
# Сборка
# --------------------------------------------------------------------------
def _point(raw: Any, dir_date: Optional[dt.date]) -> Point:
    raw = raw if isinstance(raw, dict) else {}
    local = _parse_local(raw.get("local"))
    offset = 0
    if local is not None and dir_date is not None:
        offset = (local.date() - dir_date).days
    return Point(
        city=_s(raw.get("city")) or UNKNOWN,
        iata=_s(raw.get("iata")).upper(),
        airport=_s(raw.get("airport")),
        terminal=_s(raw.get("terminal")),
        time=local.strftime("%H:%M") if local else "",
        offset=offset,
    )


def _segment(raw: Any, dir_date: Optional[dt.date]) -> Segment:
    raw = raw if isinstance(raw, dict) else {}
    cabin_raw = _s(raw.get("cabin")).lower()
    return Segment(
        dep=_point(raw.get("dep"), dir_date),
        arr=_point(raw.get("arr"), dir_date),
        carrier=_s(raw.get("carrier")) or UNKNOWN,
        flight=_s(raw.get("flight_number")) or UNKNOWN,
        duration=fmt_duration(raw.get("duration_min")),
        cabin=CABINS.get(cabin_raw, UNKNOWN),
        carry_on=_cond_carry_on(raw.get("carry_on")),
        baggage=_cond_baggage(raw.get("baggage")),
        refund=_cond_bool(raw.get("refundable"), "Возможен", "Невозможен"),
        exchange=_cond_bool(raw.get("exchangeable"), "Разрешён", "Запрещён"),
    )


def _connection(prev: Segment, nxt: Segment, raw_conn: Any) -> Connection:
    raw_conn = raw_conn if isinstance(raw_conn, dict) else {}
    layover_min = _num(raw_conn.get("layover_min"))
    known = layover_min is not None and layover_min >= 0
    change = ""
    if prev.arr.iata and nxt.dep.iata and prev.arr.iata != nxt.dep.iata:
        change = f"{prev.arr.iata} → {nxt.dep.iata}"
    return Connection(
        city=prev.arr.city,
        iata=prev.arr.iata,
        layover=fmt_duration(layover_min) if known else UNKNOWN,
        layover_known=known,
        # только явный признак; единая ссылка оплаты ничего не означает
        self_transfer=raw_conn.get("self_transfer") is True,
        airport_change=change,
    )


def _direction(raw: Any, index: int) -> Optional[Direction]:
    raw = raw if isinstance(raw, dict) else {}
    raw_segments = [s for s in (raw.get("segments") or []) if isinstance(s, dict)]
    if not raw_segments:
        return None
    first_dep = _parse_local((raw_segments[0].get("dep") or {}).get("local"))
    dir_date = first_dep.date() if first_dep else None
    segments = [_segment(s, dir_date) for s in raw_segments]
    connections = [
        _connection(segments[i], segments[i + 1], raw_segments[i].get("connection"))
        for i in range(len(segments) - 1)
    ]
    label = "Туда" if index == 0 else "Обратно" if index == 1 else f"Перелёт {index + 1}"
    return Direction(
        label=label,
        date_label=fmt_date(first_dep),
        duration=fmt_duration(raw.get("duration_min")),
        segments=segments,
        connections=connections,
    )


def _merge(conds: list[Cond]) -> Cond:
    keys = {c.key() for c in conds}
    if len(keys) == 1:
        return conds[0]
    return Cond("mixed", "Данные по сегментам неполные" if any(c.state=="unknown" for c in conds) else "Различается по сегментам")


def _pax(raw: Any) -> tuple[str, str]:
    """(«4 пассажира», «2 взрослых, 1 ребёнок, 1 младенец»). Только количества."""
    if not isinstance(raw, dict):
        return UNKNOWN, UNKNOWN
    counts = []
    for key in ("adults", "children", "infants"):
        v = _num(raw.get(key))
        counts.append(int(v) if v is not None and v >= 0 else 0)
    adults, children, infants = counts
    total = adults + children + infants
    if total == 0:
        return UNKNOWN, UNKNOWN
    parts = []
    if adults:
        parts.append(f"{adults} {plural(adults, 'взрослый', 'взрослых', 'взрослых')}")
    if children:
        parts.append(f"{children} {plural(children, 'ребёнок', 'ребёнка', 'детей')}")
    if infants:
        parts.append(f"{infants} {plural(infants, 'младенец', 'младенца', 'младенцев')}")
    return f"{total} {plural(total, 'пассажир', 'пассажира', 'пассажиров')}", ", ".join(parts)


def choose_mode(raw: dict) -> str:
    total = sum(
        len([s for s in (d.get("segments") or []) if isinstance(s, dict)])
        for d in (raw.get("directions") or []) if isinstance(d, dict)
    )
    return "compact" if total >= AUTO_COMPACT_FROM_SEGMENTS else "detailed"


def build_view(raw: dict, mode: Optional[str] = None) -> CardView:
    """Главная функция адаптера. mode: None (авто) | 'compact' | 'detailed'."""
    if not isinstance(raw, dict):
        raise ValueError("offer must be a dict")
    directions = [
        d for d in (_direction(r, i) for i, r in enumerate(raw.get("directions") or []))
        if d is not None
    ]
    if not directions:
        raise ValueError("offer has no directions with segments")
    if mode not in ("compact", "detailed"):
        mode = choose_mode(raw)

    all_segments = [s for d in directions for s in d.segments]

    # тип маршрута
    declared = _s(raw.get("trip_type"))
    if declared in ("one_way", "round_trip"):
        trip_type = declared
    else:
        trip_type = "one_way" if len(directions) == 1 else "round_trip" if len(directions) == 2 else "multi"
    trip_label = {"one_way": "В одну сторону", "round_trip": "Туда и обратно",
                  "multi": "Несколько перелётов"}[trip_type]

    # цена
    price_raw = raw.get("price") if isinstance(raw.get("price"), dict) else {}
    price = fmt_price(price_raw.get("amount"))
    code = _s(price_raw.get("currency")).upper()
    currency = CURRENCIES.get(code, code) if price != UNKNOWN else ""

    pax_total, pax_comp = _pax(raw.get("passengers"))
    scope = "Итого за весь маршрут" + (" и всех пассажиров" if pax_total not in (UNKNOWN, "1 пассажир") else "")

    # класс обслуживания: не обобщаем
    cabin = _merge([Cond("yes" if s.cabin != UNKNOWN else "unknown", s.cabin) for s in all_segments])

    fields = {
        "carry_on": _merge([s.carry_on for s in all_segments]),
        "baggage": _merge([s.baggage for s in all_segments]),
        "refund": _merge([s.refund for s in all_segments]),
        "exchange": _merge([s.exchange for s in all_segments]),
    }

    # строки «по сегментам»: только поля, которые различаются
    labels = {"cabin": "Класс", "carry_on": "Ручная кладь", "baggage": "Багаж",
              "refund": "Возврат", "exchange": "Обмен"}
    differing = [k for k, c in {"cabin": cabin, **fields}.items() if c.state == "mixed"]
    rows: list[SegmentRow] = []
    if differing:
        for d in directions:
            for s in d.segments:
                items = []
                for k in differing:
                    c = Cond("unknown", s.cabin) if k == "cabin" and s.cabin == UNKNOWN else \
                        Cond("yes", s.cabin) if k == "cabin" else getattr(s, k)
                    items.append((labels[k], c))
                rows.append(SegmentRow(title=f"{d.label} · {s.route_codes} · {s.flight}", items=items))

    # пометка о цене
    note = "Цена на момент поиска"
    checked = _parse_local(raw.get("price_checked_at"))
    if checked:
        note += f" · {checked.day} {MONTHS[checked.month - 1]}, {checked:%H:%M}"

    return CardView(
        offer_id=_s(raw.get("id")),
        mode=mode,
        price=price,
        currency=currency,
        trip_label=trip_label,
        trip_type=trip_type,
        price_scope=scope,
        pax_total=pax_total,
        pax_composition=pax_comp,
        cabin=cabin,
        directions=directions,
        carry_on=fields["carry_on"],
        baggage=fields["baggage"],
        refund=fields["refund"],
        exchange=fields["exchange"],
        segment_rows=rows,
        price_note=note,
        segment_count=len(all_segments),
    )
