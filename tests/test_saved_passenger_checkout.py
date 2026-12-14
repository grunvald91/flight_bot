"""Offline regression: saved profile -> confirmation -> mock provider, no real booking."""
import asyncio
import os
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

os.environ.setdefault("BOT_TOKEN", "123456:test-token")
from bot import passenger_web as web
from bot.services.passenger_crypto import ProfileCrypto


def saved_profile(**overrides):
    data = dict(first_name="TEST", last_name="PASSENGER", birthday="1990-01-01",
                sex="MALE", document_type="FOREIGN_PASSPORT",
                document_number="TEST1234", expires_at="2099-01-01",
                email="synthetic@example.invalid", phone="+79990001122", storage_consent=True)
    if overrides.get("document_type") == "RUSSIAN_PASSPORT":
        data.update(first_name="ТЕСТ", last_name="ПАССАЖИР", middle_name="ТЕСТОВИЧ")
    data.update(overrides)
    return web._validated_profile(web.ProfileInput(**data))


@pytest.mark.parametrize('document_type', ['FOREIGN_PASSPORT', 'RUSSIAN_PASSPORT'])
def test_saved_profile_checkout_without_reentering_data(monkeypatch, document_type):
    profile = saved_profile()
    second = saved_profile(**({"document_type": document_type, "document_number": "0" * 10, "expires_at": None,
                               "first_name": "ВТОРОЙ", "avia_first_name": "VTOROI", "avia_last_name": "PASSAZHIR", "avia_middle_name": "TESTOVICH"} if document_type == "RUSSIAN_PASSPORT" else {"first_name": "SECOND"}))
    collection = web._pack_profiles({"primary": profile, "secondary": second})
    ref = dict(offer_hash="synthetic", departure_geo_city_id=1, arrival_geo_city_id=2,
               departure_at="2090-10-01T10:00:00+03:00")
    summary = dict(from_="A", to="B", price_amount=100, departure_at=ref["departure_at"])
    summary["from"] = summary.pop("from_")
    summary["segments"] = [{"from":"A","to":"B","flight":"TEST1","departure_at":ref["departure_at"]}]
    session = {"purpose":"booking","checkout_state":"DRAFT","telegram_id":123,
               "launch_id":456,"payload":{"checkout_ref":ref,"offer_summary":summary}}
    monkeypatch.setattr(web, "_session", AsyncMock(return_value=session))
    monkeypatch.setattr(web, "_load_profile", AsyncMock(return_value=(collection, 1)))
    monkeypatch.setattr(web, "crypto", ProfileCrypto(b"t"*32))
    monkeypatch.setattr(web, "_rate_limit", lambda *args: None)
    prepared = {}
    async def prepare(launch, owner, fingerprint, version, token_hash):
        prepared.update(fingerprint=fingerprint, version=version, token_hash=token_hash)
        return True
    async def begin(launch, owner, token, fingerprint, version):
        return (prepared["fingerprint"] == fingerprint and prepared["version"] == version
                and prepared["token_hash"] == web.hashlib_sha256(token))
    monkeypatch.setattr(web, "prepare_booking", prepare)
    monkeypatch.setattr(web, "begin_booking_invocation", begin)
    monkeypatch.setattr(web, "finish_booking", AsyncMock())
    provider = AsyncMock(return_value={"pay_url":"https://www.tutu.ru/synthetic"})
    monkeypatch.setattr(web.tutu_mcp, "register_checkout_passengers", provider)
    monkeypatch.setattr(web, "_validate_payment_url", lambda value: value)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                     base_url=web.EXPECTED_ORIGIN,
                                     headers={"Origin":web.EXPECTED_ORIGIN}) as client:
            response = await client.post("/api/booking/prepare", json={"profile_id":"secondary","review_full":True,"expected_version":1})
            assert response.status_code == 200, response.text
            assert response.json()["review"]["document_number"] == second["passenger"]["document"]["number"]
            review = response.json()["review"]
            assert review["document_first_name"] == second["passenger"]["first_name"]
            assert review["first_name"] == ("VTOROI" if document_type == "RUSSIAN_PASSPORT" else "SECOND")
            assert review["customer_first_name"] == review["first_name"]
            if document_type == "RUSSIAN_PASSPORT":
                assert review["middle_name"] == "TESTOVICH"
                assert review["document_middle_name"] == "ТЕСТОВИЧ"
            token = response.json()["confirmation_token"]
            provider.assert_not_awaited()
            payload = {"confirmed":True,"reviewed_full":True,"profile_id":"secondary","confirmation_token":token}
            # Stale profile version must never reach the provider.
            web._load_profile.return_value = (collection, 2)
            response = await client.post("/api/booking/confirm", json=payload)
            assert response.status_code == 409
            provider.assert_not_awaited()
            web._load_profile.return_value = (collection, 1)
            switched = await client.post("/api/booking/confirm", json={**payload,"profile_id":"primary"})
            assert switched.status_code == 409
            provider.assert_not_awaited()
            unreviewed = await client.post("/api/booking/confirm", json={**payload,"reviewed_full":False})
            assert unreviewed.status_code == 422
            provider.assert_not_awaited()
            response = await client.post("/api/booking/confirm", json={**payload,"confirmed":False})
            assert response.status_code == 422
            provider.assert_not_awaited()
            response = await client.post("/api/booking/confirm", json=payload)
            assert response.status_code == 200, response.text
            assert response.json()["ok"] is True
            assert "TEST1234" not in response.text
            expected_passenger = {**second["passenger"], "voyager_type": "ADULT"}
            expected_customer = dict(second["customer"])
            if document_type == "RUSSIAN_PASSPORT":
                assert response.json()["ok"]
                expected_names = {"first_name":"VTOROI","last_name":"PASSAZHIR","middle_name":"TESTOVICH"}
                expected_passenger.update(expected_names)
                expected_customer.update(expected_names)
                assert web._flatten_profile(second)["first_name"] == "ВТОРОЙ"
            provider.assert_awaited_once_with(passengers=[expected_passenger],
                customer=expected_customer, avia_offer=ref)
    asyncio.run(run())


def test_expired_or_unconsented_saved_profile_is_rejected():
    profile = saved_profile()
    profile["passenger"]["document"]["expires_at"] = "2000-01-01"
    with pytest.raises(HTTPException):
        web._validate_saved_profile(profile)
    profile = saved_profile()
    profile["consent"]["storage"] = False
    with pytest.raises(HTTPException):
        web._validate_saved_profile(profile)


def test_legacy_and_multiple_profiles_roundtrip():
    from cryptography.exceptions import InvalidTag
    crypto = ProfileCrypto(b"t" * 32)
    primary = saved_profile()
    other = saved_profile(first_name="SECOND")
    assert web._profiles(primary) == {"primary": primary}
    collection = web._pack_profiles({"primary": primary, "second": other})
    envelope = crypto.encrypt(collection, owner_id=101)
    decoded = crypto.decrypt(envelope, owner_id=101)
    assert web._profiles(decoded) == {"primary": primary, "second": other}
    with pytest.raises(InvalidTag):
        crypto.decrypt(envelope, owner_id=102)
    with pytest.raises(HTTPException) as error:
        web._selected_profile(decoded, "unknown")
    assert error.value.status_code == 404


def test_russian_document_without_expiration():
    profile = saved_profile(document_type="RUSSIAN_PASSPORT",
                            document_number="0" * 10, expires_at=None)
    assert profile["passenger"]["document"]["document_type"] == "RUSSIAN_PASSPORT"
    assert "expires_at" not in profile["passenger"]["document"]
    web._validate_saved_profile(profile)
    with pytest.raises(HTTPException):
        saved_profile(document_type="RUSSIAN_PASSPORT", document_number="INVALID")


def test_profile_collection_crud_and_version_check(monkeypatch):
    primary = saved_profile()
    state = {"collection": primary, "version": 1}
    monkeypatch.setattr(web, "_session", AsyncMock(return_value={"telegram_id": 101, "purpose": "profile", "launch_id": 55}))
    async def load(owner):
        assert owner == 101
        return state["collection"], state["version"]
    crypto = ProfileCrypto(b"t" * 32)
    monkeypatch.setattr(web, "crypto", crypto)
    monkeypatch.setattr(web, "_load_profile", load)
    async def save(owner, envelope, *, expected_version, launch_id):
        assert launch_id == 55
        assert owner == 101
        if expected_version != state["version"]:
            raise ValueError("Version conflict")
        state["collection"] = crypto.decrypt(envelope, owner_id=owner)
        state["version"] += 1
        return state["version"]
    monkeypatch.setattr(web, "save_profile_envelope", save)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                    base_url=web.EXPECTED_ORIGIN,
                                    headers={"Origin": web.EXPECTED_ORIGIN}) as client:
            response = await client.get("/api/context")
            assert response.json()["profiles"][0]["id"] == "primary"
            payload = {**web._flatten_profile(primary), "first_name":"SECOND",
                       "storage_consent":True, "expected_version":1}
            duplicate = await client.post("/api/profile", json=payload)
            assert duplicate.status_code == 409
            payload["document_number"] = "TEST5678"
            added = await client.post("/api/profile", json=payload)
            assert added.status_code == 200
            key = added.json()["id"]
            assert key != "primary"
            assert (await client.post("/api/profile", json=payload)).status_code == 409
            context = (await client.get("/api/context")).json()
            assert len(context["profiles"]) == 2
            assert primary["passenger"]["document"]["number"] not in str(context)
            detail = await client.post("/api/profile/read", json={"profile_id":key})
            assert detail.json()["profile"]["first_name"] == "SECOND"
            update = await client.post("/api/profile", json={**payload,
                "profile_id":key, "first_name":"THIRD", "expected_version":2})
            assert update.status_code == 200
            assert web._profiles(state["collection"])["primary"] == primary
            deleted = await client.post("/api/profile/remove", json={
                "profile_id":key, "expected_version":3})
            assert deleted.status_code == 200
            assert web._profiles(state["collection"]) == {"primary":primary}
    asyncio.run(run())


def test_passport_valid_for_entire_trip():
    profile = saved_profile(expires_at="2099-01-01")
    payload = {"checkout_ref": {"departure_at":"2098-12-30T12:00:00+03:00",
                                 "return_departure_at":"2099-01-02T12:00:00+03:00"}}
    with pytest.raises(HTTPException) as error:
        web._validate_air_passenger(profile, payload)
    assert error.value.status_code == 409
    payload["checkout_ref"].pop("return_departure_at")
    web._validate_air_passenger(profile, payload)
    payload["offer_summary"] = {"segments":[{"departure_at":"2098-12-30",
                                             "arrival_at":"2099-01-01"}]}
    with pytest.raises(HTTPException):
        web._validate_air_passenger(profile, payload)


def test_delete_all_requires_current_version_and_active_launch(monkeypatch):
    monkeypatch.setattr(web, "_session", AsyncMock(return_value={
        "telegram_id":101, "launch_id":55, "purpose":"profile"}))
    monkeypatch.setattr(web, "_rate_limit", lambda *args: None)
    delete = AsyncMock(side_effect=[ValueError("Stale"), True])
    monkeypatch.setattr(web, "delete_passenger_profile", delete)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                     base_url=web.EXPECTED_ORIGIN,
                                     headers={"Origin":web.EXPECTED_ORIGIN}) as client:
            response = await client.request("DELETE", "/api/profile", json={})
            assert response.status_code == 422
            delete.assert_not_awaited()
            response = await client.request("DELETE", "/api/profile", json={"expected_version":1})
            assert response.status_code == 409
            response = await client.request("DELETE", "/api/profile", json={"expected_version":2})
            assert response.status_code == 200
            delete.assert_awaited_with(101, expected_version=2, launch_id=55)
    asyncio.run(run())


@pytest.mark.skipif(not os.getenv("PROFILE_TEST_DATABASE_URL"), reason="requires isolated PostgreSQL")
def test_real_storage_serializes_updates_and_revokes_old_launches(monkeypatch):
    from bot.services import privacy
    monkeypatch.setattr(privacy,"BOT_TOKEN","synthetic-local-profile-test-key")
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from sqlalchemy import select
    from database.models import Base, PassengerWebLaunch
    from bot.services import passenger_profile_store as store

    async def run():
        engine = create_async_engine(os.environ["PROFILE_TEST_DATABASE_URL"])
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(store, "async_session_maker", sessions)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            owner = 90101
            crypto = ProfileCrypto(b"p" * 32)
            envelope = crypto.encrypt(saved_profile(), owner_id=owner)
            token = await store.create_web_launch(owner, "profile")
            session = await store.exchange_web_launch(token, owner, "a"*64, "session-a", "csrf-a")
            assert session is not None
            launch = session["launch_id"]
            assert await store.save_profile_envelope(owner, envelope, expected_version=0, launch_id=launch) == 1
            async def write():
                try:
                    return await store.save_profile_envelope(owner, envelope, expected_version=1, launch_id=launch)
                except ValueError:
                    return "conflict"
            results = await asyncio.gather(write(), write())
            assert sorted(map(str, results)) == ["2", "conflict"]
            with pytest.raises(ValueError):
                await store.delete_passenger_profile(owner, expected_version=1, launch_id=launch)
            unused = await store.create_web_launch(owner, "profile")
            ref = {"offer_hash":"synthetic", "departure_geo_city_id":1,
                   "arrival_geo_city_id":2, "departure_at":"2090-10-01"}
            book = await store.create_web_launch(owner, "booking", {"checkout_ref":ref})
            bsession = await store.exchange_web_launch(book, owner, "b"*64, "session-b", "csrf-b")
            bid = bsession["launch_id"]
            assert await store.prepare_booking(bid, owner, "snapshot", 2, store._hash("confirm"))
            assert await store.begin_booking_invocation(bid, owner, "confirm", "snapshot", 2)
            assert await store.delete_passenger_profile(owner, expected_version=2, launch_id=launch)
            assert await store.get_profile_envelope(owner) is None
            assert await store.authenticate_web_session("session-a") is None
            assert await store.exchange_web_launch(unused, owner, "c"*64, "session-c", "csrf-c") is None
            with pytest.raises(ValueError):
                await store.save_profile_envelope(owner, envelope, expected_version=0, launch_id=launch)
            await store.finish_booking(bid, "SUCCEEDED", b"synthetic-result")
            async with sessions() as db:
                row = await db.scalar(select(PassengerWebLaunch).where(PassengerWebLaunch.id == bid))
                assert row.checkout_state == "SUCCEEDED"
                assert row.result_encrypted is None
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_ordinary_checkout_does_not_send_passenger_data(monkeypatch):
    ref = {"offer_hash":"synthetic", "departure_geo_city_id":1, "arrival_geo_city_id":2,
           "departure_at":"2090-10-01"}
    session = {"purpose":"booking","checkout_state":"READY","telegram_id":123,
               "launch_id":456,"payload":{"checkout_ref":ref}}
    summary = {"from":"A","to":"B","departure_at":"2090-10-01T10:00:00+03:00"}
    session["payload"]["offer_summary"] = summary
    from bot.services import purchase_followup
    followup = AsyncMock()
    monkeypatch.setattr(purchase_followup, "safe_schedule", followup)
    monkeypatch.setattr(web, "_session", AsyncMock(return_value=session))
    site = AsyncMock(return_value={"checkout_url":"https://www.tutu.ru/synthetic","kind":"deeplink"})
    register = AsyncMock()
    monkeypatch.setattr(web.tutu_mcp, "create_checkout_link", site)
    monkeypatch.setattr(web.tutu_mcp, "register_checkout_passengers", register)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                     base_url=web.EXPECTED_ORIGIN,
                                     headers={"Origin":web.EXPECTED_ORIGIN}) as client:
            response = await client.post("/api/booking/site-link", json={})
            assert response.status_code == 200
            assert response.json()["url"] == "https://www.tutu.ru/synthetic"
            site.assert_awaited_once_with(ref)
            register.assert_not_awaited()
            followup.assert_awaited_once_with(123, "avia", summary)
            site.return_value = {"search_results_url":"https://www.tutu.ru/synthetic","kind":"search_redirect"}
            response = await client.post("/api/booking/site-link", json={})
            assert response.status_code == 200 and response.json()["search_redirect"] is True
            followup.assert_awaited_once()
            site.return_value = {"checkout_url":"https://example.invalid/synthetic"}
            response = await client.post("/api/booking/site-link", json={})
            assert response.status_code == 502
            followup.assert_awaited_once()
            session["checkout_state"] = "UNKNOWN"
            response = await client.post("/api/booking/site-link", json={})
            assert response.status_code == 409
            register.assert_not_awaited()
    asyncio.run(run())


def test_direct_card_checkout_private_owner_and_fallback(monkeypatch):
    from types import SimpleNamespace
    from bot.handlers import tutu
    ref = {"product_type":"avia", "offer_hash":"synthetic",
           "departure_geo_city_id":1, "arrival_geo_city_id":2,
           "departure_at":"2090-10-01"}
    offer = {"checkout_ref":ref, "booking_summary":{
        "from":"A","to":"B","departure_at":ref["departure_at"],"price_amount":100,
        "segments":[{"from":"A","to":"B","flight":"TEST1","departure_at":ref["departure_at"]}]}}
    launch = AsyncMock(return_value="synthetic-launch-token")
    monkeypatch.setattr(tutu, "create_web_launch", launch)
    async def run():
        chat = SimpleNamespace(type="private", id=42)
        url = await tutu._direct_booking_url(offer, 42, chat)
        assert url.startswith(tutu.PASSENGER_WEBAPP_URL)
        launch.assert_awaited_once()
        launch.reset_mock()
        assert await tutu._direct_booking_url(offer, 43, chat) is None
        assert await tutu._direct_booking_url(offer, 42, SimpleNamespace(type="group",id=42)) is None
        assert await tutu._direct_booking_url({"checkout_ref":{**ref,"is_multi_pnr":True}},42,chat) is None
        launch.assert_not_awaited()
        markup = tutu._carousel_keyboard("testkey", [offer], 0, "price", booking_url=url)
        buttons = [b for row in markup.inline_keyboard for b in row]
        assert buttons[0].web_app.url == url
        assert len([b for b in buttons if b.web_app]) == 1
        assert any((b.callback_data or "").startswith("tutunew:") for b in buttons)
        assert not any((b.callback_data or "").startswith("tutulink:") for b in buttons)
        launch.side_effect = RuntimeError("Unavailable")
        assert await tutu._direct_booking_url(offer,42,chat) is None
    asyncio.run(run())


def test_primary_dated_search_uses_bookable_results(monkeypatch):
    from types import SimpleNamespace
    from bot.handlers import search, tutu
    provider = AsyncMock(return_value=True)
    monkeypatch.setattr(tutu, "_run_tutu_search", provider)
    fallback = AsyncMock()
    monkeypatch.setattr(search.aviasales_api, "search_direct_on_date", fallback)
    message = SimpleNamespace(chat=SimpleNamespace(type="private",id=42),
                              from_user=SimpleNamespace(id=42),answer=AsyncMock())
    asyncio.run(search._do_search(message,"MOW","LED","2090-10-01",owner_id=42,prefer_tutu=True))
    provider.assert_awaited_once()
    assert provider.call_args.kwargs["owner_id"] == 42
    fallback.assert_not_awaited()


def test_russian_passport_cyrillic_names_roundtrip():
    profile = saved_profile(document_type="RUSSIAN_PASSPORT", document_number="0" * 10,
                            expires_at=None, first_name="Артём", last_name="Семёнов-Иванов",
                            middle_name="Петрович")
    for record in (profile["passenger"], profile["customer"]):
        assert record["first_name"] == "АРТЁМ"
        assert record["last_name"] == "СЕМЁНОВ-ИВАНОВ"
        assert record["middle_name"] == "ПЕТРОВИЧ"
    web._validate_saved_profile(profile)
    flat = web._flatten_profile(profile)
    assert flat["first_name"] == "АРТЁМ"
    assert flat["middle_name"] == "ПЕТРОВИЧ"
    assert saved_profile(document_type="RUSSIAN_PASSPORT", document_number="0" * 10,
                         expires_at=None, middle_name=None)["passenger"]["middle_name"] is None


@pytest.mark.parametrize("field,value", [
    ("first_name", "IVAN"), ("last_name", "ИВАНOВ"), ("middle_name", "PETROVICH"),
    ("first_name", "Иван1"), ("last_name", "Иванов-"),
])
def test_russian_passport_rejects_latin_mixed_and_invalid_names(field, value):
    with pytest.raises(HTTPException) as error:
        saved_profile(document_type="RUSSIAN_PASSPORT", document_number="0" * 10,
                      expires_at=None, **{field: value})
    assert error.value.status_code == 422


@pytest.mark.parametrize("field,value", [
    ("first_name", "Иван"), ("last_name", "IVANОV"), ("middle_name", "Петрович"),
])
def test_foreign_passport_rejects_cyrillic(field, value):
    with pytest.raises(HTTPException) as error:
        saved_profile(**{field: value})
    assert error.value.status_code == 422


def test_legacy_latin_russian_passport_requires_manual_correction():
    profile = saved_profile()
    profile["passenger"]["document"] = {"document_type": "RUSSIAN_PASSPORT", "number": "0" * 10}
    with pytest.raises(HTTPException) as error:
        web._validate_saved_profile(profile)
    assert "русскими буквами" in error.value.detail


@pytest.mark.parametrize("failure,expected_state,expected_status", [
    ("not_sent", "FAILED_DEFINITE", 503),
    ("uncertain", "UNKNOWN", 502),
    ("bad_url", "UNKNOWN", 502),
])
def test_booking_failure_state_and_reopen(monkeypatch, failure, expected_state, expected_status):
    from bot.services.tutu_mcp import CheckoutNotSent
    ref = {"offer_hash":"synthetic", "departure_geo_city_id":1, "arrival_geo_city_id":2,
           "departure_at":"2090-10-01"}
    summary = {"from":"A","to":"B","price_amount":100,"departure_at":ref["departure_at"],
               "segments":[{"from":"A","to":"B","flight":"TEST1","departure_at":ref["departure_at"]}]}
    session = {"purpose":"booking","checkout_state":"READY","telegram_id":123,
               "launch_id":456,"payload":{"checkout_ref":ref,"offer_summary":summary}}
    monkeypatch.setattr(web, "_session", AsyncMock(return_value=session))
    monkeypatch.setattr(web, "_load_profile", AsyncMock(return_value=(saved_profile(), 1)))
    monkeypatch.setattr(web, "crypto", ProfileCrypto(b"t"*32))
    monkeypatch.setattr(web, "_rate_limit", lambda *args: None)
    begin = AsyncMock(return_value=True)
    monkeypatch.setattr(web, "begin_booking_invocation", begin)
    async def finish(launch_id, state, result=None):
        assert launch_id == 456
        session["checkout_state"] = state
    finish_mock = AsyncMock(side_effect=finish)
    monkeypatch.setattr(web, "finish_booking", finish_mock)
    provider = AsyncMock()
    if failure == "not_sent":
        provider.side_effect = CheckoutNotSent("synthetic")
    elif failure == "uncertain":
        provider.side_effect = RuntimeError("synthetic")
    else:
        provider.return_value = {"pay_url":"https://example.invalid/synthetic"}
    monkeypatch.setattr(web.tutu_mcp, "register_checkout_passengers", provider)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                     base_url=web.EXPECTED_ORIGIN,
                                     headers={"Origin":web.EXPECTED_ORIGIN}) as client:
            payload = {"confirmed":True,"reviewed_full":True,"profile_id":"primary","confirmation_token":"x"*43}
            response = await client.post("/api/booking/confirm", json=payload)
            assert response.status_code == expected_status, response.text
            if failure == "not_sent":
                assert response.json()["detail"]["code"] == "BOOKING_NOT_SENT"
            finish_mock.assert_awaited_once_with(456, expected_state)
            context = (await client.get("/api/context")).json()
            assert context["booking_state"] == expected_state
            assert context["offer_summary"] == summary
            assert (await client.post("/api/booking/confirm", json=payload)).status_code == 409
            assert (await client.post("/api/booking/prepare", json={"profile_id":"primary","review_full":True,"expected_version":1})).status_code == 409
            provider.assert_awaited_once()
            begin.assert_awaited_once()
    asyncio.run(run())


def test_russian_avia_spelling_is_optional_in_storage_but_required_before_booking():
    profile = saved_profile(document_type="RUSSIAN_PASSPORT", document_number="0"*10, expires_at=None)
    ref = {"offer_hash":"synthetic","departure_geo_city_id":1,"arrival_geo_city_id":2,"departure_at":"2090-10-01"}
    payload = {"checkout_ref":ref,"offer_summary":{"from":"A","to":"B","price_amount":100,"departure_at":ref["departure_at"],"segments":[{"from":"A","to":"B","flight":"TEST1","departure_at":ref["departure_at"]}]}}
    web._validate_saved_profile(profile)
    with pytest.raises(HTTPException) as error:
        web._booking_snapshot(profile, payload)
    assert error.value.status_code == 422
    assert "латиницу" in error.value.detail
    updated = saved_profile(document_type="RUSSIAN_PASSPORT", document_number="0"*10, expires_at=None,
                            avia_first_name="Test", avia_last_name="Passazhir")
    snapshot = web._booking_snapshot(updated, payload)
    assert snapshot["passenger"]["first_name"] == "TEST"
    assert snapshot["passenger"]["middle_name"] is None
    assert snapshot["passenger"]["document"]["document_type"] == "RUSSIAN_PASSPORT"
    assert snapshot["customer"]["last_name"] == "PASSAZHIR"
    assert updated["passenger"]["first_name"] == "ТЕСТ"
    assert updated["passenger"]["middle_name"] == "ТЕСТОВИЧ"
    flat = web._flatten_profile(updated)
    assert flat["avia_first_name"] == "TEST"
    assert web._validated_profile(web.ProfileInput(**flat, storage_consent=True))["avia_names"] == updated["avia_names"]


@pytest.mark.parametrize("names", [
    {"avia_first_name":"TEST"}, {"avia_first_name":"ТЕСТ","avia_last_name":"TEST"},
    {"avia_first_name":"TEST","avia_last_name":"PАSSAZHIR"},
])
def test_russian_avia_names_reject_missing_and_mixed_alphabet(names):
    with pytest.raises(HTTPException):
        saved_profile(document_type="RUSSIAN_PASSPORT", document_number="0"*10, expires_at=None, **names)


def test_old_profile_editor_cannot_drop_saved_avia_names(monkeypatch):
    profile = saved_profile(document_type="RUSSIAN_PASSPORT", document_number="0"*10,
                            expires_at=None, avia_first_name="TEST", avia_last_name="PASSAZHIR")
    monkeypatch.setattr(web, "_session", AsyncMock(return_value={"purpose":"profile","telegram_id":123,"launch_id":456}))
    monkeypatch.setattr(web, "_load_profile", AsyncMock(return_value=(profile, 1)))
    writer = AsyncMock(return_value=2)
    monkeypatch.setattr(web, "_write_collection", writer)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                     base_url=web.EXPECTED_ORIGIN,
                                     headers={"Origin":web.EXPECTED_ORIGIN}) as client:
            payload = {**web._flatten_profile(profile),"storage_consent":True,"profile_id":"primary","expected_version":1}
            old_payload = {key:value for key,value in payload.items() if not key.startswith("avia_")}
            response = await client.post("/api/profile", json=old_payload)
            assert response.status_code == 409
            writer.assert_not_awaited()
            response = await client.post("/api/profile", json=payload)
            assert response.status_code == 200
            assert writer.await_args.args[1]["primary"]["avia_names"] == profile["avia_names"]
    asyncio.run(run())


def test_missing_latin_names_block_before_preparing_or_invoking_provider(monkeypatch):
    profile = saved_profile(document_type="RUSSIAN_PASSPORT", document_number="0"*10, expires_at=None)
    ref = {"offer_hash":"synthetic","departure_geo_city_id":1,"arrival_geo_city_id":2,"departure_at":"2090-10-01"}
    payload = {"checkout_ref":ref,"offer_summary":{"from":"A","to":"B","price_amount":100,"departure_at":ref["departure_at"],"segments":[{"from":"A","to":"B","flight":"TEST1","departure_at":ref["departure_at"]}]}}
    monkeypatch.setattr(web, "_session", AsyncMock(return_value={"purpose":"booking","checkout_state":"READY","telegram_id":123,"launch_id":456,"payload":payload}))
    monkeypatch.setattr(web, "_load_profile", AsyncMock(return_value=(profile, 1)))
    monkeypatch.setattr(web, "_rate_limit", lambda *args: None)
    for name in ("prepare_booking","begin_booking_invocation"):
        monkeypatch.setattr(web,name,AsyncMock())
    provider = AsyncMock()
    monkeypatch.setattr(web.tutu_mcp,"register_checkout_passengers",provider)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),base_url=web.EXPECTED_ORIGIN,headers={"Origin":web.EXPECTED_ORIGIN}) as client:
            context=(await client.get("/api/context")).json()
            assert context["profiles"][0]["avia_ready"] is False
            assert "avia_first_name" not in context["profiles"][0]
            assert (await client.post("/api/booking/prepare",json={"profile_id":"primary","review_full":True,"expected_version":1})).status_code == 422
            assert (await client.post("/api/booking/confirm",json={"profile_id":"primary","confirmed":True,"reviewed_full":True,"confirmation_token":"x"*43})).status_code == 422
            web.prepare_booking.assert_not_awaited()
            web.begin_booking_invocation.assert_not_awaited()
            provider.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.skipif(not os.getenv("PROFILE_TEST_DATABASE_URL"), reason="requires isolated PostgreSQL")
def test_previous_unknown_can_be_reopened_and_recovered_only_by_owner(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import update, select
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from database.models import Base, PassengerWebLaunch
    from bot.services import passenger_profile_store as store

    async def run():
        engine = create_async_engine(os.environ["PROFILE_TEST_DATABASE_URL"])
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(store, "async_session_maker", sessions)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            owner = 90125
            ref = {"offer_hash":"recovery-synthetic","departure_geo_city_id":1,"arrival_geo_city_id":2,"departure_at":"2090-10-01"}
            payload = {"checkout_ref":ref}
            async def launch(who, suffix):
                token=await store.create_web_launch(who,"booking",payload)
                return (await store.exchange_web_launch(token,who,suffix*64,"recovery-"+suffix,"csrf-"+suffix))["launch_id"]
            first=await launch(owner,"d")
            async with sessions() as db:
                await db.execute(update(PassengerWebLaunch).where(PassengerWebLaunch.id==first).values(
                    checkout_state="UNKNOWN",booking_attempted_at=datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(minutes=5)))
                await db.commit()
            second=await launch(owner,"e")
            outsider=await launch(owner+1,"f")
            key=store._checkout_hash(payload)
            assert await store.previous_booking_attempt(owner,key,second)=={"id":first,"state":"UNKNOWN"}
            assert await store.previous_booking_attempt(owner+1,key,outsider) is None
            assert not await store.acknowledge_no_previous_booking(owner+1,outsider,first)
            assert await store.acknowledge_no_previous_booking(owner,second,first)
            assert not await store.acknowledge_no_previous_booking(owner,second,first)
            assert await store.previous_booking_attempt(owner,key,second) is None
            async with sessions() as db:
                row=await db.scalar(select(PassengerWebLaunch).where(PassengerWebLaunch.id==first))
                assert row.checkout_state=="USER_CLEARED"
                row.checkout_state="SUCCEEDED"
                await db.commit()
            assert not await store.acknowledge_no_previous_booking(owner,second,first)
            assert await store.previous_booking_attempt(owner,key,second)=={"id":first,"state":"SUCCEEDED"}
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_previous_attempt_blocks_all_checkout_writes_until_explicit_recovery(monkeypatch):
    session={"purpose":"booking","checkout_state":"DRAFT","telegram_id":123,"launch_id":456,"checkout_hash":"synthetic","payload":{}}
    monkeypatch.setattr(web,"_session",AsyncMock(return_value=session))
    monkeypatch.setattr(web,"_load_profile",AsyncMock(return_value=None))
    monkeypatch.setattr(web,"_rate_limit",lambda *args:None)
    monkeypatch.setattr(web,"previous_booking_attempt",AsyncMock(return_value={"id":1234,"state":"UNKNOWN"}))
    recover=AsyncMock(return_value=True)
    monkeypatch.setattr(web,"acknowledge_no_previous_booking",recover)
    register=AsyncMock()
    monkeypatch.setattr(web.tutu_mcp,"register_checkout_passengers",register)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),base_url=web.EXPECTED_ORIGIN,headers={"Origin":web.EXPECTED_ORIGIN}) as client:
            context=(await client.get("/api/context")).json()
            assert context["booking_state"]=="PREVIOUS_ATTEMPT"
            assert (await client.post("/api/booking/site-link",json={})).status_code==409
            assert (await client.post("/api/booking/prepare",json={"profile_id":"primary","review_full":True,"expected_version":1})).status_code==409
            assert (await client.post("/api/booking/confirm",json={"profile_id":"primary","confirmed":True,"reviewed_full":True,"confirmation_token":"x"*43})).status_code==409
            assert (await client.post("/api/booking/recover",json={"previous_id":1234})).status_code==409
            recover.assert_not_awaited()
            assert (await client.post("/api/booking/recover",json={"previous_id":1234,"provider_confirmed_no_order":True})).status_code==200
            recover.assert_awaited_once_with(123,456,1234)
            register.assert_not_awaited()
    asyncio.run(run())


def test_child_birth_certificate_profile_roundtrip_and_single_checkout_guard():
    from datetime import date
    today = date.today()
    child = saved_profile(first_name="Анна", last_name="Петрова", middle_name="Ивановна",
                          birthday=today.isoformat(), sex="FEMALE", document_type="BIRTH_CERTIFICATE",
                          document_number="ii – мю – 123456", expires_at=None)
    assert child["passenger"]["document"] == {"document_type":"BIRTH_CERTIFICATE","number":"II-МЮ-123456"}
    assert child["passenger"]["first_name"] == "АННА"
    assert web._mask_profile(child)["age_years"] == 0
    assert "voyager_type" not in child["passenger"]
    assert web._mask_profile(child)["single_booking_supported"] is False
    web._validate_saved_profile(child)
    with pytest.raises(web.HTTPException) as exc:
        web._validate_air_passenger(child, {})
    assert exc.value.status_code == 409
    for invalid in ("II-MY-123456", "II-МЮ-12345", "II-МЮ-1234567", "1234567890"):
        with pytest.raises(web.HTTPException):
            saved_profile(first_name="Анна",last_name="Петрова",middle_name="Ивановна",
                          birthday=today.isoformat(),document_type="BIRTH_CERTIFICATE",document_number=invalid,expires_at=None)


def test_linked_document_groups_do_not_guess_legacy_identity():
    first = saved_profile()
    other = saved_profile()
    profiles={"primary":first,"other":other}
    assert web._same_person_documents(profiles,"primary")==[("primary",first)]
    linked={**first,"person_id":"person"}
    linked_other={**other,"person_id":"person"}
    assert len(web._same_person_documents({"primary":linked,"other":linked_other},"other"))==2
    assert web._same_identity(first,other)
    assert not web._same_identity(first,saved_profile(birthday="1991-01-01"))


@pytest.mark.parametrize("passport_type", ["FOREIGN_PASSPORT", "BELARUSIAN_PASSPORT"])
def test_add_birth_certificate_and_link_passport_api(monkeypatch, passport_type):
    from datetime import date, timedelta
    birthday=(date.today()-timedelta(days=365*5)).isoformat()
    child=saved_profile(first_name="Анна",last_name="Петрова",middle_name="Ивановна",
                        birthday=birthday,sex="FEMALE",document_type="BIRTH_CERTIFICATE",document_number="II-МЮ-123456",expires_at=None)
    current={"collection":child,"version":1}
    monkeypatch.setattr(web,"_session",AsyncMock(return_value={"telegram_id":101,"purpose":"profile","launch_id":55}))
    monkeypatch.setattr(web,"_load_profile",AsyncMock(side_effect=lambda owner:(current["collection"],current["version"])))
    async def write(owner, profiles, expected, launch_id):
        current["collection"]=web._pack_profiles(profiles)
        current["version"]+=1
        return current["version"]
    monkeypatch.setattr(web,"_write_collection",write)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),base_url=web.EXPECTED_ORIGIN,headers={"Origin":web.EXPECTED_ORIGIN}) as client:
            passport={**web._flatten_profile(child),"first_name":"ANNA","last_name":"PETROVA","middle_name":"IVANOVNA",
                      "document_type":passport_type,"document_number":"TEST1234","expires_at":"2099-01-01",
                      "document_for":"primary","storage_consent":True,"expected_version":1}
            wrong=await client.post("/api/profile",json={**passport,"birthday":"1990-01-01"})
            assert wrong.status_code==422
            added=await client.post("/api/profile",json=passport)
            assert added.status_code==200, added.text
            key=added.json()["id"]
            profiles=web._profiles(current["collection"])
            assert profiles["primary"]["person_id"]==profiles[key]["person_id"]
            assert profiles["primary"]["passenger"]["document"]["document_type"]=="BIRTH_CERTIFICATE"
            assert profiles[key]["passenger"]["document"]["document_type"]==passport_type
            ctx=(await client.get("/api/context")).json()
            assert len({p["person_id"] for p in ctx["profiles"]})==1
            assert "123456" not in str(ctx)
            duplicate=await client.post("/api/profile",json={**passport,"expected_version":2})
            assert duplicate.status_code==409
            duplicate_person=await client.post("/api/profile",json={**passport,"document_for":None,"expected_version":2})
            assert duplicate_person.status_code==409
            update=await client.post("/api/profile",json={**passport,"document_for":None,"profile_id":key,"expected_version":2})
            assert update.status_code==200
            assert web._profiles(current["collection"])[key]["person_id"]==profiles[key]["person_id"]
            removed=await client.post("/api/profile/remove",json={"profile_id":"primary","expected_version":3})
            assert removed.status_code==200
            assert web._profiles(current["collection"])["primary"]["person_id"]==profiles[key]["person_id"]
    asyncio.run(run())


def test_full_family_collection_encrypts_and_roundtrips():
    # Worst-case realistic permitted field lengths, 9 people × 4 documents.
    profiles={}
    for i in range(9):
        for j,kind in enumerate(("FOREIGN_PASSPORT","RUSSIAN_PASSPORT","BIRTH_CERTIFICATE","BELARUSIAN_PASSPORT")):
            russian=kind in {"RUSSIAN_PASSPORT","BIRTH_CERTIFICATE"}
            doc=("X"*20+str(i)) if not russian else f"{i:010d}" if j==1 else f"II-МЮ-{i:06d}"
            profile=saved_profile(first_name=("Я" if russian else "A")*60,
                last_name=("Ю" if russian else "B")*60,middle_name=("Ё" if russian else "C")*60,
                document_type=kind,document_number=doc,expires_at="2099-01-01" if not russian else None,
                avia_first_name="A"*60 if russian else None,avia_last_name="B"*60 if russian else None,
                avia_middle_name="C"*60 if russian else None,email="x"*230+"@example.invalid")
            profile["person_id"]=f"{i:032x}"
            key="primary" if i==j==0 else f"{i*4+j:032x}"
            profiles[key]=profile
    crypto=ProfileCrypto(b"t"*32)
    collection=web._pack_profiles(profiles)
    envelope=crypto.encrypt(collection,owner_id=101)
    assert len(profiles)==web.MAX_DOCUMENTS==36 and len(envelope)>65536
    assert crypto.decrypt(envelope,owner_id=101)==collection
    assert len({web._person_key(k,v) for k,v in web._profiles(collection).items()})==9


def test_crypto_refuses_oversized_checkout_result_before_storage():
    crypto=ProfileCrypto(b"t"*32)
    with pytest.raises(ValueError):
        crypto.encrypt({"value":"x"*70000},owner_id=101,purpose="checkout-result")


def test_saved_party_uses_unique_people_and_age_on_travel_date():
    from datetime import date
    adult={**saved_profile(birthday="1990-01-01"),"person_id":"adult"}
    child={**saved_profile(birthday="2024-12-03"),"person_id":"child"}
    second={**saved_profile(birthday="2024-12-03",document_type="RUSSIAN_PASSPORT",document_number="1234567890"),"person_id":"child"}
    collection=web._pack_profiles({"primary":adult,"doc1":child,"doc2":second})
    before=web._party_people(collection,date(2026,12,2))
    after=web._party_people(collection,date(2026,12,3))
    assert len(before)==2
    assert web._party_counts_for_people("avia",before,["adult","child"])=={"adults":1,"children":0,"infants":1}
    assert web._party_counts_for_people("avia",after,["adult","child"])=={"adults":1,"children":1,"infants":0}
    assert web._party_counts_for_people("bus",after,["adult","child"])=={"adults":2,"children":0,"infants":0}
    with pytest.raises(HTTPException): web._party_counts_for_people("avia",after,["child"])
    with pytest.raises(HTTPException): web._party_counts_for_people("avia",after,["adult","adult"])


def test_party_api_returns_no_documents_and_cannot_edit_profiles(monkeypatch):
    from datetime import date,timedelta
    adult={**saved_profile(),"person_id":"adult"}
    child={**saved_profile(birthday=(date.today()-timedelta(days=365*5)).isoformat()),"person_id":"child"}
    collection=web._pack_profiles({"primary":adult,"doc1":child})
    day=(date.today()+timedelta(days=2)).isoformat()
    monkeypatch.setattr(web,"_session",AsyncMock(return_value={"telegram_id":101,"purpose":"party","launch_id":55,"payload":{"mode":"avia","day":day}}))
    monkeypatch.setattr(web,"_load_profile",AsyncMock(return_value=(collection,3)))
    save=AsyncMock(return_value=True)
    monkeypatch.setattr(web,"save_party_counts",save)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),base_url=web.EXPECTED_ORIGIN,headers={"Origin":web.EXPECTED_ORIGIN}) as client:
            response=await client.get("/api/context")
            assert response.status_code==200
            assert set(response.json()["people"][0])=={"id","name","age"}
            assert "TEST1234" not in response.text and "synthetic@example" not in response.text
            assert (await client.post("/api/profile/read",json={"profile_id":"primary"})).status_code==403
            assert (await client.post("/api/party/select",json={"person_ids":["adult","child"],"expected_version":2})).status_code==409
            assert (await client.post("/api/party/select",json={"person_ids":["adult","child"],"expected_version":3})).status_code==200
            save.assert_awaited_once_with(101,55,3,{"adults":1,"children":1,"infants":0})
    asyncio.run(run())


@pytest.mark.skipif(not os.getenv("PROFILE_TEST_DATABASE_URL"), reason="requires isolated PostgreSQL")
def test_party_bridge_owner_version_and_one_use(monkeypatch):
    from bot.services import privacy
    monkeypatch.setattr(privacy,"BOT_TOKEN","synthetic-local-profile-test-key")
    from datetime import date,timedelta
    from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker
    from database.models import Base
    from bot.services import passenger_profile_store as store
    async def run():
        engine=create_async_engine(os.environ["PROFILE_TEST_DATABASE_URL"])
        sessions=async_sessionmaker(engine,expire_on_commit=False)
        monkeypatch.setattr(store,"async_session_maker",sessions)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            owner=90281
            envelope=ProfileCrypto(b"x"*32).encrypt(saved_profile(),owner_id=owner)
            version=await store.save_profile_envelope(owner,envelope,expected_version=0)
            day=(date.today()+timedelta(days=2)).isoformat()
            token=await store.create_web_launch(owner,"party",{"mode":"avia","day":day})
            counts={"adults":1,"children":0,"infants":0}
            assert await store.consume_party_counts(owner,token,"avia",day) is None
            session=await store.exchange_web_launch(token,owner,"f1"*32,"party-test-session","party-test-csrf")
            assert session and session["purpose"]=="party"
            # The launch token may expire after exchange; the authenticated
            # 15-minute session, rather than the launch expiry, is authoritative.
            from datetime import datetime, timezone
            from sqlalchemy import update
            from database.models import PassengerWebLaunch
            async with sessions() as db:
                await db.execute(update(PassengerWebLaunch).where(PassengerWebLaunch.id==session["launch_id"]).values(expires_at=datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(seconds=1)))
                await db.commit()
            await store.purge_expired_web_data()
            assert await store.authenticate_web_session("party-test-session") is not None
            assert not await store.save_party_counts(owner+1,session["launch_id"],version,counts)
            assert not await store.save_party_counts(owner,session["launch_id"],version+1,counts)
            assert await store.save_party_counts(owner,session["launch_id"],version,counts)
            assert await store.consume_party_counts(owner+1,token,"avia",day) is None
            assert await store.consume_party_counts(owner,token,"bus",day) is None
            results=await asyncio.gather(store.consume_party_counts(owner,token,"avia",day),store.consume_party_counts(owner,token,"avia",day))
            assert results.count(counts)==1 and results.count(None)==1
            assert await store.authenticate_web_session("party-test-session") is None
            expired=await store.create_web_launch(owner,"party",{"mode":"avia","day":day})
            expired_session=await store.exchange_web_launch(expired,owner,"f2"*32,"party-expired-session","party-expired-csrf")
            assert expired_session
            assert await store.save_party_counts(owner,expired_session["launch_id"],version,counts)
            async with sessions() as db:
                await db.execute(update(PassengerWebLaunch).where(PassengerWebLaunch.id==expired_session["launch_id"]).values(session_expires_at=datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(seconds=1)))
                await db.commit()
            await store.purge_expired_web_data()
            async with sessions() as db:
                assert await db.get(PassengerWebLaunch,expired_session["launch_id"]) is None
            assert await store.consume_party_counts(owner,expired,"avia",day) is None
            await store.delete_passenger_profile(owner,expected_version=version)
        finally:
            await engine.dispose()
    asyncio.run(run())


def aviation_group_fixture():
    from datetime import date,timedelta
    from bot.handlers.tutu import _booking_summary,_with_avia_party
    day=(date.today()+timedelta(days=30)).isoformat()
    dep=day+"T10:00:00+03:00"
    arr=day+"T12:00:00+03:00"
    ref={"offer_hash":"synthetic-group","departure_geo_city_id":1,"arrival_geo_city_id":2,
         "departure_at":dep,"service_class":"Y","passengers_full":1,"passengers_child":1,"passengers_infant":1}
    item={"checkout_ref":ref,"price":{"amount":15000,"currency":"RUB"},
          "departure_at":dep,"arrival_at":arr,
          "legs":[{"from":"Москва","to":"Сочи","segments":[{"from":"Москва","to":"Сочи","voyage_no":"TEST-1",
                    "departure_at":dep,"arrival_at":arr,"carrier":"TEST"}]}]}
    profiles=web._pack_profiles({
        "primary":saved_profile(document_type="RUSSIAN_PASSPORT",document_number="0000000000",
                               expires_at=None,avia_first_name="TEST",avia_last_name="PASSENGER",avia_middle_name="TESTOVICH"),
        "child":saved_profile(first_name="CHILD",birthday=f"{date.today().year-7}-01-01",document_number="CHILD1234"),
        "infant":saved_profile(first_name="BABY",birthday=f"{date.today().year-1}-07-01",document_number="BABY1234"),
    })
    payload={"checkout_ref":ref,"offer_summary":_with_avia_party(_booking_summary(item),ref)}
    return profiles,payload,item


@pytest.mark.asyncio
async def test_group_avia_age_categories_price_and_final_confirmation(monkeypatch):
    from bot.handlers.tutu import _supports_saved_checkout
    profiles,payload,item=aviation_group_fixture()
    assert _supports_saved_checkout(item)
    session={"purpose":"booking","checkout_state":"DRAFT","telegram_id":123,"launch_id":456,"payload":payload}
    monkeypatch.setattr(web,"_session",AsyncMock(return_value=session))
    monkeypatch.setattr(web,"_load_profile",AsyncMock(return_value=(profiles,1)))
    monkeypatch.setattr(web,"crypto",ProfileCrypto(b"t"*32))
    monkeypatch.setattr(web,"_rate_limit",lambda *a:None)
    monkeypatch.setattr(web,"_require_no_previous_attempt",AsyncMock())
    search=AsyncMock(return_value={"offers":[item]})
    monkeypatch.setattr(web.tutu_mcp,"search_avia_all",search)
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
    args={"profile_ids":["primary","child","infant"],"family_review":True}
    result=await web.api_prepare_booking(web.BookingPrepare(**args,review_full=True,expected_version=1),None)
    assert [r["voyager_type"] for r in result["reviews"]]==["ADULT","CHILD","INFANT"]
    assert result["reviews"][0]["first_name"]=="TEST"
    assert result["offer_summary"]["price_amount"]==15000
    provider.assert_not_awaited()
    confirm=web.BookingConfirmation(**args,confirmed=True,reviewed_full=True,confirmation_token=result["confirmation_token"])
    search.return_value={"offers":[{**item,"price":{"amount":16000,"currency":"RUB"}}]}
    with pytest.raises(HTTPException):
        await web.api_confirm_booking(confirm,None)
    provider.assert_not_awaited()
    search.return_value={"offers":[item]}
    await web.api_confirm_booking(confirm,None)
    provider.assert_awaited_once()
    assert [p["voyager_type"] for p in provider.await_args.kwargs["passengers"]]==["ADULT","CHILD","INFANT"]
    assert provider.await_args.kwargs["avia_offer"]==payload["checkout_ref"]


def test_group_avia_invalid_composition_and_unsupported_trip():
    from bot.handlers.tutu import _supports_saved_checkout
    profiles,payload,item=aviation_group_fixture()
    for ids in (["child","primary","infant"],["primary","child","child"],["primary","child"]):
        with pytest.raises(HTTPException):
            web._booking_selection(profiles,web.BookingPrepare(profile_ids=ids,family_review=True,review_full=True,expected_version=1),payload)
    assert not _supports_saved_checkout({**item,"checkout_ref":{**item["checkout_ref"],"checkout_parts":[{}]}})
    assert not _supports_saved_checkout({**item,"checkout_ref":{**item["checkout_ref"],"passengers_infant":2}})
    assert not _supports_saved_checkout({**item,"checkout_ref":{**item["checkout_ref"],"is_round_trip":True}})


def test_domestic_certificate_uses_all_airports_and_explicit_citizenship(monkeypatch):
    from bot.handlers.tutu import _booking_summary,_with_avia_party
    from bot.services.city_resolver import city_resolver
    profiles,payload,item=aviation_group_fixture()
    children=web._profiles(profiles)
    child=web._flatten_profile(children["child"])
    child.update(first_name="АННА",last_name="ТЕСТОВА",middle_name="",document_type="BIRTH_CERTIFICATE",
                 document_number="II-МЮ-123456",expires_at=None,avia_first_name="ANNA",avia_last_name="TESTOVA")
    children["child"]=web._validated_profile(web.ProfileInput(**child,storage_consent=True))
    profiles=web._pack_profiles(children)
    segment=item["legs"][0]["segments"][0]
    segment.update({"from":"Москва — Шереметьево (SVO)","to":"Сочи, AER"})
    item["legs"][0].update({"from":segment["from"],"to":segment["to"]})
    monkeypatch.setattr(city_resolver,"airport_countries",{"SVO":"RU","AER":"RU","MSQ":"BY"})
    payload["offer_summary"]=_with_avia_party(_booking_summary(item),item["checkout_ref"])
    assert payload["offer_summary"]["domestic_ru"] is True
    args={"profile_ids":["primary","child","infant"],"family_review":True,"review_full":True,"expected_version":1}
    with pytest.raises(HTTPException):
        web._booking_selection(profiles,web.BookingPrepare(**args),payload)
    data=web.BookingPrepare(**args,birth_citizenship_confirmed=True)
    _,_,snapshot=web._booking_selection(profiles,data,payload)
    assert snapshot["passengers"][1]["document"]["document_type"]=="BIRTH_CERTIFICATE"
    assert snapshot["passengers"][1]["first_name"]=="ANNA"
    segment["to"]="Минск, MSQ"
    payload["offer_summary"]=_with_avia_party(_booking_summary(item),item["checkout_ref"])
    assert payload["offer_summary"]["domestic_ru"] is False
    with pytest.raises(HTTPException):
        web._booking_selection(profiles,data,payload)


@pytest.mark.asyncio
async def test_complex_flights_fresh_hash_and_return_date(monkeypatch):
    from copy import deepcopy
    from datetime import date,timedelta
    from bot.handlers.tutu import _booking_summary,_supports_saved_checkout,_with_avia_party
    from bot.services.passenger_profile_store import _checkout_hash
    profiles,payload,item=aviation_group_fixture()
    dep=item["departure_at"]
    return_day=(date.fromisoformat(dep[:10])+timedelta(days=7)).isoformat()
    back_dep=return_day+"T10:00:00+03:00"
    back_arr=return_day+"T12:00:00+03:00"
    item["checkout_ref"].update({"return_departure_at":back_dep,"is_round_trip":True})
    item["legs"].append({"label":"return","from":"Сочи","to":"Москва","departure_at":back_dep,"arrival_at":back_arr,
        "segments":[{"from":"Сочи","to":"Москва","voyage_no":"TEST-2","departure_at":back_dep,"arrival_at":back_arr,"carrier":"TEST"}]})
    item["variants"]=[{"conditions":{"fare_family":"TEST","refundable":False,"changeable":True}}]
    payload["offer_summary"]=_with_avia_party(_booking_summary(item),item["checkout_ref"])
    assert payload["offer_summary"]["to"]=="Сочи"
    assert payload["offer_summary"]["return_arrival_at"]==back_arr
    assert _supports_saved_checkout(item)
    data=web.BookingPrepare(profile_ids=["primary","child","infant"],family_review=True,review_full=True,expected_version=1)
    _,_,snapshot=web._booking_selection(profiles,data,payload)
    fresh=deepcopy(item)
    fresh["checkout_ref"]["offer_hash"]="fresh-hash"
    mock=AsyncMock(return_value={"offers":[fresh],"meta":{"complete":False}})
    monkeypatch.setattr(web.tutu_mcp,"search_avia_all",mock)
    # A rotating hash cannot establish uniqueness from incomplete results.
    with pytest.raises(HTTPException) as incomplete:
        await web._recheck_group_avia(snapshot)
    assert incomplete.value.status_code==409
    mock.return_value["meta"]["complete"]=True
    assert (await web._recheck_group_avia(snapshot))["offer_hash"]=="fresh-hash"
    assert mock.await_args.kwargs["return_date"]==return_day
    assert _checkout_hash(payload)==_checkout_hash({**payload,"checkout_ref":fresh["checkout_ref"]})
    fresh["variants"][0]["conditions"]["refundable"]=True
    with pytest.raises(HTTPException):
        await web._recheck_group_avia(snapshot)
    # An unprotected itinerary remains a supported registration offer if all segments are reviewed.
    item["checkout_ref"].pop("return_departure_at")
    item["checkout_ref"].update({"is_round_trip":False,"is_multi_pnr":True,"checkout_parts":[{"offer_hash":"part1"},{"offer_hash":"part2"}]})
    item["legs"][1]["label"]="outbound"
    item["arrival_at"]=back_arr
    payload["offer_summary"]=_with_avia_party(_booking_summary(item),item["checkout_ref"])
    assert payload["offer_summary"]["self_transfer"] is True
    assert _supports_saved_checkout(item)
    _,_,snapshot=web._booking_selection(profiles,data,payload)
    assert snapshot["summary"]["self_transfer"]
    assert snapshot["offer"]["offer_hash"]==item["checkout_ref"]["offer_hash"]
    assert "checkout_parts" not in snapshot["offer"]


def test_return_calendar_blocks_dates_before_outbound():
    from datetime import date,timedelta
    from bot.handlers.tutu import _return_calendar
    first=date.today()+timedelta(days=40)
    first=first.replace(day=15)
    kb=_return_calendar("search",first,first.replace(day=1))
    buttons=[b for row in kb.inline_keyboard for b in row]
    dates=[b.callback_data.rsplit(":",1)[1] for b in buttons if b.callback_data.startswith("tuturetd:")]
    assert first.isoformat() in dates
    assert all(day>=first.isoformat() for day in dates)
    assert any(b.callback_data=="tutulist:search:stops:0" for b in buttons)


@pytest.mark.asyncio
async def test_return_search_preserves_group_and_origin(monkeypatch):
    from datetime import date,timedelta
    from types import SimpleNamespace
    from bot.handlers import tutu
    first=(date.today()+timedelta(days=7)).isoformat()
    back=(date.today()+timedelta(days=14)).isoformat()
    party={"adults":2,"children":1,"infants":0}
    meta={"origin":"MOW","destination":"AER","departure_date":first,"party":party}
    cb=SimpleNamespace(data=f"tuturetd:search:{back}",from_user=SimpleNamespace(id=42),
        message=SimpleNamespace(),answer=AsyncMock())
    progress=SimpleNamespace(edit_text=AsyncMock())
    monkeypatch.setattr(tutu,"_return_context",lambda cb,key:meta)
    from bot.services import ticket_presentation
    monkeypatch.setattr(ticket_presentation,"replace_text",AsyncMock(return_value=progress))
    runner=AsyncMock(return_value=True)
    monkeypatch.setattr(tutu,"_run_tutu_search",runner)
    await tutu.search_return_date(cb)
    runner.assert_awaited_once_with(progress,"MOW","AER",first,owner_id=42,
                                    progress_message=progress,party=party,return_date=back)


@pytest.mark.asyncio
async def test_separate_ticket_site_links_are_complete_and_validated(monkeypatch):
    profiles,payload,item=aviation_group_fixture()
    ref={**item["checkout_ref"],"is_multi_pnr":True,"checkout_parts":[{"offer_hash":"part1"},{"offer_hash":"part2"}]}
    session={"purpose":"booking","checkout_state":"READY","telegram_id":123,"launch_id":456,"payload":{"checkout_ref":ref}}
    monkeypatch.setattr(web,"_session",AsyncMock(return_value=session))
    monkeypatch.setattr(web,"_require_no_previous_attempt",AsyncMock())
    parts=[{"from":"A","to":"B","checkout_url":"https://www.tutu.ru/synthetic-1"},
           {"from":"B","to":"C","checkout_url":"https://www.tutu.ru/synthetic-2"}]
    site=AsyncMock(return_value={"kind":"deeplink_parts","checkout_parts":parts,
                                 "checkout_url":"https://www.tutu.ru/search"})
    register=AsyncMock()
    monkeypatch.setattr(web.tutu_mcp,"create_checkout_link",site)
    monkeypatch.setattr(web.tutu_mcp,"register_checkout_passengers",register)
    result=await web.api_booking_site_link(None)
    assert result["self_transfer"] is True
    assert [p["url"] for p in result["parts"]]==[p["checkout_url"] for p in parts]
    assert "url" not in result
    assert result["parts"][0]["label"]=="Билет 1 из 2 · A → B"
    site.assert_awaited_once_with(ref)
    register.assert_not_awaited()
    site.return_value={**site.return_value,"checkout_parts":parts[:1]}
    with pytest.raises(HTTPException):
        await web.api_booking_site_link(None)
    site.return_value={**site.return_value,"checkout_parts":parts}
    parts[1]["checkout_url"]="https://example.invalid/synthetic"
    with pytest.raises(HTTPException):
        await web.api_booking_site_link(None)
    register.assert_not_awaited()


def test_group_avia_rejects_bad_reference_and_impossible_chronology():
    from copy import deepcopy
    profiles,payload,item=aviation_group_fixture()
    args=web.BookingPrepare(profile_ids=["primary","child","infant"],family_review=True,
        review_full=True,expected_version=1)
    for field,value in (("offer_hash",""),("departure_geo_city_id",True),("transport","bus"),("passengers_full",True)):
        broken=deepcopy(payload)
        broken["checkout_ref"][field]=value
        with pytest.raises(HTTPException):
            web._booking_selection(profiles,args,broken)
    for value in (payload["checkout_ref"]["departure_at"],"2099-01-01","2099-01-01T10:00:00"):
        broken=deepcopy(payload)
        broken["offer_summary"]["segments"][0]["arrival_at"]=value
        with pytest.raises(HTTPException):
            web._booking_selection(profiles,args,broken)


@pytest.mark.asyncio
async def test_passenger_lifespan_starts_and_stops_once(monkeypatch):
    startup=AsyncMock()
    shutdown=AsyncMock()
    monkeypatch.setattr(web,"startup",startup)
    monkeypatch.setattr(web,"shutdown",shutdown)
    async with web.app.router.lifespan_context(web.app):
        startup.assert_awaited_once()
        shutdown.assert_not_awaited()
    shutdown.assert_awaited_once()


def test_explicit_utc_consent_and_compatible_db_timestamp():
    from datetime import datetime, timezone
    from database.models import _utc_now
    profile=saved_profile()
    assert datetime.fromisoformat(profile["consent"]["accepted_at"]).utcoffset().total_seconds()==0
    before=datetime.now(timezone.utc).replace(tzinfo=None)
    now=_utc_now()
    assert now.tzinfo is None
    assert before<=now<=datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.mark.asyncio
async def test_per_segment_fare_change_rejected_even_with_same_price(monkeypatch):
    from copy import deepcopy
    from bot.handlers.tutu import _booking_summary,_with_avia_party
    from bot.services.discovery_archive import _offer_summary
    profiles,payload,item=aviation_group_fixture()
    segment=item["legs"][0]["segments"][0]
    segment["conditions"]={"baggage":{"included":True,"weight_kg":23},"refundable":True,"changeable":True}
    segment["service_class"]="ECONOMIC"
    payload["offer_summary"]=_with_avia_party(_booking_summary(item),item["checkout_ref"])
    summary=payload["offer_summary"]
    assert summary["segments"][0]["fare_conditions"]["baggage"]["weight_kg"]==23
    assert "23 кг" in summary["segments"][0]["baggage"]
    archived=_offer_summary(summary)
    assert archived["segments"]==summary["segments"]
    data=web.BookingPrepare(profile_ids=["primary","child","infant"],family_review=True,review_full=True,expected_version=1)
    _,_,snapshot=web._booking_selection(profiles,data,payload)
    provider=AsyncMock(return_value={"offers":[item]})
    monkeypatch.setattr(web.tutu_mcp,"search_avia_all",provider)
    assert await web._recheck_group_avia(snapshot)==item["checkout_ref"]
    changed=deepcopy(item)
    changed["legs"][0]["segments"][0]["conditions"]["baggage"]["weight_kg"]=10
    provider.return_value={"offers":[changed]}
    with pytest.raises(HTTPException):
        await web._recheck_group_avia(snapshot)
    malformed=deepcopy(item)
    malformed["legs"][0]["segments"]=[None]
    provider.return_value={"offers":[malformed,item]}
    assert await web._recheck_group_avia(snapshot)==item["checkout_ref"]
