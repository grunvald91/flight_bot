import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from bot.handlers.tutu import _carousel_keyboard, _format_offer, _sort_offers
from bot.services.tutu_mcp import CheckoutRefCache, SearchResultCache, _decode_tool_result


class TutuMCPTests(unittest.TestCase):
    def test_decodes_nested_result(self):
        result = SimpleNamespace(
            isError=False,
            content=[SimpleNamespace(text=json.dumps({"result": json.dumps({"offers": [{"offer_id": "x"}]})}))],
        )
        self.assertEqual(_decode_tool_result(result)["offers"][0]["offer_id"], "x")

    def test_decodes_structured_checkout_result(self):
        result = SimpleNamespace(isError=False, structuredContent={"result": {"pay_url": "https://www.tutu.ru/synthetic"}}, content=[])
        self.assertEqual(_decode_tool_result(result)["pay_url"], "https://www.tutu.ru/synthetic")

    def test_nested_error_and_non_object_are_not_success(self):
        for nested in ({"error": "synthetic"}, ["synthetic"]):
            result = SimpleNamespace(isError=False, structuredContent={"result": nested}, content=[])
            with self.assertRaises(RuntimeError):
                _decode_tool_result(result)

    def test_checkout_cache_expires(self):
        cache = CheckoutRefCache(ttl_seconds=10)
        with patch("bot.services.tutu_mcp.time.monotonic", return_value=100):
            key = cache.put({"transport": "avia"})
        with patch("bot.services.tutu_mcp.time.monotonic", return_value=105):
            self.assertEqual(cache.get(key)["transport"], "avia")
        with patch("bot.services.tutu_mcp.time.monotonic", return_value=111):
            self.assertIsNone(cache.get(key))

    def test_search_cache_expires(self):
        cache = SearchResultCache(ttl_seconds=10)
        with patch("bot.services.tutu_mcp.time.monotonic", return_value=100):
            key = cache.put({"offers": [1, 2]})
        with patch("bot.services.tutu_mcp.time.monotonic", return_value=105):
            self.assertEqual(cache.get(key)["offers"], [1, 2])
        with patch("bot.services.tutu_mcp.time.monotonic", return_value=111):
            self.assertIsNone(cache.get(key))

    def test_sort_modes_and_carousel_callbacks(self):
        offers = [
            {"offer_id": "exp-direct", "price": {"amount": 200}, "legs": [{"segments": [{"voyage_no":"TEST1"}]}]},
            {"offer_id": "cheap-stop", "price": {"amount": 100}, "legs": [{"segments": [{"voyage_no":"TEST1"}, {"voyage_no":"TEST2"}]}]},
            {"offer_id": "cheap-direct", "price": {"amount": 100}, "legs": [{"segments": [{"voyage_no":"TEST1"}]}]},
        ]
        self.assertEqual(
            [x["offer_id"] for x in _sort_offers(offers, "price")],
            ["cheap-direct", "cheap-stop", "exp-direct"],
        )
        self.assertEqual(
            [x["offer_id"] for x in _sort_offers(offers, "stops")],
            ["cheap-direct", "exp-direct", "cheap-stop"],
        )
        markup = _carousel_keyboard("abcdefghij", _sort_offers(offers, "price"), 1, "price")
        callbacks = [button.callback_data for row in markup.inline_keyboard for button in row if button.callback_data]
        self.assertTrue(any(value.startswith("tutupage:") for value in callbacks))
        self.assertTrue(any(value.startswith("tutusort:") for value in callbacks))
        self.assertTrue(all(len(value.encode()) <= 64 for value in callbacks))

    def test_offer_format_includes_grounded_fare_data(self):
        offer = {
            "price": {"amount": 6866.01, "currency": "RUB"},
            "duration_min": 220,
            "carriers": ["Победа"],
            "departure_at": "2026-10-01T18:30:00+03:00",
            "arrival_at": "2026-10-01T22:10:00+03:00",
            "legs": [{
                "from": "Москва — Шереметьево (SVO), терм. D",
                "to": "Сочи, AER",
                "segments": [{"voyage_no": "DP-6949"}],
            }],
            "variants": [{"conditions": {
                "fare_family": "Базовый",
                "baggage": {"kg": 0, "pieces": 0},
                "cabin_baggage": {"kg": None, "pieces": 1, "dimensions": "36 × 30 × 27"},
                "refundable": False,
                "changeable": False,
            }}],
        }
        text = _format_offer(offer)
        self.assertIn("6 866 руб.", text)
        self.assertIn("DP-6949", text)
        self.assertIn("Шереметьево (SVO)", text)
        self.assertIn("без багажа", text)
        self.assertIn("невозвратный", text)


if __name__ == "__main__":
    unittest.main()


def test_registration_preflight_never_calls_write_on_invalid_schema():
    import asyncio
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock
    import pytest
    from bot.services import tutu_mcp as module

    @asynccontextmanager
    async def transport(_url):
        yield None, None, None

    for tools in ([], [SimpleNamespace(name="register_checkout_passengers",
                                        inputSchema={"type":"object", "required":["missing"]})]):
        session = SimpleNamespace(initialize=AsyncMock(), list_tools=AsyncMock(return_value=SimpleNamespace(tools=tools)),
                                  call_tool=AsyncMock())
        @asynccontextmanager
        async def client(*args):
            yield session
        with patch.object(module, "streamable_http_client", transport), patch.object(module, "ClientSession", client):
            with pytest.raises(module.CheckoutNotSent):
                asyncio.run(module.TutuMCPClient().register_checkout_passengers(
                    passengers=[], customer={}, avia_offer={"offer_hash":"synthetic"}))
        session.call_tool.assert_not_awaited()


def test_registration_post_invocation_error_is_not_definite():
    import asyncio
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock
    import pytest
    from bot.services import tutu_mcp as module

    @asynccontextmanager
    async def transport(_url):
        yield None, None, None

    session = SimpleNamespace(initialize=AsyncMock(),
                              list_tools=AsyncMock(return_value=SimpleNamespace(tools=[
                                  SimpleNamespace(name="register_checkout_passengers", inputSchema={"type":"object"})])),
                              call_tool=AsyncMock(side_effect=RuntimeError("synthetic transport failure")))
    @asynccontextmanager
    async def client(*args):
        yield session
    with patch.object(module, "streamable_http_client", transport), patch.object(module, "ClientSession", client):
        with pytest.raises(RuntimeError) as error:
            asyncio.run(module.TutuMCPClient().register_checkout_passengers(
                passengers=[], customer={}, avia_offer={"offer_hash":"synthetic"}))
        assert not isinstance(error.value, module.CheckoutNotSent)
    session.call_tool.assert_awaited_once()


def test_checkout_decode_error_categories_do_not_expose_provider_text():
    import pytest
    from bot.services.tutu_mcp import TutuResponseError
    cases = [
        (SimpleNamespace(isError=True,content=[SimpleNamespace(text="sensitive synthetic")]), "tool_error"),
        (SimpleNamespace(isError=False,content=[SimpleNamespace(text="sensitive synthetic")]), "invalid_json"),
        (SimpleNamespace(isError=False,structuredContent={"error":"sensitive synthetic"},content=[]), "payload_error"),
        (SimpleNamespace(isError=False,structuredContent={"result":{"error":"sensitive synthetic"}},content=[]), "nested_error"),
    ]
    for result, category in cases:
        with pytest.raises(TutuResponseError) as error:
            _decode_tool_result(result)
        assert str(error.value) == category


def test_public_search_preserves_disambiguation_error():
    import pytest
    result = SimpleNamespace(isError=True,content=[SimpleNamespace(text="could not resolve synthetic place")])
    with pytest.raises(RuntimeError, match="could not resolve synthetic place"):
        _decode_tool_result(result, sensitive=False)
