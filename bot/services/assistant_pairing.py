"""Owner-approved, revocable browser grants limited to passenger checkout."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
import re
import secrets
from urllib.parse import urlparse

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from database.models import (
    AssistantBrowserGrant, AssistantFlightQuote, AssistantGuestInvitation, AssistantOwnerReviewGrant,
    AssistantSelfServiceEnrollment, AssistantSelfServiceSetting,
)

APPROVAL_TTL = timedelta(minutes=5)
GRANT_TTL = timedelta(days=14)
OWNER_INVITATION_TTL = timedelta(minutes=10)
GUEST_INVITATION_TTL = timedelta(hours=24)
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
_SCOPE = "prepare_passenger_checkout"
_SELF_SCOPE = "self_service_passenger_checkout"
_SELF_SETTING_ID = 1


@dataclass(frozen=True)
class PairingChallenge:
    browser_token: str = field(repr=False)
    approval_token: str = field(repr=False)
    display_code: str


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _token() -> str:
    return secrets.token_urlsafe(24)


def _digest(purpose: str, raw: str) -> str:
    return sha256(f"assistant-grant:v1:{purpose}:{raw}".encode("ascii")).hexdigest()


def _valid(raw: str) -> bool:
    return isinstance(raw, str) and bool(_TOKEN.fullmatch(raw))


def _code(approval_token: str) -> str:
    value = int(_digest("display", approval_token)[:16], 16)
    return f"{value % 1_000_000:06d}"


def _self_service_enabled_condition():
    return select(AssistantSelfServiceSetting.id).where(
        AssistantSelfServiceSetting.id == _SELF_SETTING_ID,
        AssistantSelfServiceSetting.enabled.is_(True),
    ).exists()


def checkout_scope_condition(now):
    enrollment = select(AssistantSelfServiceEnrollment.telegram_id).where(
        AssistantSelfServiceEnrollment.telegram_id == AssistantBrowserGrant.telegram_id,
        AssistantSelfServiceEnrollment.expires_at > now,
    ).correlate(AssistantBrowserGrant).exists()
    return or_(AssistantBrowserGrant.scope == _SCOPE, and_(
        AssistantBrowserGrant.scope == _SELF_SCOPE, _self_service_enabled_condition(), enrollment,
    ))


def _insert_for(session):
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return pg_insert
    if dialect == "sqlite":
        return sqlite_insert
    raise RuntimeError("Unsupported database dialect for Dot self-service")


class AssistantPairing:
    """The browser credential is never sent through Telegram or to the model."""

    def __init__(self, sessions, clock=_now):
        self.sessions = sessions
        self.clock = clock

    async def start(self) -> PairingChallenge:
        now = self.clock()
        browser, approval = _token(), _token()
        async with self.sessions.begin() as s:
            await s.execute(delete(AssistantBrowserGrant).where(
                AssistantBrowserGrant.expires_at <= now
            ))
            await s.execute(delete(AssistantOwnerReviewGrant).where(
                AssistantOwnerReviewGrant.expires_at <= now
            ))
            s.add(AssistantBrowserGrant(
                browser_hash=_digest("browser", browser),
                approval_hash=_digest("approval", approval),
                expires_at=now + APPROVAL_TTL,
            ))
        return PairingChallenge(browser, approval, _code(approval))

    async def issue_guest_invite(self, issuer_id: int) -> str:
        token = _token()
        async with self.sessions.begin() as s:
            s.add(AssistantGuestInvitation(token_hash=_digest("guest-invite", token),
                                           issuer_id=issuer_id, expires_at=self.clock() + GUEST_INVITATION_TTL))
        return token

    async def redeem_guest_invite(self, token: str, telegram_id: int) -> bool:
        if not _valid(token) or type(telegram_id) is not int or telegram_id <= 0:
            return False
        now = self.clock()
        async with self.sessions.begin() as s:
            claimed = await s.scalar(update(AssistantGuestInvitation).where(
                AssistantGuestInvitation.token_hash == _digest("guest-invite", token),
                AssistantGuestInvitation.telegram_id.is_(None),
                AssistantGuestInvitation.expires_at > now,
            ).values(telegram_id=telegram_id, expires_at=now + GRANT_TTL)
              .returning(AssistantGuestInvitation.telegram_id))
        return claimed is not None

    async def guest_allowed(self, telegram_id: int) -> bool:
        if type(telegram_id) is not int or telegram_id <= 0:
            return False
        async with self.sessions() as s:
            return await self._guest_expiry(s, telegram_id, self.clock()) is not None

    @staticmethod
    async def _guest_expiry(s, telegram_id: int, now, *, lock: bool = False):
        query = select(AssistantGuestInvitation.expires_at).where(
            AssistantGuestInvitation.telegram_id == telegram_id,
            AssistantGuestInvitation.expires_at > now,
        ).order_by(AssistantGuestInvitation.expires_at.desc()).limit(1)
        return await s.scalar(query.with_for_update() if lock else query)

    async def revoke_guest(self, telegram_id: int) -> bool:
        if type(telegram_id) is not int or telegram_id <= 0:
            return False
        async with self.sessions.begin() as s:
            removed = await s.execute(delete(AssistantGuestInvitation).where(
                AssistantGuestInvitation.telegram_id == telegram_id
            ))
            if removed.rowcount < 1:
                return False
            await s.execute(delete(AssistantOwnerReviewGrant).where(
                AssistantOwnerReviewGrant.telegram_id == telegram_id
            ))
            await s.execute(delete(AssistantBrowserGrant).where(
                AssistantBrowserGrant.telegram_id == telegram_id
            ))
            return True

    async def self_service_enabled(self) -> bool:
        async with self.sessions() as s:
            return bool(await s.scalar(select(_self_service_enabled_condition())))

    async def set_self_service_enabled(self, enabled: bool, actor: int) -> None:
        if type(enabled) is not bool or type(actor) is not int or actor <= 0:
            raise ValueError("Invalid self-service change")
        values = {"enabled": enabled, "updated_by": actor, "updated_at": self.clock()}
        async with self.sessions.begin() as s:
            await s.execute(_insert_for(s)(AssistantSelfServiceSetting).values(
                id=_SELF_SETTING_ID, **values,
            ).on_conflict_do_update(index_elements=["id"], set_=values))
            if not enabled:
                self_browsers = select(AssistantBrowserGrant.browser_hash).where(
                    AssistantBrowserGrant.scope == _SELF_SCOPE,
                )
                await s.execute(delete(AssistantOwnerReviewGrant).where(
                    AssistantOwnerReviewGrant.browser_hash.in_(self_browsers),
                ))
                await s.execute(delete(AssistantFlightQuote).where(
                    AssistantFlightQuote.browser_hash.in_(self_browsers),
                ))
                await s.execute(delete(AssistantBrowserGrant).where(AssistantBrowserGrant.scope == _SELF_SCOPE))
                await s.execute(delete(AssistantSelfServiceEnrollment))

    @staticmethod
    async def _lock_self_service_enabled(s) -> bool:
        # Lock by writing the matched singleton row; serializes with disabling
        # on both the production PostgreSQL and the supported SQLite test DB.
        row = await s.scalar(update(AssistantSelfServiceSetting).where(
            AssistantSelfServiceSetting.id == _SELF_SETTING_ID,
            AssistantSelfServiceSetting.enabled.is_(True),
        ).values(enabled=True).returning(AssistantSelfServiceSetting.id))
        return row is not None

    async def request_self_service(self, telegram_id: int) -> bool:
        if type(telegram_id) is not int or telegram_id <= 0:
            return False
        async with self.sessions.begin() as s:
            if not await self._lock_self_service_enabled(s):
                return False
            values = {"expires_at": self.clock() + GRANT_TTL}
            await s.execute(_insert_for(s)(AssistantSelfServiceEnrollment).values(
                telegram_id=telegram_id, **values,
            ).on_conflict_do_update(index_elements=["telegram_id"], set_=values))
        return True

    @staticmethod
    async def _self_enrollment_expiry(s, telegram_id: int, now):
        return await s.scalar(select(AssistantSelfServiceEnrollment.expires_at).where(
            AssistantSelfServiceEnrollment.telegram_id == telegram_id,
            AssistantSelfServiceEnrollment.expires_at > now, _self_service_enabled_condition(),
        ))

    async def self_service_allowed(self, telegram_id: int) -> bool:
        async with self.sessions() as s:
            return await self._self_enrollment_expiry(s, telegram_id, self.clock()) is not None

    async def approval_preview(self, raw_approval: str) -> str | None:
        if not _valid(raw_approval):
            return None
        async with self.sessions() as s:
            approval = await s.scalar(select(AssistantBrowserGrant.approval_hash).where(
                AssistantBrowserGrant.approval_hash == _digest("approval", raw_approval),
                AssistantBrowserGrant.telegram_id.is_(None),
                AssistantBrowserGrant.expires_at > self.clock(),
            ))
        return _code(raw_approval) if approval else None

    async def approve(self, raw_approval: str, verified_telegram_id: int) -> bool:
        return bool(await self.approve_for_owner_browser(raw_approval, verified_telegram_id))

    async def approve_for_owner_browser(self, raw_approval: str, verified_telegram_id: int,
                                        *, guest: bool = False, self_service: bool = False) -> str | None:
        """Explicit private Telegram approval, minting a separate owner-only invitation."""
        if not _valid(raw_approval) or type(verified_telegram_id) is not int or verified_telegram_id <= 0:
            return None
        if guest and self_service:
            return None
        now = self.clock()
        invitation = _token()
        async with self.sessions.begin() as s:
            expiry = now + GRANT_TTL
            if self_service:
                if not await self._lock_self_service_enabled(s):
                    return None
                admitted_until = await self._self_enrollment_expiry(s, verified_telegram_id, now)
                if admitted_until is None:
                    return None
                expiry = min(expiry, admitted_until)
            if guest:
                admitted_until = await self._guest_expiry(s, verified_telegram_id, now, lock=True)
                if admitted_until is None:
                    return None
                expiry = min(expiry, admitted_until)
            browser = await s.scalar(update(AssistantBrowserGrant).where(
                AssistantBrowserGrant.approval_hash == _digest("approval", raw_approval),
                AssistantBrowserGrant.telegram_id.is_(None),
                AssistantBrowserGrant.expires_at > now,
            ).values(
                approval_hash=None,
                telegram_id=verified_telegram_id,
                scope=_SELF_SCOPE if self_service else _SCOPE,
                expires_at=expiry,
            ).returning(AssistantBrowserGrant.browser_hash))
            if browser is None:
                return None
            s.add(AssistantOwnerReviewGrant(
                browser_hash=browser, telegram_id=verified_telegram_id,
                invitation_hash=_digest("owner-invitation", invitation),
                expires_at=min(now + OWNER_INVITATION_TTL, expiry),
            ))
        return invitation

    def _active_owner_grant(self, now):
        return select(AssistantBrowserGrant.browser_hash).where(
            AssistantBrowserGrant.browser_hash == AssistantOwnerReviewGrant.browser_hash,
            AssistantBrowserGrant.telegram_id == AssistantOwnerReviewGrant.telegram_id,
            checkout_scope_condition(now), AssistantBrowserGrant.expires_at > now,
        ).exists()

    async def redeem_owner_invitation(self, invitation: str) -> str | None:
        if not _valid(invitation):
            return None
        now = self.clock()
        session_token = _token()
        async with self.sessions.begin() as s:
            result = await s.execute(update(AssistantOwnerReviewGrant).where(
                AssistantOwnerReviewGrant.invitation_hash == _digest("owner-invitation", invitation),
                AssistantOwnerReviewGrant.session_hash.is_(None),
                AssistantOwnerReviewGrant.expires_at > now,
                self._active_owner_grant(now),
            ).values(
                invitation_hash=None, session_hash=_digest("owner-session", session_token),
                expires_at=now + GRANT_TTL,
            ))
            if result.rowcount != 1:
                return None
        return session_token

    async def review_binding(self, raw_owner_session: str) -> tuple[int, str] | None:
        """Server-only result. Never return the owner ID or browser hash to clients."""
        if not _valid(raw_owner_session):
            return None
        now = self.clock()
        async with self.sessions() as s:
            result = await s.execute(select(
                AssistantOwnerReviewGrant.telegram_id, AssistantOwnerReviewGrant.browser_hash
            ).where(
                AssistantOwnerReviewGrant.session_hash == _digest("owner-session", raw_owner_session),
                AssistantOwnerReviewGrant.expires_at > now, self._active_owner_grant(now),
            ))
            row = result.first()
            return (row.telegram_id, row.browser_hash) if row else None

    async def owner_for_checkout(self, raw_browser: str) -> int | None:
        if not _valid(raw_browser):
            return None
        now = self.clock()
        async with self.sessions() as s:
            return await s.scalar(select(AssistantBrowserGrant.telegram_id).where(
                AssistantBrowserGrant.browser_hash == _digest("browser", raw_browser),
                checkout_scope_condition(now),
                AssistantBrowserGrant.telegram_id.is_not(None),
                AssistantBrowserGrant.expires_at > now,
            ))

    async def purge(self) -> None:
        now = self.clock()
        async with self.sessions.begin() as s:
            await s.execute(delete(AssistantOwnerReviewGrant).where(AssistantOwnerReviewGrant.expires_at <= now))
            await s.execute(delete(AssistantBrowserGrant).where(AssistantBrowserGrant.expires_at <= now))
            await s.execute(delete(AssistantGuestInvitation).where(AssistantGuestInvitation.expires_at <= now))
            await s.execute(delete(AssistantSelfServiceEnrollment).where(AssistantSelfServiceEnrollment.expires_at <= now))
            await s.execute(delete(AssistantFlightQuote).where(or_(
                AssistantFlightQuote.receipt_expires_at <= now,
                (AssistantFlightQuote.receipt_expires_at.is_(None)) & (AssistantFlightQuote.expires_at <= now),
            )))

    async def revoke_owner(self, verified_telegram_id: int) -> int:
        if type(verified_telegram_id) is not int or verified_telegram_id <= 0:
            return 0
        async with self.sessions.begin() as s:
            await s.execute(delete(AssistantOwnerReviewGrant).where(
                AssistantOwnerReviewGrant.telegram_id == verified_telegram_id
            ))
            deleted = await s.execute(delete(AssistantBrowserGrant).where(
                AssistantBrowserGrant.telegram_id == verified_telegram_id
            ))
        return deleted.rowcount


def pairing_bot_username() -> str | None:
    """An unset pilot configuration keeps every entry point disabled."""
    value = os.getenv("ASSISTANT_PAIR_BOT_USERNAME", "")
    return value if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", value) else None


def guest_privacy_url() -> str | None:
    value = os.getenv("ASSISTANT_GUEST_PRIVACY_URL", "").strip()
    if not value or any(char.isspace() or ord(char) < 32 for char in value):
        return None
    try:
        url = urlparse(value)
        if url.scheme == "https" and url.hostname and not url.username and not url.password and url.port in (None, 443):
            return value
    except ValueError:
        pass
    return None


def guest_invites_enabled() -> bool:
    """Enable new guest enrollment only after the operator has configured a privacy notice."""
    return bool(pairing_bot_username() and os.getenv("ASSISTANT_GUEST_INVITES") == "1" and guest_privacy_url())
