"""Owner-approved, revocable browser grants limited to passenger checkout."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import re
import secrets

from sqlalchemy import delete, or_, select, update

from database.models import AssistantBrowserGrant, AssistantFlightQuote, AssistantOwnerReviewGrant

APPROVAL_TTL = timedelta(minutes=5)
GRANT_TTL = timedelta(days=14)
OWNER_INVITATION_TTL = timedelta(minutes=10)
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
_SCOPE = "prepare_passenger_checkout"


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

    async def approve_for_owner_browser(self, raw_approval: str, verified_telegram_id: int) -> str | None:
        """Explicit private Telegram approval, minting a separate owner-only invitation."""
        if not _valid(raw_approval) or type(verified_telegram_id) is not int or verified_telegram_id <= 0:
            return None
        now = self.clock()
        invitation = _token()
        async with self.sessions.begin() as s:
            browser = await s.scalar(update(AssistantBrowserGrant).where(
                AssistantBrowserGrant.approval_hash == _digest("approval", raw_approval),
                AssistantBrowserGrant.telegram_id.is_(None),
                AssistantBrowserGrant.expires_at > now,
            ).values(
                approval_hash=None,
                telegram_id=verified_telegram_id,
                expires_at=now + GRANT_TTL,
            ).returning(AssistantBrowserGrant.browser_hash))
            if browser is None:
                return None
            s.add(AssistantOwnerReviewGrant(
                browser_hash=browser, telegram_id=verified_telegram_id,
                invitation_hash=_digest("owner-invitation", invitation),
                expires_at=now + OWNER_INVITATION_TTL,
            ))
        return invitation

    def _active_owner_grant(self, now):
        return select(AssistantBrowserGrant.browser_hash).where(
            AssistantBrowserGrant.browser_hash == AssistantOwnerReviewGrant.browser_hash,
            AssistantBrowserGrant.telegram_id == AssistantOwnerReviewGrant.telegram_id,
            AssistantBrowserGrant.scope == _SCOPE, AssistantBrowserGrant.expires_at > now,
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
        async with self.sessions() as s:
            return await s.scalar(select(AssistantBrowserGrant.telegram_id).where(
                AssistantBrowserGrant.browser_hash == _digest("browser", raw_browser),
                AssistantBrowserGrant.scope == _SCOPE,
                AssistantBrowserGrant.telegram_id.is_not(None),
                AssistantBrowserGrant.expires_at > self.clock(),
            ))

    async def purge(self) -> None:
        now = self.clock()
        async with self.sessions.begin() as s:
            await s.execute(delete(AssistantOwnerReviewGrant).where(AssistantOwnerReviewGrant.expires_at <= now))
            await s.execute(delete(AssistantBrowserGrant).where(AssistantBrowserGrant.expires_at <= now))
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
    import os
    value = os.getenv("ASSISTANT_PAIR_BOT_USERNAME", "")
    return value if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", value) else None
