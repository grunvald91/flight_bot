"""
Генератор карточки билета (PNG) для бота.
Авиа, поезд, автобус, электричка — один шаблон, подставляются только данные.

Установка:
    pip install playwright jinja2
    playwright install chromium
    # шрифт Inter (есть кириллица и цифры одной ширины):
    #   Ubuntu/Debian: apt install fonts-inter
    #   или скачать с https://rsms.me/inter/ и положить в ~/.fonts

Использование в aiogram / любом async-боте:

    renderer = CardRenderer()
    await renderer.start()                      # один раз при старте бота
    png = await renderer.render(ticket)         # bytes
    await bot.send_photo(chat_id, BufferedInputFile(png, "ticket.png"))
    await renderer.close()                      # при остановке

Кнопки «Купить», «Подробнее», «Следить за ценой» и листалка «5 из 5» —
это inline-клавиатура Telegram под фото, в картинку они не входят.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from jinja2 import Environment

# --------------------------------------------------------------------------
# Типы транспорта: подпись, иконка, акцентный цвет
# --------------------------------------------------------------------------
MODES = {
    "plane":    {"label": "Авиа",      "icon": "plane", "accent": "#7DB7FF"},
    "train":    {"label": "Поезд",     "icon": "train", "accent": "#FFB866"},
    "bus":      {"label": "Автобус",   "icon": "bus",   "accent": "#6FD8A0"},
    "suburban": {"label": "Электричка", "icon": "tram",  "accent": "#B9A2FF"},
}

CURRENCIES = {"RUB": "₽", "USD": "$", "EUR": "€", "KZT": "₸", "BYN": "Br"}

# Иконки (24x24, линия). Для перков используйте имена из этого словаря.
ICONS = {
    "plane": '<path d="M17.8 19.2 16 11l3.5-3.5C21 6 21.5 4 21 3c-1-.5-3 0-4.5 1.5L13 8 4.8 6.2c-.5-.1-.9.1-1.1.5l-.3.5c-.2.5-.1 1 .3 1.3L9 12l-2 3H4l-1 1 3 2 2 3 1-1v-3l3-2 3.5 5.3c.3.4.8.5 1.3.3l.5-.2c.4-.3.6-.7.5-1.2z"/>',
    "train": '<path d="M8 3.1V7a4 4 0 0 0 8 0V3.1"/><path d="m9 15-1-1"/><path d="m15 15 1-1"/><path d="M9 19c-2.8 0-5-2.2-5-5v-4a8 8 0 0 1 16 0v4c0 2.8-2.2 5-5 5Z"/><path d="m8 19-2 3"/><path d="m16 19 2 3"/>',
    "bus": '<path d="M8 6v6"/><path d="M15 6v6"/><path d="M2 12h19.6"/><path d="M18 18h3s.5-1.7.8-2.8c.1-.4.2-.8.2-1.2 0-.4-.1-.8-.2-1.2l-1.4-5C20.1 6.8 19.1 6 18 6H4a2 2 0 0 0-2 2v10h3"/><circle cx="7" cy="18" r="2"/><path d="M9 18h5"/><circle cx="16" cy="18" r="2"/>',
    "tram": '<rect width="16" height="16" x="4" y="3" rx="2"/><path d="M4 11h16"/><path d="M12 3v8"/><path d="m8 19-2 3"/><path d="m18 22-2-3"/><path d="M8 15h.01"/><path d="M16 15h.01"/>',
    "carry": '<rect x="3" y="8" width="18" height="12" rx="2.5"/><path d="M9 8V6a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v2"/><path d="M3 13h18"/>',
    "baggage": '<rect x="5" y="7" width="14" height="13" rx="2.5"/><path d="M9 7V4h6v3"/><path d="M9.5 11v5"/><path d="M14.5 11v5"/>',
    "nobaggage": '<rect x="5" y="7" width="14" height="13" rx="2.5"/><path d="M9 7V4h6v3"/><path d="M3 3l18 18"/>',
    "seat": '<path d="M7 4v9a2 2 0 0 0 2 2h8"/><path d="M5 20h14"/><path d="M17 15v5"/><path d="M7 4h2.5"/>',
    "pin": '<path d="M12 21s7-6.2 7-11.5A7 7 0 0 0 5 9.5C5 14.800 12 21 12 21z"/><circle cx="12" cy="9.5" r="2.5"/>',
    "swap": '<path d="M7 4 3 8l4 4"/><path d="M3 8h14"/><path d="m17 20 4-4-4-4"/><path d="M21 16H7"/>',
    "dot": '<circle cx="12" cy="12" r="3"/>',
}

# --------------------------------------------------------------------------
# HTML-шаблон
# --------------------------------------------------------------------------
TEMPLATE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<style>
  :root {
    --outer: #0B1320;
    --card-top: #1D2D45;
    --card-bot: #142238;
    --text: #F3F6FB;
    --muted: #8FA2BC;
    --line: rgba(143,162,188,.28);
    --good: #6FD8A0;
    --warn: #FFB866;
    --accent: {{ accent }};
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: var(--outer); width: 600px; }
  .frame { background: var(--outer); padding: 16px; font-family: "Inter", "Roboto", "Noto Sans", "DejaVu Sans", sans-serif; color: var(--text); font-feature-settings: "tnum" 1, "cv11" 1; }

  .card { position: relative; border-radius: 30px; overflow: hidden;
          background: linear-gradient(165deg, var(--card-top), var(--card-bot)); }
  .card::before { /* мягкий отсвет акцентного цвета */
    content: ""; position: absolute; top: -140px; right: -120px; width: 360px; height: 360px;
    background: radial-gradient(closest-side, var(--accent), transparent); opacity: .13; pointer-events: none; }

  .top, .bottom { position: relative; padding: 30px 32px; }
  .top { padding-bottom: 28px; }
  .bottom { padding-top: 26px; }

  /* --- шапка: цена + перевозчик --- */
  .head { display: flex; justify-content: space-between; align-items: flex-start; }
  .price { font-size: 54px; font-weight: 750; letter-spacing: -.02em; line-height: 1; white-space: nowrap; }
  .price small { font-size: .78em; font-weight: 650; margin-left: 4px; color: var(--muted); }
  .carrier { text-align: right; padding-top: 4px; }
  .carrier b { display: block; font-size: 19px; font-weight: 600; }
  .carrier span { display: block; margin-top: 4px; font-size: 17px; color: var(--muted); }

  .meta { display: flex; justify-content: space-between; align-items: center; margin-top: 22px; }
  .date { font-size: 19px; color: var(--muted); }
  .chip { display: inline-flex; align-items: center; gap: 7px; padding: 6px 13px 6px 10px; border-radius: 999px;
          font-size: 16px; font-weight: 600; color: var(--accent); background: color-mix(in srgb, var(--accent) 14%, transparent); }
  .chip svg { width: 19px; height: 19px; }

  /* --- маршрут --- */
  .route { display: grid; grid-template-columns: 1fr auto 1fr; align-items: start; margin-top: 30px; column-gap: 12px; }
  .point .time { font-size: 56px; font-weight: 750; letter-spacing: -.03em; line-height: 1; white-space: nowrap; }
  .point .city { margin-top: 16px; font-size: 27px; font-weight: 650; line-height: 1.1; }
  .point .place { margin-top: 8px; font-size: 18px; color: var(--muted); line-height: 1.3; text-wrap: balance; }
  .point.to { text-align: right; }
  .time sup { font-size: 17px; font-weight: 700; letter-spacing: 0; color: var(--accent); margin-left: 3px; vertical-align: top; position: relative; top: 4px; }

  .mid { width: 128px; text-align: center; padding-top: 4px; }
  .mid .dur { font-size: 18px; color: var(--muted); }
  .path { display: flex; align-items: center; margin-top: 14px; height: 34px; }
  .path .seg { flex: 1; height: 2px; background: var(--line); border-radius: 2px; }
  .path .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--muted); flex: none; }
  .path .dot.stop { background: var(--card-bot); border: 2px solid var(--warn); width: 12px; height: 12px; }
  .path .veh { flex: none; width: 34px; height: 34px; margin: 0 4px; color: var(--accent); }
  .path .veh svg { width: 100%; height: 100%; }
  .mid .kind { margin-top: 8px; font-size: 18px; font-weight: 600; color: var(--good); }
  .mid .kind.warn { color: var(--warn); }

  .note { display: flex; align-items: center; gap: 8px; margin-top: 22px; font-size: 17px; color: var(--muted); }
  .note svg { width: 18px; height: 18px; flex: none; color: var(--warn); }

  /* --- линия отрыва билета --- */
  .tear { position: relative; height: 0; border-top: 2px dashed var(--line); margin: 0 30px; }
  .tear::before, .tear::after { content: ""; position: absolute; top: -17px; width: 32px; height: 32px; border-radius: 50%; background: var(--outer); }
  .tear::before { left: -46px; }
  .tear::after { right: -46px; }

  /* --- условия --- */
  .perks { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 12px 20px; }
  .perk { display: inline-flex; align-items: center; gap: 10px; font-size: 20px; font-weight: 500; }
  .perk svg { width: 24px; height: 24px; flex: none; color: var(--muted); }
  .perk.muted { color: var(--muted); font-weight: 400; }
  .fare { margin-top: 16px; font-size: 18px; color: var(--muted); }
  .badge { display: inline-block; margin-top: 18px; padding: 7px 14px; border-radius: 10px; font-size: 17px; font-weight: 600;
           color: var(--warn); background: color-mix(in srgb, var(--warn) 14%, transparent); }
</style></head>
<body><div class="frame"><div class="card">

  <div class="top">
    <div class="head">
      <div class="price">{{ price }}<small>{{ currency }}</small></div>
      <div class="carrier">
        <b>{{ carrier }}</b>
        {% if number %}<span>{{ number }}</span>{% endif %}
      </div>
    </div>

    <div class="meta">
      <div class="date">{{ date }}</div>
      <div class="chip"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">{{ mode_icon|safe }}</svg>{{ mode_label }}</div>
    </div>

    <div class="route">
      <div class="point from">
        <div class="time">{{ dep_time }}</div>
        <div class="city">{{ dep_city }}</div>
        {% if dep_place %}<div class="place">{{ dep_place }}</div>{% endif %}
      </div>

      <div class="mid">
        <div class="dur">{{ duration }}</div>
        <div class="path">
          <i class="dot"></i><span class="seg"></span>
          {% if transfers == 0 %}
            <span class="veh"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" {% if mode == 'plane' %}style="transform: rotate(45deg)"{% endif %}>{{ mode_icon|safe }}</svg></span><span class="seg"></span>
          {% else %}
            {% for _ in range(transfers or 0) %}<i class="dot stop"></i><span class="seg"></span>{% endfor %}
          {% endif %}
          <i class="dot"></i>
        </div>
        <div class="kind {{ 'warn' if transfers is none or transfers else '' }}">{{ transfers_label }}</div>
      </div>

      <div class="point to">
        <div class="time">{{ arr_time }}{% if arr_offset %}<sup>{{ arr_offset }}</sup>{% endif %}</div>
        <div class="city">{{ arr_city }}</div>
        {% if arr_place %}<div class="place">{{ arr_place }}</div>{% endif %}
      </div>
    </div>

    {% if transfer_note %}
    <div class="note"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">{{ icons['swap']|safe }}</svg><span>{{ transfer_note }}</span></div>
    {% endif %}
  </div>

  <div class="tear"></div>

  <div class="bottom">
    {% if perks %}
    <div class="perks">
      {% for p in perks %}
      <div class="perk {{ 'muted' if p.muted else '' }}">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">{{ icons[p.icon or 'dot']|safe }}</svg>{{ p.text }}
      </div>
      {% endfor %}
    </div>
    {% endif %}
    {% if fare %}<div class="fare">{{ fare }}</div>{% endif %}
    {% if badge %}<div class="badge">{{ badge }}</div>{% endif %}
  </div>

</div></div></body></html>
"""

# autoescape включён: любые строки из внешних источников (названия, города) экранируются
_env = Environment(autoescape=True)
_template = _env.from_string(TEMPLATE)


# --------------------------------------------------------------------------
# Подготовка данных
# --------------------------------------------------------------------------
def _plural(n: int, one: str, few: str, many: str) -> str:
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return one
    if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        return few
    return many


def _fmt_price(value) -> str:
    return f"{int(round(float(value))):,}".replace(",", "\u00a0")  # неразрывный пробел


def build_html(t: dict) -> str:
    mode = t.get("mode", "plane")
    m = MODES[mode]
    raw_transfers = t.get("transfers")
    transfers = raw_transfers if type(raw_transfers) is int and 0 <= raw_transfers <= 20 else None
    transfers_label = (
        "Не указано" if transfers is None else "Прямой" if transfers == 0
        else f"{transfers} {_plural(transfers, 'пересадка', 'пересадки', 'пересадок')}"
    )
    return _template.render(
        mode=mode,
        mode_label=m["label"],
        mode_icon=ICONS[m["icon"]],
        accent=m["accent"],
        icons=ICONS,
        price=_fmt_price(t["price"]),
        currency=CURRENCIES.get(t.get("currency", "RUB"), t.get("currency", "")),
        carrier=t["carrier"],
        number=t.get("number", ""),
        date=t["date"],
        dep_time=t["dep_time"], dep_city=t["dep_city"], dep_place=t.get("dep_place", ""),
        arr_time=t["arr_time"], arr_city=t["arr_city"], arr_place=t.get("arr_place", ""),
        arr_offset=t.get("arr_offset", ""),          # например "+1" если прилёт на следующий день
        duration=t["duration"],
        transfers=transfers,
        transfers_label=transfers_label,
        transfer_note=t.get("transfer_note", ""),    # например "Казань · 2 ч 10 мин"
        perks=[
            {"icon": p.get("icon"), "text": p["text"], "muted": p.get("muted", False)}
            for p in t.get("perks", [])
        ],
        fare=t.get("fare", ""),
        badge=t.get("badge", ""),
    )


# --------------------------------------------------------------------------
# Рендер в PNG
# --------------------------------------------------------------------------
class CardRenderer:
    """Держит один браузер открытым — рендер занимает ~100–200 мс."""

    def __init__(self, scale: float = 2.0):
        self.scale = scale
        self._pw = None
        self._browser = None

    async def start(self):
        from playwright.async_api import async_playwright
        managed = Path(__file__).resolve().parents[2] / ".render-runtime" / "browsers"
        if managed.is_dir():
            os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(managed))
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(args=["--no-sandbox"])

    async def close(self):
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()

    async def render(self, ticket: dict) -> bytes:
        return await self.render_html(build_html(ticket))

    async def render_html(self, html: str) -> bytes:
        page = await self._browser.new_page(
            viewport={"width": 600, "height": 900}, device_scale_factor=self.scale
        )
        try:
            await page.route("**/*", lambda route: route.abort())
            await page.set_content(html, wait_until="load")
            await page.evaluate("document.fonts.ready")
            return await (await page.query_selector(".frame")).screenshot(type="png")
        finally:
            await page.close()


# --------------------------------------------------------------------------
# Примеры данных (запуск: python ticket_card.py)
# --------------------------------------------------------------------------
EXAMPLES = {
    "plane": {
        "mode": "plane", "price": 5992, "carrier": "Аэрофлот", "number": "SU-1127",
        "date": "3 декабря, четверг",
        "dep_time": "19:30", "dep_city": "Сочи", "dep_place": "AER",
        "arr_time": "23:15", "arr_city": "Москва", "arr_place": "SVO · терминал B",
        "duration": "3 ч 45 мин", "transfers": 0,
        "perks": [
            {"icon": "carry", "text": "Ручная кладь 10 кг"},
            {"icon": "nobaggage", "text": "Без багажа", "muted": True},
        ],
        "fare": "Эконом · 1 пассажир · невозвратный",
    },
    "train": {
        "mode": "train", "price": 4180, "carrier": "РЖД", "number": "Поезд 752А «Сапсан»",
        "date": "5 декабря, суббота",
        "dep_time": "07:30", "dep_city": "Москва", "dep_place": "Ленинградский вокзал",
        "arr_time": "11:25", "arr_city": "Санкт-Петербург", "arr_place": "Московский вокзал",
        "duration": "3 ч 55 мин", "transfers": 0,
        "perks": [
            {"icon": "seat", "text": "Вагон 5 · место 12"},
            {"icon": "baggage", "text": "Багаж по нормам РЖД", "muted": True},
        ],
        "fare": "Эконом · 1 пассажир · возвратный",
        "badge": "Осталось 4 места по этой цене",
    },
    "bus": {
        "mode": "bus", "price": 1350, "carrier": "Автовокзал Сочи", "number": "Рейс 508",
        "date": "4 декабря, пятница",
        "dep_time": "22:10", "dep_city": "Сочи", "dep_place": "Центральный автовокзал",
        "arr_time": "06:40", "arr_offset": "+1", "arr_city": "Краснодар", "arr_place": "Краснодар-1",
        "duration": "8 ч 30 мин", "transfers": 1,
        "transfer_note": "Пересадка в Туапсе · 40 мин",
        "perks": [
            {"icon": "baggage", "text": "Багаж включён"},
            {"icon": "seat", "text": "Место при посадке", "muted": True},
        ],
        "fare": "Стандарт · 1 пассажир · возвратный",
    },
    "suburban": {
        "mode": "suburban", "price": 412, "carrier": "Центральная ППК", "number": "Электричка 6811",
        "date": "3 декабря, четверг",
        "dep_time": "18:42", "dep_city": "Москва", "dep_place": "Курский вокзал",
        "arr_time": "20:05", "arr_city": "Серпухов", "arr_place": "Серпухов",
        "duration": "1 ч 23 мин", "transfers": 0,
        "perks": [
            {"icon": "pin", "text": "Остановок: 14"},
            {"icon": "seat", "text": "Без места", "muted": True},
        ],
        "fare": "Полный · 1 пассажир",
    },
}


async def _demo():
    r = CardRenderer()
    await r.start()
    for name, data in EXAMPLES.items():
        with open(f"card_{name}.png", "wb") as f:
            f.write(await r.render(data))
        print("saved", f"card_{name}.png")
    await r.close()


if __name__ == "__main__":
    asyncio.run(_demo())
