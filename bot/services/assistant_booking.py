"""Private approval bridge; does not expose the passenger profile or call the provider."""
from datetime import timedelta
import json
import secrets

from sqlalchemy import select, update

from bot.services.assistant_pairing import _digest, _now, _valid, checkout_scope_condition
from bot.services.passenger_profile_store import _hash
from database.models import AssistantBrowserGrant, AssistantFlightQuote, AssistantOwnerReviewGrant, PassengerWebLaunch


def _stable_hold_key(payload):
    # Tutu rotates search refs; an updated hash must never permit a duplicate hold.
    route = payload["offer_summary"]["segments"]
    mode = "rail" if payload.get("product_type") == "rail" else "air"
    return _hash(f"assistant-{mode}:v1:" + json.dumps(route, sort_keys=True, ensure_ascii=False))


class _ConcurrentSelection(Exception):
    pass


class AssistantBooking:
    def __init__(self, sessions, clock=_now):
        self.sessions, self.clock = sessions, clock

    def _mine(self, quote, browser_hash, now):
        stmt = select(AssistantFlightQuote, AssistantBrowserGrant.telegram_id).join(
            AssistantBrowserGrant,
            AssistantBrowserGrant.browser_hash == AssistantFlightQuote.browser_hash,
        ).where(
            AssistantFlightQuote.id == quote,
            checkout_scope_condition(now),
            AssistantBrowserGrant.telegram_id.is_not(None), AssistantBrowserGrant.expires_at > now,
        )

        return stmt if browser_hash is None else stmt.where(AssistantFlightQuote.browser_hash == browser_hash)

    async def select(self, browser_token, quote):
        if not _valid(browser_token) or not _valid(quote):
            return False
        now = self.clock()
        browser = _digest("browser", browser_token)
        try:
            async with self.sessions.begin() as s:
                existing = (await s.execute(self._mine(quote, browser, now).where(
                    AssistantFlightQuote.expires_at > now
                ))).first()
                if not existing:
                    return False
                selected, owner = existing
                if selected.launch_id:
                    return True
                booking = PassengerWebLaunch(
                    token_hash=_hash(secrets.token_urlsafe(32)),
                    session_hash=_hash(secrets.token_urlsafe(32)),
                    telegram_id=owner, purpose="booking", payload_json=selected.payload,
                    checkout_hash=_stable_hold_key(selected.payload), checkout_state="DRAFT",
                    expires_at=selected.expires_at, session_expires_at=selected.expires_at,
                )
                s.add(booking)
                await s.flush()
                linked = await s.execute(update(AssistantFlightQuote).where(
                    AssistantFlightQuote.id == quote, AssistantFlightQuote.browser_hash == browser,
                    AssistantFlightQuote.launch_id.is_(None), AssistantFlightQuote.expires_at > now,
                ).values(launch_id=booking.id, receipt_expires_at=selected.expires_at + timedelta(hours=1)))
                if linked.rowcount != 1:
                    raise _ConcurrentSelection
        except _ConcurrentSelection:
            # The unlinked launch is rolled back; the winner remains authoritative.
            return await self.owner_session(browser, owner, quote) is not None
        return True

    async def _get(self, browser_hash, quote, *, owner=None, receipt=False, chat=False):
        if not _valid(quote):
            return None
        now = self.clock()
        async with self.sessions() as s:
            stmt = self._mine(quote, None if owner is not None else browser_hash, now).where(
                (AssistantFlightQuote.receipt_expires_at if receipt else AssistantFlightQuote.expires_at) > now
            )
            if owner is not None:
                stmt = stmt.where(AssistantBrowserGrant.telegram_id == owner)
            if chat:
                stmt = stmt.where(select(1).where(
                    AssistantOwnerReviewGrant.browser_hash == AssistantBrowserGrant.browser_hash,
                    AssistantOwnerReviewGrant.telegram_id == AssistantBrowserGrant.telegram_id,
                    AssistantOwnerReviewGrant.session_hash.is_not(None),
                    AssistantOwnerReviewGrant.expires_at > now,
                ).exists())
            row = (await s.execute(stmt)).first()
            if not row or not row[0].launch_id:
                return None
            booking = await s.scalar(select(PassengerWebLaunch).where(
                PassengerWebLaunch.id == row[0].launch_id, PassengerWebLaunch.telegram_id == row[1],
                PassengerWebLaunch.purpose == "booking", PassengerWebLaunch.session_hash.is_not(None),
            ))
            if booking is None:
                return None
            return {
                "purpose": "booking", "telegram_id": booking.telegram_id, "launch_id": booking.id,
                "payload": booking.payload_json, "checkout_hash": booking.checkout_hash,
                "checkout_state": booking.checkout_state, "result_encrypted": booking.result_encrypted,
                "assistant_browser_hash": row[0].browser_hash,
            }

    async def preview(self, quote):
        """Read a selected draft's public itinerary without loading a profile."""
        if not _valid(quote):
            return None
        now = self.clock()
        async with self.sessions() as s:
            stmt = self._mine(quote, None, now).join(
                PassengerWebLaunch, PassengerWebLaunch.id == AssistantFlightQuote.launch_id,
            ).where(
                AssistantFlightQuote.expires_at > now,
                PassengerWebLaunch.expires_at > now,
                PassengerWebLaunch.telegram_id == AssistantBrowserGrant.telegram_id,
                PassengerWebLaunch.purpose == "booking",
                PassengerWebLaunch.checkout_state.in_(("DRAFT", "READY")),
            ).with_only_columns(PassengerWebLaunch.payload_json)
            payload = await s.scalar(stmt)
        if not isinstance(payload, dict) or not isinstance(payload.get("offer_summary"), dict):
            return None
        summary = payload["offer_summary"]
        visible = ("transport", "from", "to", "departure_at", "arrival_at", "price_amount",
                   "price_currency", "service_class", "fare_family", "train_number",
                   "car_number", "seat_number", "seat_type", "bedding_status")
        offer = {k: summary[k] for k in visible if type(summary.get(k)) in (str, int, float)}
        offer["segments"] = [
            {k: leg[k] for k in ("from", "to", "flight", "departure_at", "arrival_at")
             if isinstance(leg.get(k), str)}
            for leg in summary.get("segments", []) if isinstance(leg, dict)
        ]
        return offer

    async def replace_review_price(self, session, payload):
        """Reprice a draft, invalidating any earlier confirmation without reopening a hold."""
        async with self.sessions.begin() as s:
            changed = await s.execute(update(PassengerWebLaunch).where(
                PassengerWebLaunch.id == session["launch_id"],
                PassengerWebLaunch.telegram_id == session["telegram_id"],
                PassengerWebLaunch.checkout_state.in_(["DRAFT", "READY"]),
                PassengerWebLaunch.expires_at > self.clock(),
            ).values(payload_json=payload, checkout_state="DRAFT", confirmation_hash=None))
        return changed.rowcount == 1

    async def owner_session(self, browser_hash, owner, quote):
        return await self._get(browser_hash, quote, owner=owner)

    async def owner_receipt(self, browser_hash, owner, quote):
        result = await self._get(browser_hash, quote, owner=owner, receipt=True)
        return result if result and result["checkout_state"] == "SUCCEEDED" else None

    async def chat_session(self, browser_token, quote, *, receipt=False):
        if not _valid(browser_token):
            return None
        return await self._get(_digest("browser", browser_token), quote, chat=True, receipt=receipt)

    async def receipt(self, browser_token, quote):
        if not _valid(browser_token):
            return None
        return await self._get(_digest("browser", browser_token), quote, receipt=True)
