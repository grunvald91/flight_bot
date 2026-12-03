from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.services.assistant_pairing import AssistantPairing, APPROVAL_TTL, GRANT_TTL
from database.models import AssistantBrowserGrant, Base


class AssistantPairingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.temp.name) / 'test.db'}")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.now = datetime(2026, 12, 3)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.pairing = AssistantPairing(self.sessions, clock=lambda: self.now)

    async def test_tokens_are_separate_and_only_digests_are_stored(self):
        challenge = await self.pairing.start()
        self.assertNotEqual(challenge.approval_token, challenge.browser_token)
        async with self.sessions() as s:
            row = await s.scalar(select(AssistantBrowserGrant))
            for token in (challenge.approval_token, challenge.browser_token):
                self.assertNotIn(token, (row.approval_hash, row.browser_hash))
            self.assertIsNone(row.telegram_id)

    async def test_only_explicit_owner_binding_enables_checkout(self):
        grant = await self.pairing.start()
        self.assertEqual(await self.pairing.approval_preview(grant.approval_token), grant.display_code)
        self.assertIsNone(await self.pairing.owner_for_checkout(grant.browser_token))
        self.assertFalse(await self.pairing.approve(grant.browser_token, 100))
        self.assertTrue(await self.pairing.approve(grant.approval_token, 100))
        self.assertEqual(await self.pairing.owner_for_checkout(grant.browser_token), 100)
        self.assertIsNone(await self.pairing.owner_for_checkout(grant.approval_token))
        self.assertIsNone(await self.pairing.approval_preview(grant.approval_token))
        self.assertFalse(await self.pairing.approve(grant.approval_token, 200))

    async def test_pending_expiration(self):
        grant = await self.pairing.start()
        self.now += APPROVAL_TTL
        self.assertFalse(await self.pairing.approve(grant.approval_token, 100))
        self.assertIsNone(await self.pairing.approval_preview(grant.approval_token))

    async def test_active_expiration(self):
        grant = await self.pairing.start()
        self.assertTrue(await self.pairing.approve(grant.approval_token, 100))
        self.now += GRANT_TTL
        self.assertIsNone(await self.pairing.owner_for_checkout(grant.browser_token))

    async def test_revoke_only_the_owner(self):
        left = await self.pairing.start()
        right = await self.pairing.start()
        self.assertTrue(await self.pairing.approve(left.approval_token, 100))
        self.assertTrue(await self.pairing.approve(right.approval_token, 200))
        self.assertEqual(await self.pairing.revoke_owner(100), 1)
        self.assertIsNone(await self.pairing.owner_for_checkout(left.browser_token))
        self.assertEqual(await self.pairing.owner_for_checkout(right.browser_token), 200)

    async def test_invalid_inputs_do_not_link(self):
        for token in ("", "a" * 10_000, "." * 32):
            self.assertIsNone(await self.pairing.owner_for_checkout(token))
            self.assertFalse(await self.pairing.approve(token, 100))
        grant = await self.pairing.start()
        self.assertFalse(await self.pairing.approve(grant.approval_token, 0))
        self.assertFalse(await self.pairing.approve(grant.approval_token, True))

    async def test_concurrent_confirmation_cannot_rebind(self):
        import asyncio
        grant = await self.pairing.start()
        outcomes = await asyncio.gather(
            self.pairing.approve(grant.approval_token, 100),
            self.pairing.approve(grant.approval_token, 200),
        )
        self.assertEqual(outcomes.count(True), 1)
        self.assertEqual(await self.pairing.owner_for_checkout(grant.browser_token), (100, 200)[outcomes.index(True)])

    async def test_owner_session_uses_separate_private_one_time_invitation(self):
        grant = await self.pairing.start()
        self.assertIsNone(await self.pairing.redeem_owner_invitation(grant.approval_token))
        invitation = await self.pairing.approve_for_owner_browser(grant.approval_token, 100)
        self.assertIsNotNone(invitation)
        self.assertIsNone(await self.pairing.review_binding(grant.browser_token))
        self.assertIsNone(await self.pairing.review_binding(invitation))
        owner_browser = await self.pairing.redeem_owner_invitation(invitation)
        self.assertIsNotNone(owner_browser)
        self.assertEqual((await self.pairing.review_binding(owner_browser))[0], 100)
        self.assertIsNone(await self.pairing.owner_for_checkout(owner_browser))
        self.assertIsNone(await self.pairing.redeem_owner_invitation(invitation))
        await self.pairing.revoke_owner(100)
        self.assertIsNone(await self.pairing.review_binding(owner_browser))

    async def test_owner_invitation_expires_and_cannot_redeem_after_revocation(self):
        from bot.services.assistant_pairing import OWNER_INVITATION_TTL
        first = await self.pairing.start()
        expired = await self.pairing.approve_for_owner_browser(first.approval_token, 100)
        self.now += OWNER_INVITATION_TTL
        self.assertIsNone(await self.pairing.redeem_owner_invitation(expired))
        second = await self.pairing.start()
        revoked = await self.pairing.approve_for_owner_browser(second.approval_token, 100)
        await self.pairing.revoke_owner(100)
        self.assertIsNone(await self.pairing.redeem_owner_invitation(revoked))

    async def test_owner_invitation_has_single_winner_even_on_concurrent_redeem(self):
        import asyncio
        grant = await self.pairing.start()
        invitation = await self.pairing.approve_for_owner_browser(grant.approval_token, 100)
        outcomes = await asyncio.gather(
            self.pairing.redeem_owner_invitation(invitation),
            self.pairing.redeem_owner_invitation(invitation),
        )
        self.assertEqual(outcomes.count(None), 1)
