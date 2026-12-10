"""Family bus search and handoff: no passenger registration or live booking."""
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.handlers import travel
from bot.services.ground_booking import bus_party_ref, ground_ref, refresh_family_bus

DAY=(date.today()+timedelta(days=30)).isoformat()
DEP=DAY+"T10:00:00+03:00"
ARR=DAY+"T12:00:00+03:00"


def offer(hash="old", price=2400, children=1, stop=11):
    ref={"transport":"bus","offer_hash":hash,"departure_id":1,"arrival_id":2,
         "departure_at":DEP,"passengers":1+children,"passengers_adult":1,
         "passengers_child":children,"departure_stop_id":stop,"arrival_stop_id":22}
    seg={"from":"A","to":"B","carrier":"TEST","voyage_no":"TEST-1",
         "departure_at":DEP,"arrival_at":ARR,"from_geo_point_id":stop,"to_geo_point_id":22}
    return {"transport":"bus","checkout_ref":ref,"price":{"amount":price,"currency":"RUB"},
            "departure_at":DEP,"arrival_at":ARR,"legs":[{"segments":[seg]}],
            "search_results_url":"https://bus.tutu.ru/synthetic-search"}


def meta():
    return {"origin":"A","destination":"B","departure_date":DAY,"mode":"bus",
            "party":{"adults":1,"children":1,"infants":0}}


def callback():
    return SimpleNamespace(from_user=SimpleNamespace(id=7),
        message=SimpleNamespace(chat=SimpleNamespace(type="private",id=7),
                                answer=AsyncMock(),message_id=1))


def api(rows, **extra):
    return SimpleNamespace(search_bus=AsyncMock(return_value={
        "offers":rows,"meta":{"has_more":False,"total_matched_exact":True,**extra}}))


def test_family_party_is_valid_for_search_not_for_registration():
    ref=offer()["checkout_ref"]
    assert bus_party_ref(ref,meta()["party"])==(2,1,1)
    with pytest.raises(ValueError,match="Adult bus"):
        ground_ref("bus",ref)


@pytest.mark.parametrize("changes",[
    {"passengers":3},{"passengers_child":True},{"passengers_adult":0},
    {"passengers_child":-1},{"passengers":9,"passengers_child":8},
])
def test_mismatched_family_counts_rejected(changes):
    ref=offer()["checkout_ref"]
    ref.update(changes)
    with pytest.raises(ValueError):
        bus_party_ref(ref,meta()["party"])


@pytest.mark.asyncio
async def test_family_handoff_refreshes_same_bus_party_and_price():
    fresh=offer(hash="new")
    client=api([fresh,offer(hash="wrong-stop",stop=12)])
    assert await refresh_family_bus(offer(),meta(),client)==fresh
    client.search_bus.assert_awaited_once_with("A","B",DAY,adults=1,children=1,page=1,page_size=30)


@pytest.mark.asyncio
@pytest.mark.parametrize("rows",[
    [offer(price=2500)],[offer(children=0)],[offer(stop=12)],
    [offer(hash="a"),offer(hash="b")],[],[offer(),offer(price=2500)],
])
async def test_family_handoff_rejects_changed_or_ambiguous_offers(rows):
    with pytest.raises((ValueError,RuntimeError)):
        await refresh_family_bus(offer(),meta(),api(rows))


@pytest.mark.asyncio
async def test_incomplete_family_search_not_accepted():
    with pytest.raises(ValueError):
        await refresh_family_bus(offer(),meta(),api([offer()],total_matched_exact=False))


@pytest.mark.asyncio
async def test_family_handoff_uses_only_fresh_reference(monkeypatch):
    from bot.services import ground_booking, purchase_followup
    cb=callback()
    old,fresh=offer(),offer(hash="fresh")
    fresh["checkout_url"]="https://bus.tutu.ru/stale"
    monkeypatch.setattr(ground_booking,"refresh_family_bus",AsyncMock(return_value=fresh))
    checkout=AsyncMock(return_value={"kind":"deeplink","checkout_url":"https://bus.tutu.ru/synthetic"})
    monkeypatch.setattr(travel.tutu_mcp,"create_checkout_link",checkout)
    followup=AsyncMock()
    monkeypatch.setattr(purchase_followup,"from_callback",followup)
    await travel._ground_site_link(cb,{"meta":meta()},old)
    checkout.assert_awaited_once_with(fresh["checkout_ref"])
    followup.assert_not_awaited()
    text=cb.message.answer.await_args.args[0]
    assert "Взрослых: 1 · детей: 1" in text
    assert "возрастные условия" in text
    assert cb.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url=="https://bus.tutu.ru/synthetic"


@pytest.mark.asyncio
async def test_failed_family_refresh_only_opens_search(monkeypatch):
    from bot.services import ground_booking
    cb=callback()
    monkeypatch.setattr(ground_booking,"refresh_family_bus",AsyncMock(side_effect=ValueError))
    checkout=AsyncMock()
    monkeypatch.setattr(travel.tutu_mcp,"create_checkout_link",checkout)
    await travel._ground_site_link(cb,{"meta":meta()},offer())
    checkout.assert_not_awaited()
    assert "другой рейс не подставляю" in cb.message.answer.await_args_list[0].args[0]
    assert "не оплата" in cb.message.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_family_bus_does_not_open_adult_only_secure_form(monkeypatch):
    from bot.services import passenger_profile_store
    launch=AsyncMock()
    monkeypatch.setattr(passenger_profile_store,"create_web_launch",launch)
    assert not await travel._open_bus_profile(callback(),{"meta":meta()},offer(),"abc","0")
    launch.assert_not_awaited()
