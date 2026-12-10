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


@pytest.fixture(autouse=True)
def isolated_rate_limit(monkeypatch):
    """Use real limiter behavior without sharing buckets across tests or parameter sets."""
    from collections import defaultdict, deque
    from bot import passenger_web as web
    monkeypatch.setattr(web,"_rate",defaultdict(deque))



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
async def test_family_bus_opens_secure_form_only_after_exact_refresh(monkeypatch):
    from bot.services import ground_booking, passenger_profile_store
    cb=callback()
    fresh=ground_booking.bus_payload(offer(hash="fresh"),meta())["checkout_ref"]
    refresh=AsyncMock(return_value=fresh)
    monkeypatch.setattr(ground_booking,"refresh_bus",refresh)
    launch=AsyncMock(return_value="opaque-token")
    monkeypatch.setattr(passenger_profile_store,"create_web_launch",launch)
    assert await travel._open_bus_profile(cb,{"meta":meta()},offer(),"abc","0")
    assert launch.await_args.kwargs["payload"]["checkout_ref"]==fresh
    assert launch.await_args.kwargs["payload"]["family_bus"] is True
    assert cb.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].web_app


@pytest.mark.asyncio
async def test_failed_family_profile_refresh_does_not_create_launch(monkeypatch):
    from bot.services import ground_booking, passenger_profile_store
    monkeypatch.setattr(ground_booking,"refresh_bus",AsyncMock(side_effect=ValueError))
    launch=AsyncMock()
    monkeypatch.setattr(passenger_profile_store,"create_web_launch",launch)
    assert await travel._open_bus_profile(callback(),{"meta":meta()},offer(),"abc","0")
    launch.assert_not_awaited()


def family_payload():
    from bot.services.ground_booking import bus_payload
    return bus_payload(offer(),meta())


def profiles():
    from bot import passenger_web as web
    a=web._validated_profile(web.ProfileInput(first_name="ТЕСТ",last_name="ВЗРОСЛЫЙ",birthday="1990-01-01",
        sex="MALE",document_type="RUSSIAN_PASSPORT",document_number="0000000000",
        email="synthetic@example.invalid",phone="+79990001122",storage_consent=True))
    b=web._validated_profile(web.ProfileInput(first_name="ТЕСТ",last_name="РЕБЕНОК",
        birthday=f"{date.today().year-7}-01-01",sex="FEMALE",document_type="BIRTH_CERTIFICATE",
        document_number="II-МЮ-123456",email="synthetic@example.invalid",phone="+79990001122",storage_consent=True))
    return web._pack_profiles({"primary":a,"child":b}),a,b


def test_family_payload_validates_summary_and_duplicate_guard():
    from bot.services.ground_booking import checked_ground_payload,bus_payload
    from bot.services.passenger_profile_store import _checkout_hash
    p=family_payload()
    assert checked_ground_payload(p)["passengers_child"]==1
    m=meta()
    m["party"]={"adults":1,"children":0,"infants":0}
    assert _checkout_hash(p)==_checkout_hash(bus_payload(offer(children=0),m))
    p["offer_summary"]["passengers_child"]=0
    with pytest.raises(ValueError):
        checked_ground_payload(p)


@pytest.mark.parametrize("ids,confirmed", [
    (["primary","child"],False),(["child","primary"],True),
    (["primary","primary"],True),(["primary"],True),
])
def test_family_selection_fails_without_matching_confirmed_slots(ids,confirmed):
    from bot import passenger_web as web
    from fastapi import HTTPException
    collection,_,_=profiles()
    with pytest.raises(HTTPException):
        web._booking_selection(collection,web.BookingPrepare(profile_ids=ids,family_review=True,
            bus_child_fare_confirmed=confirmed,review_full=True,expected_version=1),family_payload())


@pytest.mark.asyncio
async def test_family_checkout_prepare_confirm_sends_exact_categories_and_fresh_offer(monkeypatch):
    from bot import passenger_web as web
    from bot.services.passenger_crypto import ProfileCrypto
    from bot.services import purchase_followup
    from fastapi import HTTPException
    collection,a,b=profiles()
    p=family_payload()
    fresh={**p["checkout_ref"],"offer_hash":"fresh"}
    session={"purpose":"booking","checkout_state":"DRAFT","telegram_id":123,"launch_id":456,"payload":p}
    monkeypatch.setattr(web,"_session",AsyncMock(return_value=session))
    monkeypatch.setattr(web,"_load_profile",AsyncMock(return_value=(collection,1)))
    monkeypatch.setattr(web,"crypto",ProfileCrypto(b"t"*32))
    monkeypatch.setattr(web,"_require_no_previous_attempt",AsyncMock())
    monkeypatch.setattr(web,"_recheck_ground",AsyncMock(return_value=fresh))
    saved={}
    async def prepare(launch,owner,fingerprint,version,token_hash):
        saved.update(fingerprint=fingerprint,version=version,token_hash=token_hash)
        return True
    async def begin(launch,owner,token,fingerprint,version):
        return saved["fingerprint"]==fingerprint and saved["version"]==version and saved["token_hash"]==web.hashlib_sha256(token)
    monkeypatch.setattr(web,"prepare_booking",prepare)
    monkeypatch.setattr(web,"begin_booking_invocation",begin)
    monkeypatch.setattr(web,"finish_booking",AsyncMock())
    monkeypatch.setattr(purchase_followup,"safe_schedule",AsyncMock())
    provider=AsyncMock(return_value={"pay_url":"https://www.tutu.ru/synthetic"})
    monkeypatch.setattr(web.tutu_mcp,"register_checkout_passengers",provider)
    args={"profile_ids":["primary","child"],"family_review":True,"bus_child_fare_confirmed":True}
    result=await web.api_prepare_booking(web.BookingPrepare(**args,review_full=True,expected_version=1),None)
    assert [r["voyager_type"] for r in result["reviews"]]==["ADULT","CHILD"]
    assert result["reviews"][1]["age_on_departure"]<18
    provider.assert_not_awaited()
    confirm={**args,"reviewed_full":True,"confirmed":True,"confirmation_token":result["confirmation_token"]}
    with pytest.raises(HTTPException):
        await web.api_confirm_booking(web.BookingConfirmation(**{**confirm,"bus_child_fare_confirmed":False}),None)
    provider.assert_not_awaited()
    payment=await web.api_confirm_booking(web.BookingConfirmation(**confirm),None)
    assert payment["pay_url"]=="https://www.tutu.ru/synthetic"
    provider.assert_awaited_once_with(passengers=[{**a["passenger"],"voyager_type":"ADULT"},
        {**b["passenger"],"voyager_type":"CHILD"}],customer=a["customer"],bus_offer=fresh)


@pytest.mark.asyncio
async def test_family_registration_refresh_rejects_changed_price():
    from bot.services.ground_booking import refresh_bus
    with pytest.raises(ValueError,match="price changed"):
        await refresh_bus(family_payload(),api([offer(price=2500)]))


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome",["changed_price","unknown","not_sent"])
async def test_family_confirm_failure_does_not_retry_or_schedule(monkeypatch,outcome):
    from bot import passenger_web as web
    from bot.services import purchase_followup
    from bot.services.passenger_crypto import ProfileCrypto
    from bot.services.tutu_mcp import CheckoutNotSent
    from fastapi import HTTPException
    collection,_,_=profiles()
    p=family_payload()
    session={"purpose":"booking","checkout_state":"READY","telegram_id":123,"launch_id":456,"payload":p}
    monkeypatch.setattr(web,"_load_profile",AsyncMock(return_value=(collection,1)))
    monkeypatch.setattr(web,"crypto",ProfileCrypto(b"t"*32))
    monkeypatch.setattr(web,"_require_no_previous_attempt",AsyncMock())
    recheck=AsyncMock(return_value=p["checkout_ref"])
    if outcome=="changed_price":
        recheck.side_effect=HTTPException(409,"Цена изменилась")
    monkeypatch.setattr(web,"_recheck_ground",recheck)
    begin=AsyncMock(return_value=True)
    monkeypatch.setattr(web,"begin_booking_invocation",begin)
    async def finish(launch,state,*args):
        session["checkout_state"]=state
    finished=AsyncMock(side_effect=finish)
    monkeypatch.setattr(web,"finish_booking",finished)
    provider=AsyncMock(side_effect=CheckoutNotSent("synthetic") if outcome=="not_sent" else RuntimeError("synthetic"))
    monkeypatch.setattr(web.tutu_mcp,"register_checkout_passengers",provider)
    followup=AsyncMock()
    monkeypatch.setattr(purchase_followup,"safe_schedule",followup)
    data=web.BookingConfirmation(profile_ids=["primary","child"],family_review=True,
        bus_child_fare_confirmed=True,reviewed_full=True,confirmed=True,confirmation_token="synthetic")
    with pytest.raises(HTTPException) as e:
        await web._confirm_saved_booking(data,session)
    followup.assert_not_awaited()
    if outcome=="changed_price":
        assert e.value.status_code==409
        begin.assert_not_awaited()
        provider.assert_not_awaited()
        finished.assert_not_awaited()
    else:
        assert e.value.status_code==(503 if outcome=="not_sent" else 502)
        provider.assert_awaited_once()
        finished.assert_awaited_once_with(456,"FAILED_DEFINITE" if outcome=="not_sent" else "UNKNOWN")
        with pytest.raises(HTTPException) as repeat:
            await web._confirm_saved_booking(data,session)
        assert repeat.value.status_code==409
        provider.assert_awaited_once()


@pytest.mark.asyncio
async def test_family_site_alternative_refreshes_and_rejects_split_link(monkeypatch):
    from bot import passenger_web as web
    from bot.services import purchase_followup
    from fastapi import HTTPException
    p=family_payload()
    fresh={**p["checkout_ref"],"offer_hash":"fresh"}
    session={"purpose":"booking","checkout_state":"READY","telegram_id":123,"launch_id":456,"payload":p}
    monkeypatch.setattr(web,"_session",AsyncMock(return_value=session))
    monkeypatch.setattr(web,"_require_no_previous_attempt",AsyncMock())
    monkeypatch.setattr(web,"_recheck_ground",AsyncMock(return_value=fresh))
    followup=AsyncMock()
    monkeypatch.setattr(purchase_followup,"safe_schedule",followup)
    link=AsyncMock(return_value={"kind":"deeplink_parts","checkout_parts":[
        {"checkout_url":"https://www.tutu.ru/synthetic-1"},{"checkout_url":"https://www.tutu.ru/synthetic-2"}]})
    monkeypatch.setattr(web.tutu_mcp,"create_checkout_link",link)
    with pytest.raises(HTTPException):
        await web.api_booking_site_link(None)
    link.assert_awaited_once_with({"transport":"bus",**fresh})
    followup.assert_not_awaited()
    link.return_value={"kind":"deeplink","checkout_url":"https://www.tutu.ru/synthetic",
        "search_results_url":"https://www.tutu.ru/synthetic"}
    result=await web.api_booking_site_link(None)
    assert result["search_redirect"] is True
    followup.assert_not_awaited()


def test_family_real_rate_limiter_still_rejects_excess_requests():
    from bot import passenger_web as web
    from fastapi import HTTPException
    for _ in range(4):
        web._rate_limit("confirm-user:123",4)
    with pytest.raises(HTTPException) as exc:
        web._rate_limit("confirm-user:123",4)
    assert exc.value.status_code==429
    web._rate_limit("confirm-user:124",4)
