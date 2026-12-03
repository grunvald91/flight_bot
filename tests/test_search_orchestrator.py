from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from bot.services.search_orchestrator import ticket_context, live_tickets, indicative_flights, compare_transport
from bot.services.unified_search import SearchContext

DAY = "2027-01-10"

@pytest.mark.asyncio
@pytest.mark.parametrize("mode,method,kwargs", [
    ("avia", "search_avia_all", {"adults":1,"children":0,"infants":0}),
    ("railway", "search_rail", {"passengers":1,"page":2,"page_size":10,"sort":"price_asc"}),
    ("bus", "search_bus", {"adults":1,"children":0,"page":2,"page_size":10,"sort":"price_asc"}),
    ("etrain", "search_etrain", {"page":2,"page_size":10,"sort":"price_asc"}),
])
async def test_live_dispatch(mode, method, kwargs):
    client = SimpleNamespace(**{name:AsyncMock(return_value={"offers":[]}) for name in
        ("search_avia_all","search_rail","search_bus","search_etrain")})
    ctx = ticket_context(1,1,mode,"AER","MOW",DAY)
    assert await live_tickets(ctx, client, page=2) == {"offers":[]}
    getattr(client,method).assert_awaited_once_with("AER","MOW",DAY,**kwargs)
    assert sum(getattr(client,name).await_count for name in vars(client)) == 1

@pytest.mark.asyncio
async def test_indicative_requires_explicit_dated_fallback():
    client = SimpleNamespace(search_all_options=AsyncMock(return_value=[{"price":100}]),
        search_direct_on_date=AsyncMock(return_value=[]),
        search_prices_for_dates=AsyncMock(return_value=[{"price":200}]),
        get_nearby_cheapest=AsyncMock(return_value=[]))
    dated = ticket_context(1,1,"avia","AER","MOW",DAY)
    with pytest.raises(ValueError):
        await indicative_flights(dated,client)
    assert not any(m.called for m in vars(client).values())
    assert await indicative_flights(dated,client,allow_dated=True) == ([{"price":200}],[])
    undated = ticket_context(1,1,"avia","AER","MOW",None)
    assert await indicative_flights(undated,client) == ([{"price":100}],[])

@pytest.mark.asyncio
async def test_group_not_replaced_by_single_fare():
    client = AsyncMock()
    ctx = ticket_context(1,1,"avia","AER","MOW",DAY,{"adults":2,"children":0,"infants":0})
    with pytest.raises(ValueError):
        await indicative_flights(ctx, client, allow_dated=True)
    assert not client.mock_calls

@pytest.mark.asyncio
async def test_compare_two_optimizations():
    client = SimpleNamespace(search_multitransport=AsyncMock(side_effect=[{"price":1},{"time":2}]))
    ctx = SearchContext(1,1,"compare",None,"AER","MOW",departure_day=date.fromisoformat(DAY))
    assert await compare_transport(ctx,client) == [{"price":1},{"time":2}]
    assert client.search_multitransport.await_count == 2
