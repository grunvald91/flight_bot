"""Dispatch provider requests without changing booking or Telegram state."""
import asyncio
from datetime import date, timedelta
from dataclasses import replace
from bot.services.price_calendar import daily_fares

from bot.services.unified_search import MODES, SearchContext, provider_for


def ticket_context(owner_id, chat_id, mode, origin, destination, day, party=None):
    counts = party if party is not None else {"adults": 1, "children": 0, "infants": 0}
    return SearchContext(
        owner_id, chat_id, "tickets", MODES[mode], origin, destination,
        departure_day=date.fromisoformat(day) if day else None,
        adults=counts["adults"], children=counts["children"], infants=counts["infants"],
    )


async def live_tickets(ctx, tutu, *, page=1, page_size=10, sort="price_asc", return_date=None):
    if ctx.intent != "tickets" or provider_for(ctx) != "tutu":
        raise ValueError("Live ticket search requires transport, city and date")
    route = (ctx.origin, ctx.destination, ctx.departure_day.isoformat())
    if return_date and (ctx.mode!="plane" or date.fromisoformat(return_date)<ctx.departure_day):
        raise ValueError("Invalid return date")
    if ctx.mode == "plane":
        return await tutu.search_avia_all(*route, adults=ctx.adults,
                                          children=ctx.children, infants=ctx.infants,
                                          **({"return_date":return_date} if return_date else {}))
    kwargs = dict(page=page, page_size=page_size, sort=sort)
    if ctx.mode == "train":
        return await tutu.search_rail(*route, passengers=ctx.adults, **kwargs)
    if ctx.mode == "bus":
        return await tutu.search_bus(*route, adults=ctx.adults, children=ctx.children, **kwargs)
    if ctx.mode == "suburban":
        return await tutu.search_etrain(*route, **kwargs)
    raise ValueError("Unknown transport")


async def indicative_flights(ctx, aviasales, *, allow_dated=False):
    """Explicit comparison or fallback may use cached fares for a dated search."""
    if ctx.intent != "tickets" or ctx.mode != "plane" or ctx.party != (1, 0, 0):
        raise ValueError("Only single-adult flight estimates are supported")
    if ctx.destination_kind != "city" or not ctx.destination:
        raise ValueError("Concrete route required")
    if ctx.departure_day is None:
        if provider_for(ctx) != "aviasales":
            raise ValueError("Unexpected provider")
        rows = await aviasales.search_all_options(origin=ctx.origin, destination=ctx.destination, depart_date=None)
        return rows, []
    if not allow_dated:
        raise ValueError("Dated estimates require explicit comparison or fallback")
    origin, destination, day = ctx.origin, ctx.destination, ctx.departure_day.isoformat()
    direct, all_rows, adjacent = await asyncio.gather(
        aviasales.search_direct_on_date(origin, destination, day),
        aviasales.search_prices_for_dates(origin=origin, destination=destination, depart_date=day, direct=False, limit=50),
        aviasales.get_nearby_cheapest(origin, destination, day, days=1),
        return_exceptions=True,
    )
    if isinstance(direct, Exception) and isinstance(all_rows, Exception):
        raise RuntimeError("Both primary fare searches failed")
    return ((direct if isinstance(direct, list) else []) +
            (all_rows if isinstance(all_rows, list) else []),
            adjacent if isinstance(adjacent, list) else [])


async def compare_transport(ctx, tutu):
    if ctx.intent != "compare" or provider_for(ctx) != "tutu":
        raise ValueError("Comparison requires route and date")
    if ctx.party != (1, 0, 0):
        raise ValueError("Group comparison not supported yet")
    route = (ctx.origin, ctx.destination, ctx.departure_day.isoformat())
    # Both optimizations are needed for existing comparison summaries.
    return await asyncio.gather(
        tutu.search_multitransport(*route, optimize_for="price"),
        tutu.search_multitransport(*route, optimize_for="time"),
        return_exceptions=True,
    )


async def nearby_flight_prices(ctx, aviasales, *, today=None, timeout=5.0):
    """Two adjacent days only, indicative single-adult minima including connections."""
    if ctx.intent != "tickets" or ctx.mode != "plane" or ctx.party != (1, 0, 0) or not ctx.departure_day:
        return []
    if provider_for(replace(ctx, intent="nearby")) != "aviasales":
        return []
    today = today or date.today()
    days = [ctx.departure_day + timedelta(days=n) for n in (-1, 1)]
    days = [day for day in days if day >= today]

    async def one(day):
        try:
            rows = await asyncio.wait_for(aviasales.search_prices_for_dates(
                origin=ctx.origin, destination=ctx.destination, depart_date=day.isoformat(),
                direct=False, limit=50), timeout=timeout)
            valid = []
            for row in rows:
                if not isinstance(row, dict) or row.get("origin") not in (None, "", ctx.origin) or row.get("destination") not in (None, "", ctx.destination):
                    continue
                if row.get("return_at") or row.get("return_date") or str(row.get("currency") or "RUB").upper() != "RUB":
                    continue
                valid.append({**row, "destination":ctx.destination,
                              "price":row.get("price", row.get("value")),
                              "departure_at":row.get("departure_at") or row.get("depart_date")})
            prices = daily_fares(valid, day, 1)[day]
            return {"day":day.isoformat(), "price":str(prices[ctx.destination]) if ctx.destination in prices else None}
        except Exception:
            return {"day":day.isoformat(), "price":None}

    return list(await asyncio.gather(*(one(day) for day in days)))
