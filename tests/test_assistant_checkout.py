"""End-to-end assistant/owner separation with a synthetic traveler and mocked provider."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot import passenger_web as web
from bot.services import passenger_profile_store
from bot.services.assistant_booking import AssistantBooking
from bot.services.assistant_pairing import AssistantPairing
from bot.services.assistant_quotes import AssistantQuotes
from bot.services.passenger_crypto import ProfileCrypto
from database.models import AssistantFlightQuote, Base, PassengerProfile


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm_action", ["success", "rotated_reference", "price_changed", "profile_changed", "revoked",
                                          "revoked_during_provider_call", "untrusted_link", "expired_link", "self_service", "self_service_disabled", "chat", "chat_belarus"])
async def test_exact_quote_private_confirmation_and_payment_handoff(tmp_path, monkeypatch, confirm_action):
    is_chat = confirm_action in {"chat", "chat_belarus"}
    monkeypatch.setenv("ASSISTANT_PAIR_BOT_USERNAME", "Test_Atticket_Bot")
    day = (datetime.now(timezone.utc).date() + timedelta(days=5)).isoformat()
    start, end = day + "T09:05:00+03:00", day + "T10:35:00+03:00"
    offer = {
        "price": {"amount": 4800, "currency": "RUB"},
        "checkout_ref": {
            "offer_hash": "opaque-synthetic", "departure_geo_city_id": "id-mow",
            "search_results_url": "https://avia.tutu.ru/?fixture=1",
            "arrival_geo_city_id": "id-led", "departure_at": start, "passengers_full": 1,
        },
        "legs": [{"segments": [{"from": "Москва", "to": "Санкт-Петербург",
            "flight_number": "TEST-42", "departure_at": start, "arrival_at": end}]}],
    }
    search = AsyncMock(return_value={"offers": [offer]})
    payment_link = "https://checkout.tutu.ru/synthetic"
    provider = AsyncMock(return_value={"pay_url": payment_link, "pay_url_expires_at": end})
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'assistant-test.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        pairing = AssistantPairing(sessions)
        monkeypatch.setattr(passenger_profile_store, "async_session_maker", sessions)
        monkeypatch.setattr(web, "assistant_pairing", pairing)
        monkeypatch.setattr(web, "assistant_quotes", AssistantQuotes(sessions, search))
        monkeypatch.setattr(web, "assistant_booking", AssistantBooking(sessions))
        monkeypatch.setattr(web, "_rate_limit", lambda *args: None)
        monkeypatch.setattr(web, "_chat_order_allowed", lambda owner: owner == 101 and is_chat)
        monkeypatch.setattr(web, "crypto", ProfileCrypto(b"t" * 32))
        monkeypatch.setattr(web.tutu_mcp, "register_checkout_passengers", provider)

        synthetic = web._validated_profile(web.ProfileInput(
            first_name="TEST", last_name="PASSENGER", birthday="1990-01-01",
            sex="MALE", document_type=("BELARUSIAN_PASSPORT" if confirm_action == "chat_belarus" else "FOREIGN_PASSPORT"),
            document_number="TEST1234",
            expires_at="2099-01-01", email="test@example.invalid", phone="+79990001122",
            storage_consent=True,
        ))
        await passenger_profile_store.save_profile_envelope(
            101, web.crypto.encrypt(web._pack_profiles({"primary": synthetic}), owner_id=101)
        )

        challenge = await pairing.start()
        self_mode = confirm_action in {"self_service", "self_service_disabled"}
        if self_mode:
            await pairing.set_self_service_enabled(True, 990)
            assert await pairing.request_self_service(101)
        invite = await pairing.approve_for_owner_browser(challenge.approval_token, 101, self_service=self_mode)
        other = await pairing.start()
        other_invite = await pairing.approve_for_owner_browser(other.approval_token, 202)
        kwargs = dict(transport=httpx.ASGITransport(app=web.app), base_url=web.EXPECTED_ORIGIN,
                      headers={"Origin": web.EXPECTED_ORIGIN})
        domain = web.urlparse(web.EXPECTED_ORIGIN).hostname
        async with (httpx.AsyncClient(**kwargs) as dot, httpx.AsyncClient(**kwargs) as owner,
                    httpx.AsyncClient(**kwargs) as intruder, httpx.AsyncClient(**kwargs) as public):
            dot.cookies.set(web.ASSISTANT_COOKIE, challenge.browser_token, domain=domain)
            if not is_chat:
                assert (await owner.post("/api/assistant/owner/redeem", json={"invitation": invite})).status_code == 200
            assert (await intruder.post("/api/assistant/owner/redeem", json={"invitation": other_invite})).status_code == 200

            found = await dot.post("/api/assistant/flight-search", json={
                "origin": "Москва", "destination": "Санкт-Петербург", "departure_date": day,
            })
            assert found.status_code == 200, found.text
            ref = {"quote_id": found.json()["quotes"][0]["quote_id"]}
            assert (await public.post("/api/assistant/preview", json=ref)).status_code == 404
            select = await dot.post("/api/assistant/select", json=ref)
            assert select.status_code == 200, select.text
            assert select.json()["review_url"].endswith(ref["quote_id"])
            preview = await public.post("/api/assistant/preview", json=ref)
            assert preview.status_code == 200 and set(preview.json()) == {"offer"}
            assert preview.json()["offer"]["from"] == "Москва"
            assert "no-store" in preview.headers["cache-control"]
            for secret in ("TEST1234", "test@example.invalid", "opaque-synthetic", payment_link, "checkout_ref", "profiles"):
                assert secret not in preview.text
            assert (await public.post("/api/assistant/owner/prepare", json={
                **ref, "profile_id": "primary", "expected_version": 1,
            })).status_code == 401
            if confirm_action == "success":
                second_grant = await pairing.start()
                second_invite = await pairing.approve_for_owner_browser(second_grant.approval_token, 101)
                async with httpx.AsyncClient(**kwargs) as second_device:
                    redemption = await second_device.post("/api/assistant/owner/redeem", json={"invitation": second_invite})
                    assert redemption.status_code == 200
                    assert (await second_device.post("/api/assistant/owner/quote", json=ref)).status_code == 200
            assert (await dot.post("/api/assistant/receipt", json=ref)).json() == {"state": "waiting"}
            assert (await dot.post("/api/assistant/owner/quote", json=ref)).status_code == 403
            assert (await intruder.post("/api/assistant/owner/quote", json=ref)).status_code == 409
            if is_chat:
                assert select.json()["chat_order"] is True
                exact = "https://mtp-deeplink.tutu.ru/api/v1/deeplink/explicit/avia?fixture=1"
                deeplink = AsyncMock(return_value={"kind": "deeplink", "checkout_url": exact})
                monkeypatch.setattr(web.tutu_mcp, "create_checkout_link", deeplink)
                assert (await public.post("/api/assistant/order/manual-avia", json=ref)).status_code == 401
                manual = await dot.post("/api/assistant/order/manual-avia", json=ref)
                assert manual.status_code == 200 and manual.json()["checkout_url"] == exact, manual.text
                forwarded = deeplink.call_args.args[0]
                assert forwarded["product_type"] == "avia" and forwarded["offer_hash"] == "opaque-synthetic"
                assert forwarded["search_results_url"] == "https://avia.tutu.ru/?fixture=1"
                assert not {"passengers", "customer", "document", "profile_id"} & forwarded.keys()
                provider.assert_not_awaited()
                deeplink.return_value = {"kind": "search_redirect", "checkout_url": exact}
                assert (await dot.post("/api/assistant/order/manual-avia", json=ref)).status_code == 409
                deeplink.return_value = {"kind": "deeplink", "checkout_url": "https://example.invalid/api/v1/deeplink/explicit/avia"}
                assert (await dot.post("/api/assistant/order/manual-avia", json=ref)).status_code == 409
                documents = await dot.post("/api/assistant/order/documents", json=ref)
                assert documents.status_code == 200, documents.text
                assert (await public.post("/api/assistant/order/documents", json=ref)).status_code == 401
                assert (await owner.post("/api/assistant/order/documents", json=ref)).status_code == 401
                pdata = {**ref, "profile_id": "primary", "expected_version": documents.json()["profile_version"]}
                prepared = await dot.post("/api/assistant/order/prepare", json=pdata)
                assert prepared.status_code == 200, prepared.text
                for response in (documents, prepared):
                    assert "TEST1234" not in response.text and "test@example.invalid" not in response.text
                    assert "••••••1234" in response.text
                assert set(prepared.json()) == {"booking_state", "profile_masked", "offer_summary", "confirmation_token"}
                provider.assert_not_awaited()
                args = {**ref, "profile_id": "primary", "confirmation_token": prepared.json()["confirmation_token"]}
                assert (await dot.post("/api/assistant/order/confirm", json={**args, "confirmed": False})).status_code == 422
                provider.assert_not_awaited()
                done = await dot.post("/api/assistant/order/confirm", json={**args, "confirmed": True})
                assert done.status_code == 200 and done.json()["pay_url"] == payment_link, done.text
                assert "TEST1234" not in done.text
                provider.assert_awaited_once()
                doc = provider.call_args.kwargs["passengers"][0]["document"]
                assert doc == {"document_type": "FOREIGN_PASSPORT", "number": "TEST1234", "expires_at": "2099-01-01"}
                assert documents.json()["profiles"][0]["document_type"] == (
                    "BELARUSIAN_PASSPORT" if confirm_action == "chat_belarus" else "FOREIGN_PASSPORT"
                )
                assert (await dot.post("/api/assistant/order/confirm", json={**args, "confirmed": True})).status_code == 409
                provider.assert_awaited_once()
                return
            quoted = await owner.post("/api/assistant/owner/quote", json=ref)
            assert quoted.status_code == 200, quoted.text
            assert "TEST1234" not in quoted.text
            assert "opaque-synthetic" not in quoted.text
            prepared = await owner.post("/api/assistant/owner/prepare", json={
                **ref, "profile_id": "primary", "expected_version": quoted.json()["profile_version"],
            })
            assert prepared.status_code == 200, prepared.text
            assert prepared.json()["review"]["document_number"] == "TEST1234"
            provider.assert_not_awaited()
            confirm = {**ref, "profile_id": "primary", "confirmed": True, "reviewed_full": True,
                       "confirmation_token": prepared.json()["confirmation_token"]}
            if confirm_action == "rotated_reference":
                offer["checkout_ref"]["offer_hash"] = "rotated-synthetic"
                offer["price"]["amount"] = 4800.0
            if confirm_action == "price_changed":
                offer["price"]["amount"] += 1
            if confirm_action == "profile_changed":
                async with sessions.begin() as db:
                    await db.execute(update(PassengerProfile).values(profile_version=2))
            if confirm_action == "revoked":
                await pairing.revoke_owner(101)
            if confirm_action == "revoked_during_provider_call":
                async def revoke_and_return(**_):
                    await pairing.revoke_owner(101)
                    return provider.return_value
                provider.side_effect = revoke_and_return
            if confirm_action == "untrusted_link":
                provider.return_value["pay_url"] = "https://checkout.tutu.ru.example.invalid/checkout"
            if confirm_action == "expired_link":
                provider.return_value["pay_url_expires_at"] = "2001-01-01T10:00:00+03:00"
            if confirm_action == "self_service_disabled":
                await pairing.set_self_service_enabled(False, 990)
                assert (await owner.post("/api/assistant/owner/confirm", json=confirm)).status_code == 401
                assert (await dot.post("/api/assistant/receipt", json=ref)).status_code == 401
                provider.assert_not_awaited()
                return
            denied = await dot.post("/api/assistant/owner/confirm", json=confirm)
            assert denied.status_code == 403
            assert (await intruder.post("/api/assistant/owner/confirm", json=confirm)).status_code == 409
            done = await owner.post("/api/assistant/owner/confirm", json=confirm)
            if confirm_action == "revoked_during_provider_call":
                assert done.status_code == 401 and payment_link not in done.text
                assert (await owner.post("/api/assistant/owner/quote", json=ref)).status_code == 401
                provider.assert_awaited_once()
                return
            if confirm_action == "untrusted_link":
                assert done.status_code == 502 and "pay_url" not in done.text
                assert (await owner.post("/api/assistant/owner/quote", json=ref)).json()["state"] == "UNKNOWN"
                provider.assert_awaited_once()
                return
            if confirm_action == "expired_link":
                assert done.status_code == 200 and done.json()["state"] == "unavailable"
                assert "pay_url" not in done.text
                assert "pay_url" not in (await owner.post("/api/assistant/owner/quote", json=ref)).json()
                receipt = await dot.post("/api/assistant/receipt", json=ref)
                assert receipt.json() == {"state": "expired", "expires_at": "2001-01-01T10:00:00+03:00"}
                provider.assert_awaited_once()
                return
            if confirm_action not in {"success", "rotated_reference", "self_service"}:
                assert done.status_code == (401 if confirm_action == "revoked" else 409), done.text
                if confirm_action == "price_changed":
                    detail = done.json()["detail"]
                    assert detail["code"] == "PRICE_CHANGED"
                    assert detail["price"] == {"amount": "4801", "currency": "RUB"}
                    assert set(detail) == {"code", "message", "price"}
                provider.assert_not_awaited()
                return
            expected = {"state": "ready", "pay_url": payment_link, "expires_at": end}
            assert done.json() == {"ok": True, **expected}, done.text
            assert "no-store" in done.headers["Cache-Control"]
            assert "TEST1234" not in done.text and "test@example.invalid" not in done.text
            # Reopening an approved quote can recover the same receipt after draft expiry.
            async with sessions.begin() as db:
                await db.execute(update(AssistantFlightQuote).where(
                    AssistantFlightQuote.id == ref["quote_id"]
                ).values(expires_at=datetime(2001, 1, 1)))
            recovered = await owner.post("/api/assistant/owner/quote", json=ref)
            assert recovered.status_code == 200
            assert recovered.json()["state"] == "SUCCEEDED"
            assert recovered.json()["profiles"] == []
            assert recovered.json()["pay_url"] == payment_link
            assert (await intruder.post("/api/assistant/owner/quote", json=ref)).status_code == 409
            assert (await dot.post("/api/assistant/owner/quote", json=ref)).status_code == 403
            provider.assert_awaited_once()
            if confirm_action == "rotated_reference":
                assert provider.await_args.kwargs["avia_offer"]["offer_hash"] == "rotated-synthetic"
            assert provider.await_args.kwargs["passengers"][0]["document"]["number"] == "TEST1234"
            assert (await owner.post("/api/assistant/owner/confirm", json=confirm)).status_code == 409
            provider.assert_awaited_once()
            receipt = await dot.post("/api/assistant/receipt", json=ref)
            assert receipt.json() == {"state": "ready", "pay_url": payment_link, "expires_at": end}
            assert (await intruder.post("/api/assistant/receipt", json=ref)).status_code == 401
            async with sessions.begin() as db:
                await db.execute(update(AssistantFlightQuote).where(
                    AssistantFlightQuote.id == ref["quote_id"]
                ).values(receipt_expires_at=datetime(2001, 1, 1)))
            expired_receipt = await owner.post("/api/assistant/owner/quote", json=ref)
            assert expired_receipt.status_code == 409 and payment_link not in expired_receipt.text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("self_mode", [False, True])
async def test_exact_rail_seat_private_review_and_single_pay_link(tmp_path, monkeypatch, self_mode):
    from bot.services.assistant_rail import AssistantRailQuotes
    from tests.test_assistant_rail import fixture

    monkeypatch.setenv("ASSISTANT_PAIR_BOT_USERNAME", "Test_Atticket_Bot")
    day = (datetime.now(timezone.utc).date() + timedelta(days=5)).isoformat()
    rail, chart = fixture()
    rail["details_ref"] = {"test": "exact public seat map"}
    start, end = day + "T01:45:00+03:00", day + "T07:23:00+03:00"
    rail["checkout_ref"]["departure_at"] = start
    rail["legs"][0].update(departure_at=start, arrival_at=end)
    search = AsyncMock(return_value={"offers": [rail]})
    seats = AsyncMock(return_value=chart)
    pay = "https://checkout.tutu.ru/synthetic-rail"
    provider = AsyncMock(return_value={"pay_url": pay, "pay_url_expires_at": end})
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'rail-test.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        pairing = AssistantPairing(sessions)
        monkeypatch.setattr(passenger_profile_store, "async_session_maker", sessions)
        monkeypatch.setattr(web, "assistant_pairing", pairing)
        monkeypatch.setattr(web, "assistant_rail_quotes", AssistantRailQuotes(sessions, search, seats))
        monkeypatch.setattr(web, "assistant_booking", AssistantBooking(sessions))
        monkeypatch.setattr(web, "_rate_limit", lambda *args: None)
        monkeypatch.setattr(web, "crypto", ProfileCrypto(b"t" * 32))
        monkeypatch.setattr(web.tutu_mcp, "register_checkout_passengers", provider)

        synthetic = web._validated_profile(web.ProfileInput(
            first_name="ТЕСТ", last_name="ПАССАЖИР", birthday="1990-01-01",
            sex="MALE", document_type="RUSSIAN_PASSPORT", document_number="0000000000",
            email="test@example.invalid", phone="+79990001122", storage_consent=True,
        ))
        await passenger_profile_store.save_profile_envelope(
            101, web.crypto.encrypt(web._pack_profiles({"primary": synthetic}), owner_id=101)
        )
        challenge = await pairing.start()
        if self_mode:
            await pairing.set_self_service_enabled(True, 990)
            assert await pairing.request_self_service(101)
        invite = await pairing.approve_for_owner_browser(challenge.approval_token, 101, self_service=self_mode)
        kwargs = dict(transport=httpx.ASGITransport(app=web.app), base_url=web.EXPECTED_ORIGIN,
                      headers={"Origin": web.EXPECTED_ORIGIN})
        domain = web.urlparse(web.EXPECTED_ORIGIN).hostname
        async with httpx.AsyncClient(**kwargs) as dot, httpx.AsyncClient(**kwargs) as owner:
            dot.cookies.set(web.ASSISTANT_COOKIE, challenge.browser_token, domain=domain)
            assert (await owner.post("/api/assistant/owner/redeem", json={"invitation": invite})).status_code == 200
            found = await dot.post("/api/assistant/rail-search", json={
                "origin": "Москва", "destination": "Смоленск", "departure_date": day,
                "train_number": "143Я", "car_number": "7", "seat_number": "14",
            })
            assert found.status_code == 200, found.text
            result = found.json()["quotes"][0]
            assert result["car_number"] == "07" and result["seat_number"] == "14"
            assert "offer_hash" not in result and "document" not in result
            ref = {"quote_id": result["quote_id"]}
            assert (await dot.post("/api/assistant/select", json=ref)).status_code == 200
            assert (await dot.post("/api/assistant/owner/quote", json=ref)).status_code == 403
            quoted = await owner.post("/api/assistant/owner/quote", json=ref)
            assert quoted.status_code == 200, quoted.text
            prepared = await owner.post("/api/assistant/owner/prepare", json={
                **ref, "profile_id": "primary", "expected_version": quoted.json()["profile_version"],
            })
            assert prepared.status_code == 200, prepared.text
            assert prepared.json()["review"]["last_name"] == "ПАССАЖИР"
            provider.assert_not_awaited()
            confirm = {**ref, "profile_id": "primary", "confirmed": True, "reviewed_full": True,
                       "confirmation_token": prepared.json()["confirmation_token"]}
            seats.return_value["cars"][0]["seats"] = []
            sold_out = await owner.post("/api/assistant/owner/confirm", json=confirm)
            assert sold_out.status_code == 409, sold_out.text
            provider.assert_not_awaited()
            seats.return_value["cars"][0]["seats"] = fixture()[1]["cars"][0]["seats"]
            # The carrier may rotate the offer ID, never the explicit seat or fare.
            rail["checkout_ref"]["offer_hash"] = "fresh-rail-reference"
            done = await owner.post("/api/assistant/owner/confirm", json=confirm)
            assert done.status_code == 200 and done.json() == {
                "ok": True, "state": "ready", "pay_url": pay, "expires_at": end,
            }, done.text
            assert (await owner.post("/api/assistant/owner/confirm", json=confirm)).status_code == 409
            provider.assert_awaited_once()
            kwargs = provider.await_args.kwargs
            assert "avia_offer" not in kwargs
            assert kwargs["rail_offer"]["car_number"] == "07"
            assert kwargs["rail_offer"]["seat_numbers"] == ["14"]
            assert kwargs["rail_offer"]["offer_hash"] == "fresh-rail-reference"
            assert kwargs["passengers"][0]["last_name"] == "ПАССАЖИР"
            assert (await dot.post("/api/assistant/receipt", json=ref)).json() == {
                "state": "ready", "pay_url": pay, "expires_at": end,
            }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reconnect_requires_a_fresh_private_approval(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    monkeypatch.setenv("ASSISTANT_PAIR_BOT_USERNAME", "Test_Atticket_Bot")
    monkeypatch.setattr(web, "_rate_limit", lambda *args: None)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reconnect.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        pairing = AssistantPairing(async_sessionmaker(engine, expire_on_commit=False))
        monkeypatch.setattr(web, "assistant_pairing", pairing)
        previous = await pairing.start()
        previous_invite = await pairing.approve_for_owner_browser(previous.approval_token, 101)
        kwargs = dict(transport=httpx.ASGITransport(app=web.app), base_url=web.EXPECTED_ORIGIN,
                      headers={"Origin": web.EXPECTED_ORIGIN})
        domain = urlsplit(web.EXPECTED_ORIGIN).hostname
        async with httpx.AsyncClient(**kwargs) as dot, httpx.AsyncClient(**kwargs) as owner:
            dot.cookies.set(web.ASSISTANT_COOKIE, previous.browser_token, domain=domain, path="/")
            assert (await owner.post("/api/assistant/owner/redeem", json={"invitation": previous_invite})).status_code == 200
            assert (await owner.post("/api/assistant/pair?reconnect=true", json={})).status_code == 403
            assert (await dot.post("/api/assistant/pair", json={})).status_code == 409
            dot.cookies.clear()
            dot.cookies.set(web.ASSISTANT_COOKIE, previous.browser_token, domain=domain, path="/")
            fresh = await dot.post("/api/assistant/pair?reconnect=true", json={})
            assert fresh.status_code == 200
            assert fresh.cookies.get(web.ASSISTANT_COOKIE) != previous.browser_token
            assert (await pairing.owner_for_checkout(fresh.cookies.get(web.ASSISTANT_COOKIE))) is None
            assert await pairing.owner_for_checkout(previous.browser_token) == 101
            challenge = parse_qs(urlsplit(fresh.json()["telegram_url"]).query)["start"][0]
            invitation = await pairing.approve_for_owner_browser(challenge.removeprefix("ap_"), 101)
            assert invitation
            assert (await owner.post("/api/assistant/owner/redeem", json={"invitation": invitation})).status_code == 200
            assert (await owner.post("/api/assistant/owner/redeem", json={"invitation": invitation})).status_code == 401
    finally:
        await engine.dispose()
