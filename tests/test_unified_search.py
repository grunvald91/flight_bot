from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
import pytest

from bot.services.unified_search import SearchContext, provider_for, from_aviasales, from_tutu

DAY = date(2027, 1, 10)
NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)

def context(**changes):
    base = SearchContext(123, 123, "tickets", "plane", "AER", "MOW", departure_day=DAY)
    return replace(base, **changes)

@pytest.mark.parametrize("changes,provider", [
    ({}, "tutu"),
    ({"departure_day": None}, "aviasales"),
    ({"intent": "month", "departure_day": None}, "aviasales"),
    ({"intent": "abroad", "destination": None, "destination_kind": "any"}, "aviasales"),
    ({"intent": "month", "destination": "TR", "destination_kind": "country"}, "aviasales"),
    ({"intent": "nearby"}, "aviasales"),
    ({"intent": "compare", "mode": None}, "tutu"),
    ({"mode": "train"}, "tutu"),
    ({"mode": "bus"}, "tutu"),
    ({"mode": "suburban"}, "tutu"),
])
def test_provider_routing(changes, provider):
    assert provider_for(context(**changes)) == provider

def test_group_needs_date():
    with pytest.raises(ValueError):
        provider_for(context(adults=2, departure_day=None))

def test_concrete_city_required():
    with pytest.raises(ValueError):
        provider_for(context(destination="TR", destination_kind="country"))

def test_owner_scope():
    ctx = context()
    assert ctx.belongs_to(123, 123)
    assert not ctx.belongs_to(456, 123)
    assert not ctx.belongs_to(123, 456)

def test_cached_price_keeps_provenance_and_unknown_time():
    offer = from_aviasales({"price": 4999.5, "departure_at": DAY.isoformat()}, context(), 7, fetched_at=NOW)
    assert offer.price.amount == Decimal("4999.5")
    assert offer.price.preliminary and offer.price.scope == "single"
    assert offer.price.fetched_at == NOW
    assert offer.departure is None and offer.transfers is None
    assert offer.source_index == 7

def test_no_single_price_for_group():
    with pytest.raises(ValueError):
        from_aviasales({"price": 1000}, context(adults=2), 0, fetched_at=NOW)

def test_reject_wrong_currency_and_route():
    with pytest.raises(ValueError):
        from_aviasales({"price": 1000, "currency": "USD"}, context(), 0, fetched_at=NOW)
    with pytest.raises(ValueError):
        from_aviasales({"price": 1000, "destination": "LED"}, context(), 0, fetched_at=NOW)

@pytest.mark.parametrize("mode,scope", [("plane","single"), ("bus","single"), ("train","adult_seats"), ("suburban","single")])
def test_all_transport_adapters(mode, scope):
    row = {"price": {"amount": 1999.50, "currency": "RUB"}, "legs": [{"segments": [
        {"from": {"name": "Сочи"}, "to": {"name": "Москва"},
         "departure_at": "2027-01-10T23:00:00+03:00", "arrival_at": "2027-01-11T02:00:00+03:00",
         "voyage_no": "123", "carrier": "Перевозчик"}]}]}
    offer = from_tutu(row, context(mode=mode), 2, fetched_at=NOW)
    assert offer.mode == mode and offer.price.scope == scope
    assert not offer.price.preliminary and offer.transfers == 0
    assert (offer.origin, offer.destination) == ("Сочи", "Москва")
    assert (offer.arrival.date() - offer.departure.date()).days == 1
    assert offer.number == "123"

def test_group_matching():
    row = {"price": {"amount": 2500, "currency": "RUB"}, "checkout_ref": {"passengers_full": 2}}
    assert from_tutu(row, context(adults=2), 0, fetched_at=NOW).price.scope == "party"
    with pytest.raises(ValueError):
        from_tutu(row, context(adults=3), 0, fetched_at=NOW)

def test_unknown_does_not_become_direct_or_free():
    offer = from_tutu({"price":{"amount": "NaN"}}, context(), 0, fetched_at=NOW)
    assert offer.price.amount is None and offer.transfers is None and offer.price.currency is None

def test_bus_group_matching():
    row = {"checkout_ref": {"passengers": 2, "passengers_adult": 1, "passengers_child": 1}}
    assert from_tutu(row, context(mode="bus", children=1), 0, fetched_at=NOW).price.scope == "party"
    with pytest.raises(ValueError):
        from_tutu(row, context(mode="bus", adults=2), 0, fetched_at=NOW)

def test_multileg_does_not_masquerade_as_single_route():
    with pytest.raises(ValueError):
        from_tutu({"legs": [{}, {}]}, context(), 0, fetched_at=NOW)
