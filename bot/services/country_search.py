"""Билеты на ближайший месяц в страну целиком: все её города, ранжирование по цене."""
import asyncio
import logging
from datetime import datetime, timedelta

from bot.services.aviasales_api import aviasales_api, IncompleteMonthResult
from bot.services.city_resolver import city_resolver

logger = logging.getLogger(__name__)

# Одновременных запросов к Aviasales: у страны может быть много городов
CONCURRENCY = 8


def _months(start, days: int) -> list[str]:
    end = start + timedelta(days=days)
    months, cursor = [], start.replace(day=1)
    while cursor < end:
        months.append(cursor.strftime("%Y-%m"))
        cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
    return months


async def country_destinations(origin: str, country_code: str, months: list[str], direct_only: bool, *, strict=False) -> list[str]:
    """Города страны, в которые из `origin` в эти месяцы вообще есть билеты."""
    results = await asyncio.gather(
        *[aviasales_api.search_destinations_in_month(origin, month, direct=direct_only, strict=strict) for month in months],
        return_exceptions=True,
    )
    found: list[str] = []
    incomplete=False
    for month, rows in zip(months, results):
        if isinstance(rows, Exception):
            logger.error("country destinations %s %s failed: %s", origin, month, rows)
            incomplete=True
            rows=rows.rows if isinstance(rows,IncompleteMonthResult) else []
        for row in rows:
            code = str(row.get("destination") or "").upper()
            if (
                code and code != origin and code not in found
                and city_resolver.get_country_code(code) == country_code
            ):
                found.append(code)
    if strict and incomplete:
        raise IncompleteMonthResult("Country discovery incomplete",found)
    return found


async def search_cheapest_to_country(
    origin: str, country_code: str, *, days: int = 30, direct_only: bool = False, start_date=None, strict=False,
) -> list[dict]:
    """Все билеты из `origin` в города страны на ближайшие `days` дней, от дешёвых к дорогим.

    У каждого билета заполнено поле destination, чтобы показать город и собрать ссылку.
    """
    start = start_date or datetime.now().date()
    incomplete=False
    try:
        destinations = await country_destinations(origin, country_code, _months(start, days), direct_only, strict=strict)
    except IncompleteMonthResult as exc:
        incomplete=True
        destinations=exc.rows
    if not destinations:
        if incomplete:
            raise IncompleteMonthResult("Country discovery incomplete",[])
        return []

    semaphore = asyncio.Semaphore(CONCURRENCY)

    async def one(destination: str) -> list[dict]:
        async with semaphore:
            try:
                tickets = await aviasales_api.search_cheapest_in_window(
                    origin, destination, start_date=start, days=days, direct_only=direct_only, strict=strict,
                )
            except Exception as exc:
                logger.exception("country search %s-%s failed", origin, destination)
                if strict:
                    raise IncompleteMonthResult("Country price search incomplete",[
                        {**row,"destination":destination} for row in exc.rows
                        if isinstance(row,dict) and row.get("destination") in (None,"",destination)
                    ] if isinstance(exc,IncompleteMonthResult) else [])
                return []
        return [{**ticket,"destination":destination} for ticket in tickets
                if isinstance(ticket,dict) and ticket.get("destination") in (None,"",destination)]

    groups = await asyncio.gather(*[one(code) for code in destinations],return_exceptions=True)
    incomplete=incomplete or any(isinstance(group,BaseException) for group in groups)
    tickets = [t for group in groups for t in (group if isinstance(group,list) else group.rows if isinstance(group,IncompleteMonthResult) else [])]
    if direct_only:
        tickets = [t for t in tickets if type(t.get("transfers")) is int and t["transfers"] == 0]
    tickets.sort(key=lambda t: (t["price"], t.get("departure_at", ""), t["destination"]))
    if strict and incomplete:
        raise IncompleteMonthResult("Country price search incomplete",tickets)
    return tickets
