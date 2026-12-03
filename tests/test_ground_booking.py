"""Offline ground checkout: no real passenger data or provider mutation."""
from datetime import date,timedelta
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from bot import passenger_web as web
from bot.services.ground_booking import bus_payload,rail_payload,checked_ground_payload
from bot.services.passenger_profile_store import _checkout_hash
from bot.services.passenger_crypto import ProfileCrypto
from bot.services.tutu_mcp import TutuMCPClient,CheckoutNotSent

DAY=(date.today()+timedelta(days=30)).isoformat()
DEP=DAY+"T10:00:00+03:00"
ARR=DAY+"T12:00:00+03:00"

def payload(mode):
    if mode=="bus":
        ref={"offer_hash":"synthetic","departure_id":1,"arrival_id":2,"departure_at":DEP,"passengers":1,"passengers_adult":1,"passengers_child":0}
        item={"checkout_ref":ref,"price":{"amount":1000,"currency":"RUB"},"legs":[{"segments":[{"from":"A","to":"B","carrier":"TEST","voyage_no":"TEST-1","departure_at":DEP,"arrival_at":ARR}]}]}
        return bus_payload(item,{"party":{"adults":1,"children":0,"infants":0}})
    ref={"offer_hash":"synthetic","segment_hash":"synthetic","train_number":"TEST","departure_at":DEP,"departure_geo_point_id":1,"arrival_geo_point_id":2,"departure_station_code":"1","arrival_station_code":"2"}
    details={**ref,"arrival_at":ARR}
    return rail_payload({"count":1,"checkout":ref,"details":details,"car":{"car_number":"5"},"selected":["12"],"fare":"REFUNDABLE","confirmed_price":"1000","origin":"A","destination":"B"})

@pytest.mark.parametrize("mode",["rail","bus"])
def test_ground_summary_and_duplicate_guard(mode):
    p=payload(mode)
    ref=checked_ground_payload(p)
    assert p["offer_summary"]["price_preliminary"] is True
    assert ref["departure_at"]==DEP
    first=_checkout_hash(p)
    if mode=="rail":
        p["checkout_ref"]["seat_numbers"]=["13"]
        p["offer_summary"]["seat_numbers"]=["13"]
        assert _checkout_hash(p)==first
        p["offer_summary"]["seat_numbers"]=["14"]
        with pytest.raises(ValueError):
            checked_ground_payload(p)
    else:
        p["checkout_ref"]["passengers"]=2
        with pytest.raises(ValueError):
            checked_ground_payload(p)

@pytest.mark.asyncio
async def test_mcp_exactly_one_source():
    c=TutuMCPClient()
    c._call=AsyncMock(return_value={})
    with pytest.raises(CheckoutNotSent):
        await c.register_checkout_passengers(passengers=[],customer={},avia_offer={"a":1},bus_offer={"b":2})
    c._call.assert_not_called()
    await c.register_checkout_passengers(passengers=[],customer={},rail_offer={"a":1})
    c._call.assert_awaited_once_with("register_checkout_passengers",{"passengers":[],"customer":{},"rail_offer":{"a":1}})

@pytest.mark.asyncio
@pytest.mark.parametrize("mode",["rail","bus"])
async def test_prepare_confirm_ground_keeps_document_spelling(monkeypatch,mode):
    profile=web._validated_profile(web.ProfileInput(first_name="ТЕСТ",last_name="ПАССАЖИР",birthday="1990-01-01",
        sex="MALE",document_type="RUSSIAN_PASSPORT",document_number="0000000000",
        email="synthetic@example.invalid",phone="+79990001122",storage_consent=True))
    collection=web._pack_profiles({"primary":profile})
    p=payload(mode)
    session={"purpose":"booking","checkout_state":"DRAFT","telegram_id":123,"launch_id":456,"payload":p}
    monkeypatch.setattr(web,"_session",AsyncMock(return_value=session))
    monkeypatch.setattr(web,"_load_profile",AsyncMock(return_value=(collection,1)))
    monkeypatch.setattr(web,"crypto",ProfileCrypto(b"t"*32))
    monkeypatch.setattr(web,"_rate_limit",lambda *a:None)
    monkeypatch.setattr(web,"_require_no_previous_attempt",AsyncMock())
    monkeypatch.setattr(web,"_recheck_ground",AsyncMock())
    state={}
    async def prepare(launch,owner,fingerprint,version,token_hash):
        state.update(fingerprint=fingerprint,version=version,token_hash=token_hash)
        return True
    async def begin(launch,owner,token,fingerprint,version):
        return state["fingerprint"]==fingerprint and state["version"]==version and state["token_hash"]==web.hashlib_sha256(token)
    monkeypatch.setattr(web,"prepare_booking",prepare)
    monkeypatch.setattr(web,"begin_booking_invocation",begin)
    monkeypatch.setattr(web,"finish_booking",AsyncMock())
    provider=AsyncMock(return_value={"pay_url":"https://www.tutu.ru/synthetic"})
    monkeypatch.setattr(web.tutu_mcp,"register_checkout_passengers",provider)
    result=await web.api_prepare_booking(web.BookingPrepare(profile_id="primary",review_full=True,expected_version=1),None)
    assert result["review"]["first_name"]=="ТЕСТ"
    provider.assert_not_awaited()
    data={"profile_id":"primary","reviewed_full":True,"confirmation_token":result["confirmation_token"]}
    with pytest.raises(HTTPException):
        await web.api_confirm_booking(web.BookingConfirmation(**data,confirmed=False),None)
    provider.assert_not_awaited()
    await web.api_confirm_booking(web.BookingConfirmation(**data,confirmed=True),None)
    provider.assert_awaited_once_with(passengers=[{**profile["passenger"],"voyager_type":"ADULT"}],customer=profile["customer"],**{mode+"_offer":p["checkout_ref"]})


def adult(name, number="0000000000"):
    return web._validated_profile(web.ProfileInput(first_name=name,last_name="ПАССАЖИР",birthday="1990-01-01",
        sex="MALE",document_type="RUSSIAN_PASSPORT",document_number=number,
        email="synthetic@example.invalid",phone="+79990001122",storage_consent=True))


def group_payload(mode):
    p=payload(mode)
    if mode=="rail":
        p["checkout_ref"]["seat_numbers"]=["12","13"]
        p["offer_summary"]["seat_numbers"]=["12","13"]
    else:
        p["checkout_ref"].update(passengers=2,passengers_adult=2)
        p["offer_summary"]["passenger_count"]=2
    p["offer_summary"]["price_amount"]="2000"
    return p


@pytest.mark.parametrize("mode",["rail","bus"])
def test_group_selection_order_and_repeated_person(mode):
    p=group_payload(mode)
    a,b=adult("ПЕРВЫЙ"),adult("ВТОРОЙ","0000000001")
    a["person_id"]="person1"
    b["person_id"]="person2"
    collection=web._pack_profiles({"primary":a,"second":b,"other_doc":dict(a)})
    data=web.BookingPrepare(profile_ids=["second","primary"],review_full=True,expected_version=1)
    ids,profiles,snapshot=web._booking_selection(collection,data,p)
    assert ids==["second","primary"]
    assert [v["first_name"] for v in snapshot["passengers"]]==["ВТОРОЙ","ПЕРВЫЙ"]
    assert snapshot["customer"]["first_name"]=="ВТОРОЙ"
    if mode=="rail":
        assert snapshot["offer"]["seat_numbers"]==["12","13"]
    for invalid in (["primary","primary"],["primary","other_doc"],["primary"],["primary","second","other_doc"]):
        with pytest.raises(HTTPException):
            web._booking_selection(collection,web.BookingPrepare(profile_ids=invalid,review_full=True,expected_version=1),p)


@pytest.mark.asyncio
async def test_group_review_token_cannot_swap_seat_assignments(monkeypatch):
    a,b=adult("ПЕРВЫЙ"),adult("ВТОРОЙ","0000000001")
    collection=web._pack_profiles({"primary":a,"second":b})
    p=group_payload("rail")
    session={"purpose":"booking","checkout_state":"DRAFT","telegram_id":123,"launch_id":456,"payload":p}
    monkeypatch.setattr(web,"_session",AsyncMock(return_value=session))
    monkeypatch.setattr(web,"_load_profile",AsyncMock(return_value=(collection,1)))
    monkeypatch.setattr(web,"crypto",ProfileCrypto(b"t"*32))
    monkeypatch.setattr(web,"_rate_limit",lambda *a:None)
    monkeypatch.setattr(web,"_require_no_previous_attempt",AsyncMock())
    monkeypatch.setattr(web,"_recheck_ground",AsyncMock())
    state={}
    async def prepare(launch,owner,fingerprint,version,token_hash):
        state.update(fingerprint=fingerprint,version=version,token_hash=token_hash)
        return True
    async def begin(launch,owner,token,fingerprint,version):
        return state["fingerprint"]==fingerprint and state["version"]==version and state["token_hash"]==web.hashlib_sha256(token)
    monkeypatch.setattr(web,"prepare_booking",prepare)
    monkeypatch.setattr(web,"begin_booking_invocation",begin)
    monkeypatch.setattr(web,"finish_booking",AsyncMock())
    provider=AsyncMock(return_value={"pay_url":"https://www.tutu.ru/synthetic"})
    monkeypatch.setattr(web.tutu_mcp,"register_checkout_passengers",provider)
    result=await web.api_prepare_booking(web.BookingPrepare(profile_ids=["primary","second"],review_full=True,expected_version=1),None)
    assert [(r["first_name"],r["seat_number"]) for r in result["reviews"]]==[("ПЕРВЫЙ","12"),("ВТОРОЙ","13")]
    args={"reviewed_full":True,"confirmed":True,"confirmation_token":result["confirmation_token"]}
    with pytest.raises(HTTPException):
        await web.api_confirm_booking(web.BookingConfirmation(**args,profile_ids=["second","primary"]),None)
    provider.assert_not_awaited()
    await web.api_confirm_booking(web.BookingConfirmation(**args,profile_ids=["primary","second"]),None)
    provider.assert_awaited_once()
    assert [x["first_name"] for x in provider.await_args.kwargs["passengers"]]==["ПЕРВЫЙ","ВТОРОЙ"]
    assert provider.await_args.kwargs["rail_offer"]["seat_numbers"]==["12","13"]


@pytest.mark.parametrize("mode",["rail","bus"])
def test_group_rejects_duplicate_document_across_unlinked_profiles(mode):
    a,b=adult("ПЕРВЫЙ"),adult("ВТОРОЙ")
    collection=web._pack_profiles({"primary":a,"second":b})
    with pytest.raises(HTTPException,match="Один документ"):
        web._booking_selection(collection,web.BookingPrepare(profile_ids=["primary","second"],review_full=True,expected_version=1),group_payload(mode))


@pytest.mark.parametrize("mode",["rail","bus"])
def test_ground_summary_rejects_arrival_before_departure(mode):
    p=payload(mode)
    p["offer_summary"]["arrival_at"]=DAY+"T09:00:00+03:00"
    with pytest.raises(ValueError):
        checked_ground_payload(p)


def test_rail_summary_must_match_provider_trip():
    p=payload("rail")
    p["offer_summary"]["service"]="OTHER"
    with pytest.raises(ValueError):
        checked_ground_payload(p)
    p=payload("rail")
    p["offer_summary"]["arrival_at"]=DAY+"T13:00:00+03:00"
    with pytest.raises(ValueError):
        checked_ground_payload(p)
    p=payload("rail")
    p["checkout_ref"]["seat_numbers"]=["?"]
    p["offer_summary"]["seat_numbers"]=["?"]
    with pytest.raises(ValueError):
        checked_ground_payload(p)


def sample_bus(hash="old",amount=3400,stop=11):
    ref={"offer_hash":hash,"departure_id":"1447874","arrival_id":"1447624",
         "departure_at":DEP,"passengers":2,"passengers_adult":2,"passengers_child":0,
         "departure_stop_id":stop,"arrival_stop_id":22,"city_from":"Москва","city_to":"Санкт-Петербург"}
    seg={"from":"Автовокзал","to":"Вокзал","carrier":"TEST","voyage_no":None,
         "departure_at":DEP,"arrival_at":ARR,"from_geo_point_id":stop,"to_geo_point_id":22}
    return {"checkout_ref":ref,"price":{"amount":amount,"currency":"RUB"},"legs":[{"segments":[seg]}]}


@pytest.mark.asyncio
async def test_bus_refresh_without_service_number_and_changed_hash():
    from bot.services.ground_booking import refresh_bus
    from types import SimpleNamespace
    p=bus_payload(sample_bus(),{"party":{"adults":2,"children":0,"infants":0}})
    assert p["offer_summary"]["service"]=="Номер не указан"
    fresh=sample_bus("new")
    api=SimpleNamespace(search_bus=AsyncMock(return_value={"offers":[fresh,sample_bus("different",stop=12)],"meta":{"has_more":False}}))
    ref=await refresh_bus(p,api)
    assert ref["offer_hash"]=="new"
    api.search_bus.assert_awaited_once_with("Москва","Санкт-Петербург",DAY,adults=2,children=0,page=1,page_size=30)
    p2=bus_payload(fresh,{"party":{"adults":2,"children":0,"infants":0}})
    assert _checkout_hash(p)==_checkout_hash(p2)


@pytest.mark.asyncio
@pytest.mark.parametrize("offers",[[sample_bus("new",3500)],[sample_bus("other",stop=12)],[sample_bus("a"),sample_bus("b")],[]])
async def test_bus_refresh_rejects_price_change_missing_or_ambiguous_offer(offers):
    from bot.services.ground_booking import refresh_bus
    from types import SimpleNamespace
    p=bus_payload(sample_bus(),{"party":{"adults":2,"children":0,"infants":0}})
    api=SimpleNamespace(search_bus=AsyncMock(return_value={"offers":offers,"meta":{"has_more":False}}))
    with pytest.raises(ValueError):
        await refresh_bus(p,api)


def child_profile():
    return web._validated_profile(web.ProfileInput(first_name="РЕБЕНОК",last_name="ПАССАЖИР",
        birthday=f"{date.today().year-7}-01-01",sex="FEMALE",document_type="BIRTH_CERTIFICATE",
        document_number="II-МЮ-123456",email="synthetic@example.invalid",phone="+79990001122",storage_consent=True))


def family_map(child_amount=300):
    rules=[{"passenger_type":"ADULT","max_age":200,"needs_ticket":True,"chargeable":True},
           {"passenger_type":"CHILD","max_age":10,"needs_ticket":True,"chargeable":True}]
    return {"seatmap_status":"ok","passenger_requirements":rules,
            "cars":[{"car_number":"5","seats":[{"number":"12","gender":"NO_GENDER","group_index":1},
                                             {"number":"13","gender":"NO_GENDER","group_index":1}],
                     "seat_groups":[{"group_index":1,"is_gender":False,"fares":[
                         {"fare_type":"REFUNDABLE","price":{"amount":1000,"currency":"RUB"},
                          "child_price":{"amount":child_amount,"currency":"RUB"}}]}]}]}


@pytest.mark.asyncio
async def test_family_rail_review_price_and_changed_quote(monkeypatch):
    a=adult("ПЕРВЫЙ")
    b=child_profile()
    collection=web._pack_profiles({"primary":a,"child":b})
    p=group_payload("rail")
    session={"purpose":"booking","checkout_state":"DRAFT","telegram_id":123,"launch_id":456,"payload":p}
    monkeypatch.setattr(web,"_session",AsyncMock(return_value=session))
    monkeypatch.setattr(web,"_load_profile",AsyncMock(return_value=(collection,1)))
    monkeypatch.setattr(web,"crypto",ProfileCrypto(b"t"*32))
    monkeypatch.setattr(web,"_rate_limit",lambda *a:None)
    monkeypatch.setattr(web,"_require_no_previous_attempt",AsyncMock())
    seatmap=AsyncMock(return_value=family_map())
    monkeypatch.setattr(web.tutu_mcp,"get_rail_seatmap",seatmap)
    state={}
    async def prepare(launch,owner,fingerprint,version,token_hash):
        state.update(fingerprint=fingerprint,version=version,token_hash=token_hash)
        return True
    async def begin(launch,owner,token,fingerprint,version):
        return state["fingerprint"]==fingerprint and state["version"]==version and state["token_hash"]==web.hashlib_sha256(token)
    monkeypatch.setattr(web,"prepare_booking",prepare)
    monkeypatch.setattr(web,"begin_booking_invocation",begin)
    monkeypatch.setattr(web,"finish_booking",AsyncMock())
    provider=AsyncMock(return_value={"pay_url":"https://www.tutu.ru/synthetic"})
    monkeypatch.setattr(web.tutu_mcp,"register_checkout_passengers",provider)
    args={"profile_ids":["primary","child"],"review_full":True,"expected_version":1}
    with pytest.raises(HTTPException):
        await web.api_prepare_booking(web.BookingPrepare(**args),None)
    review=await web.api_prepare_booking(web.BookingPrepare(**args,family_review=True),None)
    assert review["offer_summary"]["price_amount"]=="1300"
    assert [(r["voyager_type"],r["seat_number"],r["seat_price"]) for r in review["reviews"]]==[
        ("ADULT","12","1000"),("CHILD","13","300")]
    assert review["reviews"][1]["document_type"]=="BIRTH_CERTIFICATE"
    provider.assert_not_awaited()
    confirm=web.BookingConfirmation(confirmed=True,reviewed_full=True,profile_ids=["primary","child"],
                                    family_review=True,confirmation_token=review["confirmation_token"])
    seatmap.return_value=family_map(350)
    with pytest.raises(HTTPException):
        await web.api_confirm_booking(confirm,None)
    provider.assert_not_awaited()
    seatmap.return_value=family_map()
    await web.api_confirm_booking(confirm,None)
    provider.assert_awaited_once()
    assert [v["voyager_type"] for v in provider.await_args.kwargs["passengers"]]==["ADULT","CHILD"]
    assert provider.await_args.kwargs["rail_offer"]["seat_numbers"]==["12","13"]
    assert provider.await_args.kwargs["passengers"][1]["document"]["document_type"]=="BIRTH_CERTIFICATE"


def test_family_requires_adult_first_and_keeps_bus_children_disabled():
    collection=web._pack_profiles({"primary":adult("ПЕРВЫЙ"),"child":child_profile()})
    with pytest.raises(HTTPException):
        web._booking_selection(collection,web.BookingPrepare(profile_ids=["child","primary"],review_full=True,expected_version=1,family_review=True),group_payload("rail"))
    with pytest.raises(HTTPException):
        web._booking_selection(collection,web.BookingPrepare(profile_ids=["primary","child"],review_full=True,expected_version=1,family_review=True),group_payload("bus"))


def infant_profile():
    return web._validated_profile(web.ProfileInput(first_name="МАЛЫШ",last_name="ПАССАЖИР",
        birthday=f"{date.today().year-2}-01-01",sex="FEMALE",document_type="BIRTH_CERTIFICATE",
        document_number="II-МЮ-123457",email="synthetic@example.invalid",phone="+79990001122",storage_consent=True))


@pytest.mark.asyncio
async def test_rail_infant_has_ticket_but_no_seat_and_no_charge(monkeypatch):
    collection=web._pack_profiles({"primary":adult("ПЕРВЫЙ"),"baby":infant_profile()})
    p=payload("rail")
    raw=family_map()
    raw["passenger_requirements"].append({"passenger_type":"BABY","max_age":5,"needs_ticket":True,"chargeable":False})
    monkeypatch.setattr(web.tutu_mcp,"get_rail_seatmap",AsyncMock(return_value=raw))
    args={"profile_ids":["primary","baby"],"review_full":True,"expected_version":1,"family_review":True}
    with pytest.raises(HTTPException):
        web._booking_selection(collection,web.BookingPrepare(**args),p)
    ids,profiles,snapshot=web._booking_selection(collection,web.BookingPrepare(**args,rail_infant=True),p)
    await web._quote_family_rail(snapshot,p)
    assert snapshot["offer"]["seat_numbers"]==["12"]
    assert [v["voyager_type"] for v in snapshot["passengers"]]==["ADULT","INFANT"]
    assert snapshot["summary"]["price_amount"]=="1000"
    assert snapshot["summary"]["seat_prices"]==["1000","0"]
    raw["passenger_requirements"][-1]["max_age"]=1
    with pytest.raises(HTTPException):
        await web._quote_family_rail(snapshot,p)


def test_no_seat_option_is_rail_only():
    collection=web._pack_profiles({"primary":adult("ПЕРВЫЙ"),"baby":infant_profile()})
    with pytest.raises(HTTPException):
        web._booking_selection(collection,web.BookingPrepare(profile_ids=["primary","baby"],review_full=True,
            expected_version=1,family_review=True,rail_infant=True),payload("bus"))


@pytest.mark.asyncio
async def test_infant_full_review_and_final_registration(monkeypatch):
    collection=web._pack_profiles({"primary":adult("ПЕРВЫЙ"),"baby":infant_profile()})
    p=payload("rail")
    raw=family_map()
    raw["passenger_requirements"].append({"passenger_type":"BABY","max_age":5,"needs_ticket":True,"chargeable":False})
    session={"purpose":"booking","checkout_state":"DRAFT","telegram_id":123,"launch_id":456,"payload":p}
    monkeypatch.setattr(web,"_session",AsyncMock(return_value=session))
    monkeypatch.setattr(web,"_load_profile",AsyncMock(return_value=(collection,1)))
    monkeypatch.setattr(web,"crypto",ProfileCrypto(b"t"*32))
    monkeypatch.setattr(web,"_rate_limit",lambda *a:None)
    monkeypatch.setattr(web,"_require_no_previous_attempt",AsyncMock())
    monkeypatch.setattr(web.tutu_mcp,"get_rail_seatmap",AsyncMock(return_value=raw))
    state={}
    async def prepare(launch,owner,fingerprint,version,token_hash):
        state.update(fingerprint=fingerprint,version=version,token_hash=token_hash)
        return True
    async def begin(launch,owner,token,fingerprint,version):
        return state["fingerprint"]==fingerprint and state["version"]==version and state["token_hash"]==web.hashlib_sha256(token)
    monkeypatch.setattr(web,"prepare_booking",prepare)
    monkeypatch.setattr(web,"begin_booking_invocation",begin)
    monkeypatch.setattr(web,"finish_booking",AsyncMock())
    provider=AsyncMock(return_value={"pay_url":"https://www.tutu.ru/synthetic"})
    monkeypatch.setattr(web.tutu_mcp,"register_checkout_passengers",provider)
    common={"profile_ids":["primary","baby"],"family_review":True}
    result=await web.api_prepare_booking(web.BookingPrepare(**common,rail_infant=True,
        review_full=True,expected_version=1),None)
    assert [(r["voyager_type"],r["seat_number"],r["seat_price"]) for r in result["reviews"]]==[
        ("ADULT","12","1000"),("INFANT",None,"0")]
    args={**common,"confirmed":True,"reviewed_full":True,"confirmation_token":result["confirmation_token"]}
    with pytest.raises(HTTPException):
        await web.api_confirm_booking(web.BookingConfirmation(**args),None)
    provider.assert_not_awaited()
    await web.api_confirm_booking(web.BookingConfirmation(**args,rail_infant=True),None)
    provider.assert_awaited_once()
    assert [v["voyager_type"] for v in provider.await_args.kwargs["passengers"]]==["ADULT","INFANT"]
    assert provider.await_args.kwargs["rail_offer"]["seat_numbers"]==["12"]
