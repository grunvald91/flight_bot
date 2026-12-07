from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

import pytest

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

    async def test_guest_invite_is_single_use_and_never_grants_a_browser_without_confirmation(self):
        import asyncio
        token = await self.pairing.issue_guest_invite(100)
        one, two = await asyncio.gather(
            self.pairing.redeem_guest_invite(token, 200),
            self.pairing.redeem_guest_invite(token, 300),
        )
        self.assertNotEqual(one, two)
        guest, other = (200, 300) if one else (300, 200)
        self.assertFalse(await self.pairing.guest_allowed(100))
        self.assertTrue(await self.pairing.guest_allowed(guest))
        self.assertFalse(await self.pairing.guest_allowed(other))
        grant = await self.pairing.start()
        self.assertIsNone(await self.pairing.owner_for_checkout(grant.browser_token))
        self.assertIsNone(await self.pairing.approve_for_owner_browser(grant.approval_token, other, guest=True))
        self.assertIsNone(await self.pairing.approve_for_owner_browser(token, guest, guest=True))
        review = await self.pairing.approve_for_owner_browser(grant.approval_token, guest, guest=True)
        self.assertIsNotNone(review)
        self.assertEqual(await self.pairing.owner_for_checkout(grant.browser_token), guest)
        self.assertIsNone(await self.pairing.review_binding(grant.browser_token))
        owner_browser = await self.pairing.redeem_owner_invitation(review)
        self.assertEqual((await self.pairing.review_binding(owner_browser))[0], guest)
        other_grant = await self.pairing.start()
        self.assertTrue(await self.pairing.approve(other_grant.approval_token, other))
        self.assertTrue(await self.pairing.revoke_guest(guest))
        self.assertFalse(await self.pairing.guest_allowed(guest))
        self.assertIsNone(await self.pairing.review_binding(owner_browser))
        self.assertIsNone(await self.pairing.owner_for_checkout(grant.browser_token))
        self.assertEqual(await self.pairing.owner_for_checkout(other_grant.browser_token), other)

    async def test_guest_approval_expires_with_enrollment_not_fresh_14_days(self):
        from bot.services.assistant_pairing import GUEST_INVITATION_TTL
        stale = await self.pairing.issue_guest_invite(100)
        self.now += GUEST_INVITATION_TTL
        self.assertFalse(await self.pairing.redeem_guest_invite(stale, 200))
        token = await self.pairing.issue_guest_invite(100)
        self.assertTrue(await self.pairing.redeem_guest_invite(token, 200))
        self.now += GRANT_TTL - timedelta(minutes=1)
        grant = await self.pairing.start()
        review = await self.pairing.approve_for_owner_browser(grant.approval_token, 200, guest=True)
        self.assertIsNotNone(review)
        self.now += timedelta(minutes=1)
        self.assertIsNone(await self.pairing.owner_for_checkout(grant.browser_token))
        self.assertIsNone(await self.pairing.redeem_owner_invitation(review))
        self.assertFalse(await self.pairing.guest_allowed(200))


def test_dot_guide_button_is_in_more_and_explains_manual_confirmation(monkeypatch):
    from bot.handlers.common import _dot_guide
    from bot.keyboards.common_kb import DOT_CONNECT_BUTTON, more_menu_keyboard

    monkeypatch.delenv("ASSISTANT_GUEST_INVITES", raising=False)
    labels = [button.text for row in more_menu_keyboard().keyboard for button in row]
    assert labels.count(DOT_CONNECT_BUTTON) == 1
    guest_message, forbidden_control = _dot_guide(allowed=False)
    assert "Гостевое подключение пока закрыто" in guest_message
    assert "Фраза для Dot" in guest_message
    assert "Паспорт вводи только в защищённой форме" in guest_message
    assert "нажми «Разрешить»" in guest_message
    assert all(b.copy_text is not None for row in forbidden_control.inline_keyboard for b in row)
    own = next(b.copy_text.text for row in forbidden_control.inline_keyboard for b in row if b.text == "Копировать своё")
    for term in ("Docker Compose", "HTTPS", "AES-256-GCM", "ключи вне БД", "без паспортов", "после подтверждения", "вымышленных данных"):
        assert term in own
    assert own in guest_message
    assert "прямой интеграции пока нет" in guest_message
    assert "отзыв доступа" in guest_message
    assert "оплата вручную" in guest_message
    assert len(forbidden_control.inline_keyboard[-1])==2
    assert all(len(b.copy_text.text)<=256 for b in forbidden_control.inline_keyboard[-1])
    _, admin_control = _dot_guide(allowed=True, issue=True)
    assert admin_control.inline_keyboard[0][0].callback_data == "assistant:issue_guest"


def test_guest_enabled_requires_flags_and_an_https_privacy_notice(monkeypatch):
    from bot.services.assistant_pairing import guest_invites_enabled

    monkeypatch.delenv("ASSISTANT_PAIR_BOT_USERNAME", raising=False)
    monkeypatch.setenv("ASSISTANT_GUEST_INVITES", "1")
    assert not guest_invites_enabled()
    monkeypatch.setenv("ASSISTANT_PAIR_BOT_USERNAME", "Test_Atticket_Bot")
    monkeypatch.setenv("ASSISTANT_GUEST_PRIVACY_URL", "http://example.invalid/privacy")
    assert not guest_invites_enabled()
    monkeypatch.setenv("ASSISTANT_GUEST_PRIVACY_URL", "https://example.invalid/privacy")
    assert guest_invites_enabled()
    monkeypatch.delenv("ASSISTANT_GUEST_INVITES")
    assert not guest_invites_enabled()


@pytest.mark.asyncio
async def test_guest_tg_start_uses_verified_private_identity_and_is_disabled_by_default(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot.handlers import common

    record = AsyncMock(return_value=True)
    help_message = AsyncMock()
    monkeypatch.setattr(common.assistant_pairing, "redeem_guest_invite", record)
    monkeypatch.setattr(common, "show_dot_guide", help_message)
    monkeypatch.setenv("ASSISTANT_PAIR_BOT_USERNAME", "Test_Atticket_Bot")
    monkeypatch.delenv("ASSISTANT_GUEST_INVITES", raising=False)
    reply = AsyncMock()
    user = SimpleNamespace(id=200)
    private = SimpleNamespace(chat=SimpleNamespace(type="private", id=200), from_user=user, answer=reply)
    await common._start_guest_invitation(private, "a" * 32)
    record.assert_not_awaited()
    help_message.assert_not_awaited()
    assert "недоступно" in reply.await_args.args[0]

    monkeypatch.setenv("ASSISTANT_GUEST_INVITES", "1")
    monkeypatch.setenv("ASSISTANT_GUEST_PRIVACY_URL", "https://example.invalid/privacy")
    group = SimpleNamespace(chat=SimpleNamespace(type="group", id=200), from_user=user, answer=AsyncMock())
    await common._start_guest_invitation(group, "a" * 32)
    record.assert_not_awaited()
    group.answer.assert_not_awaited()
    await common._start_guest_invitation(private, "a" * 32)
    record.assert_awaited_once_with("a" * 32, 200)
    help_message.assert_awaited_once_with(private)


@pytest.mark.asyncio
async def test_self_service_switch_off_revokes_only_automatic_links(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'self-service.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        pairing = AssistantPairing(sessions)
        other_process = AssistantPairing(sessions)
        assert not await pairing.self_service_enabled()
        assert not await pairing.request_self_service(100)
        challenge = await pairing.start()
        assert not await pairing.approve_for_owner_browser(challenge.approval_token, 100, self_service=True)
        await pairing.set_self_service_enabled(True, 999)
        assert await other_process.self_service_enabled()
        assert await other_process.request_self_service(100)
        assert not await pairing.self_service_allowed(200)
        assert not await pairing.approve_for_owner_browser(challenge.approval_token, 200, self_service=True)
        invite = await pairing.approve_for_owner_browser(challenge.approval_token, 100, self_service=True)
        owner = await pairing.redeem_owner_invitation(invite)
        assert (await pairing.review_binding(owner))[0] == 100
        assert await other_process.owner_for_checkout(challenge.browser_token) == 100
        legacy = await pairing.start()
        assert await pairing.approve(legacy.approval_token, 999)
        await other_process.set_self_service_enabled(False, 999)
        assert not await pairing.request_self_service(100)
        assert not await pairing.owner_for_checkout(challenge.browser_token)
        assert not await pairing.review_binding(owner)
        assert await pairing.owner_for_checkout(legacy.browser_token) == 999
        await pairing.set_self_service_enabled(True, 999)
        assert await pairing.request_self_service(100)
        assert not await pairing.owner_for_checkout(challenge.browser_token)
    finally:
        await engine.dispose()


def test_self_service_buttons_show_only_for_open_mode_and_owner_settings(monkeypatch):
    from bot.handlers.common import _dot_guide
    from bot.handlers.settings import _settings_keyboard

    monkeypatch.delenv("ASSISTANT_GUEST_INVITES", raising=False)
    assert all(b.copy_text is not None for row in _dot_guide(allowed=False)[1].inline_keyboard for b in row)
    text, markup = _dot_guide(allowed=False, self_open=True)
    assert "Получить ссылку для Dot" in text
    assert markup.inline_keyboard[0][0].callback_data == "assistant:self_request"
    assert markup.inline_keyboard[1][0].url.endswith("/privacy")
    def callbacks(manager):
        return {button.callback_data for row in _settings_keyboard(dot_access=manager).inline_keyboard for button in row}
    assert "assistant:self_settings" not in callbacks(False)
    assert "assistant:self_settings" in callbacks(True)


@pytest.mark.asyncio
async def test_owner_button_rejects_nonowner_and_stale_enable(monkeypatch):
    from datetime import timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from aiogram.types import Chat, Message
    from bot.handlers import admin, common

    monkeypatch.setattr(admin, "ADMIN_IDS", {999})
    monkeypatch.setenv("ASSISTANT_PAIR_BOT_USERNAME", "Test_Atticket_Bot")
    flip = AsyncMock()
    monkeypatch.setattr(common.assistant_pairing, "set_self_service_enabled", flip)
    monkeypatch.setattr(common, "_show_dot_access_settings", AsyncMock())
    state_data = {}

    async def patch(**changes):
        state_data.update(changes)

    async def state_read():
        return dict(state_data)

    def cb(identity, command):
        return SimpleNamespace(
            message=Message(message_id=7, chat=Chat(id=identity, type="private"), date=datetime.now(timezone.utc)),
            from_user=SimpleNamespace(id=identity), data="assistant:" + command, answer=AsyncMock(),
        )

    state = SimpleNamespace(get_data=state_read, update_data=patch)
    await common.manage_dot_self_service(cb(500, "self_enable"), state)
    await common.manage_dot_self_service(cb(999, "self_enable"), state)
    flip.assert_not_awaited()
    await common.manage_dot_self_service(cb(999, "self_preview"), state)
    flip.assert_not_awaited()
    await common.manage_dot_self_service(cb(999, "self_enable"), state)
    flip.assert_awaited_once_with(True, 999)
    await common.manage_dot_self_service(cb(999, "self_enable"), state)
    assert flip.await_count == 1
    await common.manage_dot_self_service(cb(999, "self_disable"), state)
    flip.assert_awaited_with(False, 999)
