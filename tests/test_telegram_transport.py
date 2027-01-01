import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiogram.client.session.aiohttp import AiohttpSession

from bot.telegram_transport import telegram_proxy_url
from bot.widgets.browse import _api


def test_proxy_policy_fails_closed(monkeypatch):
    monkeypatch.setenv("FLIGHT_REQUIRE_TELEGRAM_PROXY", "1")
    monkeypatch.delenv("TELEGRAM_PROXY_URL", raising=False)
    with pytest.raises(RuntimeError, match="required"):
        telegram_proxy_url()
    monkeypatch.setenv("TELEGRAM_PROXY_URL", "http://u:p@127.0.0.1:9999")
    with pytest.raises(RuntimeError, match="invalid"):
        telegram_proxy_url()
    monkeypatch.setenv("TELEGRAM_PROXY_URL", "http://u:p@127.0.0.1:8891")
    assert telegram_proxy_url() == "http://u:p@127.0.0.1:8891"


def test_both_transports_consume_configured_proxy(monkeypatch):
    proxy = "http://u:p@127.0.0.1:8891"
    monkeypatch.setenv("TELEGRAM_PROXY_URL", proxy)
    class FakeResponse:
        status = 200
        async def json(self, **kwargs):
            return {"ok": True}
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        def post(self, url, **kwargs):
            assert url.startswith("https://api.telegram.org/bot123456:synthetic_test_only/")
            assert kwargs["proxy"] == proxy
            return FakeResponse()
    async def exercise():
        session = AiohttpSession(proxy=telegram_proxy_url())
        assert session.proxy == proxy
        await session.close()
        with patch("aiohttp.ClientSession", FakeSession):
            assert (await _api(SimpleNamespace(token="123456:synthetic_test_only"), "sendWidget", {}))["ok"]
    asyncio.run(exercise())
