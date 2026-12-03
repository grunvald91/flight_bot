"""Daily minimum indicative fares from one saved search snapshot."""
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import re


def daily_fares(rows, start: date, days: int, *, direct_only=False):
    """Return {date: {destination: cheapest Decimal}}; missing is not sold out."""
    if type(days) is not int or not 1 <= days <= 31:
        raise ValueError("Invalid calendar window")
    result = {start + timedelta(days=i): {} for i in range(days)}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if direct_only and (type(row.get("transfers")) is not int or row["transfers"] != 0):
            continue
        dest = row.get("destination")
        if not isinstance(dest, str) or not re.fullmatch(r"[A-Z]{3}", dest):
            continue
        if row.get("return_at") or row.get("return_date") or str(row.get("currency") or "RUB").upper() != "RUB":
            continue
        raw = row.get("departure_at")
        if not isinstance(raw, str):
            continue
        try:
            day = date.fromisoformat(raw[:10])
            if isinstance(row.get("price"), bool):
                continue
            price = Decimal(str(row.get("price")))
        except (ValueError, TypeError, InvalidOperation):
            continue
        if day not in result or not price.is_finite() or not 0 < price <= 10_000_000:
            continue
        existing = result[day].get(dest)
        if existing is None or price < existing:
            result[day][dest] = price
    return result


def ranked_days(fares):
    """Cheapest known dates first; no artificial zero prices for missing days."""
    return sorted((day for day, cities in fares.items() if cities),
                  key=lambda day: (min(fares[day].values()), day))
