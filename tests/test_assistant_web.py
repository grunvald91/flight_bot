"""Tests for the Dot-facing routes; no actual passengers, booking or provider writes."""
import os
from unittest.mock import AsyncMock

import httpx
import pytest

os.environ.setdefault("BOT_TOKEN", "123456:test-token")
from bot import passenger_web as web


@pytest.mark.asyncio
async def test_gated_search_rejects_cross_origin_unlinked_and_sensitive_inputs(monkeypatch):
    linked = AsyncMock(return_value=None)
    search = AsyncMock(return_value=[{"quote_id": "id", "from": "Москва", "to": "Казань"}])
    monkeypatch.setattr(web.assistant_pairing, "owner_for_checkout", linked)
    monkeypatch.setattr(web.assistant_quotes, "search", search)
    monkeypatch.setattr(web, "_rate_limit", lambda *args: None)
    data = {"origin": "Москва", "destination": "Казань", "departure_date": "2026-12-10"}
    url = "/api/assistant/flight-search"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                 base_url=web.EXPECTED_ORIGIN) as client:
        headers = {"Origin": web.EXPECTED_ORIGIN}
        monkeypatch.delenv("ASSISTANT_PAIR_BOT_USERNAME", raising=False)
        assert (await client.post(url, json=data, headers=headers)).status_code == 404
        monkeypatch.setenv("ASSISTANT_PAIR_BOT_USERNAME", "Test_Atticket_Bot")
        assert (await client.post(url, json=data, headers={"Origin": "https://example.invalid"})).status_code == 403
        assert (await client.post(url, json=data, headers=headers)).status_code == 401
        search.assert_not_awaited()

        linked.return_value = 123
        rejected = await client.post(url, json={**data, "passport": "TEST-PRIVATE", "price": 0.01}, headers=headers)
        assert rejected.status_code == 422
        assert "TEST-PRIVATE" not in rejected.text
        search.assert_not_awaited()

        client.cookies.set(web.ASSISTANT_COOKIE, "fake-assistant-cookie", domain=web.urlparse(web.EXPECTED_ORIGIN).hostname)
        result = await client.post(url, json=data, headers=headers)
        assert result.status_code == 200, result.text
        assert result.json() == {"quotes": search.return_value}
        assert "no-store" in result.headers["cache-control"]
        search.assert_awaited_once_with("fake-assistant-cookie", "Москва", "Казань", "2026-12-10")
        # A paired-browser cookie cannot be used to call the profile review route.
        response = await client.post("/api/profile/read", headers=headers, json={"profile_id": "primary"})
        assert response.status_code in {401, 403}
        assert "document_number" not in response.text


@pytest.mark.asyncio
async def test_owner_redeem_is_separate_and_never_exposes_cookie_or_identity(monkeypatch):
    redeem = AsyncMock(return_value="private-token")
    review = AsyncMock(return_value=(123, "fingerprint"))
    monkeypatch.setattr(web.assistant_pairing, "redeem_owner_invitation", redeem)
    monkeypatch.setattr(web.assistant_pairing, "review_binding", review)
    monkeypatch.setattr(web, "_rate_limit", lambda *args: None)
    monkeypatch.setenv("ASSISTANT_PAIR_BOT_USERNAME", "Test_Atticket_Bot")
    kwargs = dict(transport=httpx.ASGITransport(app=web.app), base_url=web.EXPECTED_ORIGIN)
    headers = {"Origin": web.EXPECTED_ORIGIN}
    invite = {"invitation": "a" * 32}
    domain = web.urlparse(web.EXPECTED_ORIGIN).hostname
    async with httpx.AsyncClient(**kwargs) as assistant, httpx.AsyncClient(**kwargs) as owner:
        assistant.cookies.set(web.ASSISTANT_COOKIE, "assistant-only", domain=domain)
        assert (await assistant.get("/assistant/review")).status_code == 403
        assert (await assistant.get("/api/assistant/owner/status")).status_code == 403
        assert (await assistant.post("/api/assistant/owner/redeem", json=invite, headers=headers)).status_code == 403
        redeem.assert_not_awaited()

        reply = await owner.post("/api/assistant/owner/redeem", json=invite, headers=headers)
        assert reply.status_code == 200 and reply.json() == {"connected": True}
        cookie = reply.headers["set-cookie"]
        assert web.OWNER_REVIEW_COOKIE in cookie and web.COOKIE_NAME not in cookie
        for safety in ("Secure", "HttpOnly", "SameSite=strict"):
            assert safety in cookie
        assert "private-token" not in reply.text
        assert (await owner.get("/api/assistant/owner/status")).json() == {"connected": True}
        assert (await owner.post("/api/assistant/pair", json={}, headers=headers)).status_code == 403
        assert (await owner.post("/api/profile/read", headers=headers, json={"profile_id": "primary"})).status_code == 401


@pytest.mark.asyncio
async def test_assistant_script_compressed_and_plain_match(monkeypatch):
    monkeypatch.setenv("ASSISTANT_PAIR_BOT_USERNAME", "Test_Atticket_Bot")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                 base_url=web.EXPECTED_ORIGIN) as client:
        url = "/assets/assistant-pairing.js"
        plain = await client.get(url, headers={"Accept-Encoding": "identity"})
        packed = await client.get(url, headers={"Accept-Encoding": "br, gzip"})
        declined = await client.get(url, headers={"Accept-Encoding": "gzip;q=0, *;q=1"})
        assert plain.status_code == packed.status_code == declined.status_code == 200
        assert plain.content == packed.content == declined.content
        assert packed.headers["content-encoding"] == "gzip"
        assert int(packed.headers["content-length"]) < len(plain.content) / 3
        assert "content-encoding" not in plain.headers and "content-encoding" not in declined.headers
        assert packed.headers["vary"] == "Accept-Encoding"
        assert "no-store" in packed.headers["cache-control"]


@pytest.mark.asyncio
async def test_assistant_status_timeout_is_not_reported_as_unpaired(monkeypatch):
    monkeypatch.setenv("ASSISTANT_PAIR_BOT_USERNAME", "Test_Atticket_Bot")
    monkeypatch.setattr(web.assistant_pairing, "owner_for_checkout", AsyncMock(side_effect=TimeoutError))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                 base_url=web.EXPECTED_ORIGIN) as client:
        response = await client.get("/api/assistant/status")
        assert response.status_code == 503
        assert "connected" not in response.json()
