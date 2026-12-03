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
