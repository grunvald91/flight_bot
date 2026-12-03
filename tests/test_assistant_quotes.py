from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.services.assistant_pairing import AssistantPairing
from bot.services.assistant_quotes import AssistantQuotes, QUOTE_TTL, normalize_offer
from database.models import Base


def offer():
    start = "2026-12-10T09:05:00+03:00"
    end = "2026-12-10T10:35:00+03:00"
    return {
        "price": {"amount": 4800, "currency": "RUB"},
        "checkout_ref": {
            "offer_hash": "opaque-private-provider-ref",
            "departure_geo_city_id": "id-mow",
            "arrival_geo_city_id": "id-led",
            "departure_at": start,
            "passengers_full": 1,
            "passport": "should-not-leave-provider-response",
        },
        "legs": [{"segments": [{"from": "Москва", "to": "Санкт-Петербург",
            "flight_number": "SU-42", "departure_at": start, "arrival_at": end}]}],
    }


class AssistantQuotesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.temp.name) / 'test.db'}")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.now = datetime(2026, 12, 3)
        self.pairing = AssistantPairing(self.sessions, clock=lambda: self.now)
        self.calls = []
        self.quotes = AssistantQuotes(self.sessions, self.provider, clock=lambda: self.now)
        self.browser = await self.pairing.start()
        self.args = ("Москва", "Санкт-Петербург", "2026-12-10")

    async def provider(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return {"offers": [offer()]}

    async def approve(self, owner=101):
        self.assertTrue(await self.pairing.approve(self.browser.approval_token, owner))

    async def test_unpaired_cannot_call_provider(self):
        with self.assertRaises(PermissionError):
            await self.quotes.search(self.browser.browser_token, *self.args)
        self.assertEqual(self.calls, [])

    async def test_public_quote_only_returns_trip_facts_and_generated_id(self):
        await self.approve()
        quote, = await self.quotes.search(self.browser.browser_token, *self.args)
        self.assertEqual(self.calls[0][1]["adults"], 1)
        self.assertEqual(quote["price_amount"], "4800")
        self.assertEqual(quote["segments"][0]["flight"], "SU-42")
        public = json.dumps(quote)
        for marker in ("opaque-private-provider-ref", "should-not-leave-provider-response", "id-mow"):
            self.assertNotIn(marker, public)
        server = await self.quotes.for_checkout(self.browser.browser_token, quote["quote_id"])
        self.assertEqual(server["checkout_ref"]["offer_hash"], "opaque-private-provider-ref")
        self.assertNotIn("passport", server["checkout_ref"])

    async def test_quote_bound_to_exact_browser_even_for_same_owner(self):
        await self.approve()
        quote, = await self.quotes.search(self.browser.browser_token, *self.args)
        for owner in (101, 202):
            other = await self.pairing.start()
            self.assertTrue(await self.pairing.approve(other.approval_token, owner))
            self.assertIsNone(await self.quotes.for_checkout(other.browser_token, quote["quote_id"]))

    async def test_revocation_disallows_search_and_existing_quote(self):
        await self.approve()
        quote, = await self.quotes.search(self.browser.browser_token, *self.args)
        await self.pairing.revoke_owner(101)
        self.assertIsNone(await self.quotes.for_checkout(self.browser.browser_token, quote["quote_id"]))
        with self.assertRaises(PermissionError):
            await self.quotes.search(self.browser.browser_token, *self.args)

    async def test_revocation_during_provider_call_returns_nothing(self):
        await self.approve()

        async def revoked(*args, **kwargs):
            await self.pairing.revoke_owner(101)
            return {"offers": [offer()]}

        self.quotes.search_avia = revoked
        with self.assertRaises(PermissionError):
            await self.quotes.search(self.browser.browser_token, *self.args)

    async def test_stale_quote_cannot_checkout(self):
        await self.approve()
        quote, = await self.quotes.search(self.browser.browser_token, *self.args)
        self.now += QUOTE_TTL
        self.assertIsNone(await self.quotes.for_checkout(self.browser.browser_token, quote["quote_id"]))

    async def test_invalid_queries_not_sent(self):
        await self.approve()
        for args in (("Москва", "Москва", "2026-12-10"), ("Alice@x", "Брест", "2026-12-10"),
                     ("Москва", "Брест", "2026-01-01"), ("Москва", "Брест", "20261210")):
            with self.assertRaises(ValueError):
                await self.quotes.search(self.browser.browser_token, *args)
        self.assertEqual(self.calls, [])

    async def test_drops_wrong_party_date_or_separate_tickets_and_bad_prices(self):
        cases = []
        for field, value in (("passengers_full", 2), ("passengers_full", True),
                             ("passengers_child", 1), ("checkout_parts", [{}])):
            obj = offer()
            obj["checkout_ref"][field] = value
            cases.append(obj)
        for amount in ("NaN", "-10", "Infinity"):
            obj = offer()
            obj["price"]["amount"] = amount
            cases.append(obj)
        for obj in cases:
            with self.assertRaises(ValueError):
                normalize_offer(obj, self.args[2])
        with self.assertRaises(ValueError):
            normalize_offer(offer(), "2026-12-11")
