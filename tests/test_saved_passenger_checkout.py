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
    data.update(overrides)
    return web._validated_profile(web.ProfileInput(**data))


def test_saved_profile_checkout_without_reentering_data(monkeypatch):
    profile = saved_profile()
    ref = dict(offer_hash="synthetic", departure_geo_city_id=1, arrival_geo_city_id=2,
               departure_at="2090-10-01T10:00:00+03:00")
    summary = dict(from_="A", to="B", price_amount=100, departure_at=ref["departure_at"])
    summary["from"] = summary.pop("from_")
    summary["segments"] = [{"from":"A","to":"B","flight":"TEST1","departure_at":ref["departure_at"]}]
    session = {"purpose":"booking","checkout_state":"DRAFT","telegram_id":123,
               "launch_id":456,"payload":{"checkout_ref":ref,"offer_summary":summary}}
    monkeypatch.setattr(web, "_session", AsyncMock(return_value=session))
    monkeypatch.setattr(web, "_load_profile", AsyncMock(return_value=(profile, 1)))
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
            response = await client.post("/api/booking/prepare", json={"profile_id":"primary","review_full":True,"expected_version":1})
            assert response.status_code == 200, response.text
            assert response.json()["review"]["document_number"] == profile["passenger"]["document"]["number"]
            token = response.json()["confirmation_token"]
            provider.assert_not_awaited()
            payload = {"confirmed":True,"reviewed_full":True,"profile_id":"primary","confirmation_token":token}
            # Stale profile version must never reach the provider.
            web._load_profile.return_value = (profile, 2)
            response = await client.post("/api/booking/confirm", json=payload)
            assert response.status_code == 409
            provider.assert_not_awaited()
            web._load_profile.return_value = (profile, 1)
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
            provider.assert_awaited_once_with(passengers=[profile["passenger"]],
                customer=profile["customer"], avia_offer=ref)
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
