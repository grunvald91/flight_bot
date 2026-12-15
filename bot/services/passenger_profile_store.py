import hashlib
import json
import secrets
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import case, delete, exists, or_, select, text, update
from sqlalchemy.exc import IntegrityError

from database.database import async_session_maker, engine
from database.models import PassengerProfile, PassengerWebLaunch, RequestLog, TelegramInitDataReplay, User
from bot.services.passenger_crypto import ProfileCrypto, SCHEMA_VERSION, _decode
from bot.services.privacy import request_log_identity


async def ensure_checkout_unique_index() -> None:
    """Migrate pre-existing PostgreSQL tables; create_all does not add new indexes."""
    async with engine.begin() as conn:
        if conn.dialect.name != "postgresql":
            raise RuntimeError("Protected checkout requires PostgreSQL")
        await conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_passenger_checkout_provider_attempt "
            "ON passenger_web_launches (telegram_id, checkout_hash) "
            "WHERE checkout_state IN ('INVOKING', 'UNKNOWN', 'SUCCEEDED')"
        ))
        # Existing rows remain unreadable until an explicit, separately approved
        # PP2-to-PP3 migration. No implicit plaintext fallback or overwrite.
        for definition in ("profile_id VARCHAR(32)", "wrapped_dek BYTEA", "kek_id VARCHAR(64)"):
            await conn.execute(text(f"ALTER TABLE passenger_profiles ADD COLUMN IF NOT EXISTS {definition}"))
        await conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_passenger_profiles_profile_id "
            "ON passenger_profiles (profile_id)"
        ))


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _checkout_hash(payload: dict | None) -> str | None:
    if not payload or not payload.get("checkout_ref"):
        return None
    # result_id/card_id are search-session handles and can change for the same flight.
    # The provider attempt lock must survive repeated searches and fresh launch links.
    ref = payload["checkout_ref"]
    product = payload.get("product")
    if product in ("rail", "bus"):
        from bot.services.ground_booking import checked_ground_payload
        ref = checked_ground_payload(payload)
        # Block duplicate attempts for the same service even if the seat or fare changes.
        keys = ("train_number","departure_at","departure_station_code","arrival_station_code") if product == "rail" else ("departure_at","departure_id","arrival_id")
        identity = {k:str(ref[k]) for k in keys}
        if product == "bus":
            bus_identity = payload.get("bus_identity") or {}
            identity.update({k:str(bus_identity.get(k) or "") for k in ("departure_stop_id","arrival_stop_id","carrier","arrival_at","service")})
        canonical = json.dumps({"product":product, **identity},sort_keys=True,separators=(",",":"),ensure_ascii=False)
        return _hash(canonical)
    summary=payload.get("offer_summary") or {}
    segments=summary.get("segments") or []
    if summary.get("product")=="avia" and segments and all(isinstance(seg,dict) and seg.get("flight") and seg.get("departure_at") for seg in segments):
        identity={"product":"avia","segments":[{k:seg.get(k) for k in ("flight","departure_at","from","to")} for seg in segments]}
        return _hash(json.dumps(identity,sort_keys=True,separators=(",",":"),ensure_ascii=False))
    stable = (
        "offer_hash", "departure_geo_city_id", "arrival_geo_city_id", "departure_at",
        "return_departure_at", "service_class", "passengers_full", "passengers_child", "passengers_infant",
    )
    normalized = {key: ref[key] for key in stable if key in ref}
    normalized.setdefault("passengers_full", 1)
    normalized.setdefault("passengers_child", 0)
    normalized.setdefault("passengers_infant", 0)
    normalized.setdefault("service_class", "Y")
    canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _hash(canonical)


async def create_web_launch(
    telegram_id: int,
    purpose: str,
    payload: dict | None = None,
    *,
    ttl_minutes: int = 10,
) -> str:
    if purpose not in {"profile", "booking", "party"}:
        raise ValueError("Unsupported web launch purpose")
    if purpose == "party":
        if not isinstance(payload, dict) or set(payload) != {"mode", "day"} or payload["mode"] not in {"avia", "bus", "railway", "etrain"}:
            raise ValueError("Invalid party launch")
        if date.fromisoformat(payload["day"]) < date.today():
            raise ValueError("Invalid departure date")
    raw_token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    checkout_hash = _checkout_hash(payload)
    async with async_session_maker() as session:
        # Opening a form is read-only with respect to the provider. Keep the
        # unique invocation lock, but let the owner inspect or resolve it.
        session.add(PassengerWebLaunch(
            token_hash=_hash(raw_token),
            telegram_id=telegram_id,
            purpose=purpose,
            payload_json=payload,
            checkout_hash=checkout_hash,
            checkout_state="DRAFT" if purpose == "booking" else None,
            expires_at=now + timedelta(minutes=ttl_minutes),
        ))
        await session.execute(delete(TelegramInitDataReplay).where(TelegramInitDataReplay.expires_at < now))
        await session.execute(
            delete(PassengerWebLaunch).where(
                PassengerWebLaunch.expires_at < now - timedelta(days=1),
                or_(
                    PassengerWebLaunch.checkout_state.is_(None),
                    PassengerWebLaunch.checkout_state.in_(["DRAFT", "READY", "FAILED_DEFINITE"]),
                ),
            )
        )
        await session.commit()
    return raw_token


async def exchange_web_launch(
    raw_token: str,
    telegram_id: int,
    init_data_hash: str,
    raw_session_id: str,
    raw_csrf: str,
    *,
    session_minutes: int = 15,
) -> dict | None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        async with async_session_maker() as session:
            session.add(TelegramInitDataReplay(
                init_hash=init_data_hash,
                expires_at=now + timedelta(minutes=10),
            ))
            result = await session.execute(
                update(PassengerWebLaunch)
                .where(
                    PassengerWebLaunch.token_hash == _hash(raw_token),
                    PassengerWebLaunch.telegram_id == telegram_id,
                    PassengerWebLaunch.consumed_at.is_(None),
                    PassengerWebLaunch.expires_at > now,
                )
                .values(
                    consumed_at=now,
                    session_hash=_hash(raw_session_id),
                    csrf_hash=_hash(raw_csrf),
                    session_expires_at=now + timedelta(minutes=session_minutes),
                )
                .returning(
                    PassengerWebLaunch.id,
                    PassengerWebLaunch.telegram_id,
                    PassengerWebLaunch.purpose,
                    PassengerWebLaunch.payload_json,
                )
            )
            row = result.first()
            if not row:
                await session.rollback()
                return None
            await session.commit()
            return {"launch_id": row[0], "telegram_id": row[1], "purpose": row[2], "payload": row[3] or {}}
    except IntegrityError:
        return None


async def authenticate_web_session(raw_session_id: str, raw_csrf: str | None = None) -> dict | None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with async_session_maker() as session:
        result = await session.execute(
            select(PassengerWebLaunch).where(
                PassengerWebLaunch.session_hash == _hash(raw_session_id),
                PassengerWebLaunch.session_expires_at > now,
            )
        )
        launch = result.scalar_one_or_none()
        if not launch or (raw_csrf is not None and launch.csrf_hash != _hash(raw_csrf)):
            return None
        return {
            "launch_id": launch.id,
            "telegram_id": launch.telegram_id,
            "purpose": launch.purpose,
            "payload": launch.payload_json or {},
            "checkout_state": launch.checkout_state,
            "checkout_hash": launch.checkout_hash,
            "result_encrypted": bytes(launch.result_encrypted) if launch.result_encrypted else None,
        }


async def previous_booking_attempt(telegram_id: int, checkout_hash: str, launch_id: int) -> dict | None:
    async with async_session_maker() as session:
        row = await session.scalar(select(PassengerWebLaunch).where(
            PassengerWebLaunch.telegram_id == telegram_id,
            PassengerWebLaunch.checkout_hash == checkout_hash,
            PassengerWebLaunch.id != launch_id,
            PassengerWebLaunch.checkout_state.in_(["INVOKING", "UNKNOWN", "SUCCEEDED"]),
        ).limit(1))
        if row is None:
            return None
        return {"id": row.id, "state": row.checkout_state}


async def acknowledge_no_previous_booking(telegram_id: int, launch_id: int, previous_id: int) -> bool:
    """Owner explicitly verified absence with provider; never retry the write here."""
    async with async_session_maker() as session:
        await _lock_owner(session, telegram_id)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        launch = await session.scalar(select(PassengerWebLaunch).where(
            PassengerWebLaunch.id == launch_id,
            PassengerWebLaunch.telegram_id == telegram_id,
            PassengerWebLaunch.purpose == "booking",
            PassengerWebLaunch.checkout_state.in_(["DRAFT", "READY"]),
            PassengerWebLaunch.session_hash.is_not(None),
            PassengerWebLaunch.session_expires_at > now,
            PassengerWebLaunch.expires_at > now,
        ).with_for_update())
        if launch is None or not launch.checkout_hash or previous_id == launch_id:
            return False
        result = await session.execute(update(PassengerWebLaunch).where(
            PassengerWebLaunch.id == previous_id,
            PassengerWebLaunch.telegram_id == telegram_id,
            PassengerWebLaunch.checkout_hash == launch.checkout_hash,
            PassengerWebLaunch.checkout_state == "UNKNOWN",
            PassengerWebLaunch.booking_attempted_at <= now - timedelta(minutes=3),
        ).values(checkout_state="USER_CLEARED", booking_status="user_cleared",
                 confirmation_hash=None, result_encrypted=None))
        if result.rowcount != 1:
            await session.rollback()
            return False
        # Require a fresh review after explicit recovery; retain old attempt for audit.
        launch.checkout_state = "DRAFT"
        launch.confirmation_hash = None
        launch.snapshot_hash = None
        launch.confirmed_profile_version = None
        await session.commit()
        return True


async def rotate_session_csrf(raw_session_id: str, raw_csrf: str) -> bool:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with async_session_maker() as session:
        result = await session.execute(
            update(PassengerWebLaunch)
            .where(
                PassengerWebLaunch.session_hash == _hash(raw_session_id),
                PassengerWebLaunch.session_expires_at > now,
            )
            .values(csrf_hash=_hash(raw_csrf))
        )
        await session.commit()
        return bool(result.rowcount)


async def get_profile_envelope(telegram_id: int) -> tuple[bytes, int, datetime] | None:
    async with async_session_maker() as session:
        result = await session.execute(
            select(PassengerProfile.encrypted_payload, PassengerProfile.profile_version,
                   PassengerProfile.updated_at, PassengerProfile.profile_id,
                   PassengerProfile.wrapped_dek, PassengerProfile.kek_id, PassengerProfile.key_version)
            .join(User, PassengerProfile.user_id == User.id)
            .where(User.telegram_id == telegram_id)
        )
        row = result.first()
        if not row:
            return None
        data = ProfileCrypto.metadata(bytes(row[0]))
        if (row[3] != data["profile_id"] or bytes(row[4] or b"") != _decode(data["wrapped_dek"])
                or row[5] != data["kek_id"] or row[6] != SCHEMA_VERSION):
            raise ValueError("Passenger profile metadata mismatch; refusing access")
        return bytes(row[0]), int(row[1]), row[2]


async def has_passenger_profile(telegram_id: int) -> bool:
    return await get_profile_envelope(telegram_id) is not None


async def _lock_owner(session, telegram_id: int):
    # All profile mutations and booking invocation take the same owner lock.
    # A savepoint handles concurrent first-time user creation without losing
    # the outer transaction.
    user = await session.scalar(select(User).where(User.telegram_id == telegram_id).with_for_update())
    if user is None:
        try:
            async with session.begin_nested():
                session.add(User(telegram_id=telegram_id))
                await session.flush()
        except IntegrityError:
            pass
        user = await session.scalar(select(User).where(User.telegram_id == telegram_id).with_for_update())
    if user is None:
        raise ValueError("Owner unavailable")
    return user


async def _require_active_launch(session, telegram_id: int, launch_id: int | None) -> None:
    if launch_id is None:
        return
    launch = await session.scalar(
        select(PassengerWebLaunch.id).where(
            PassengerWebLaunch.id == launch_id,
            PassengerWebLaunch.telegram_id == telegram_id,
            PassengerWebLaunch.session_hash.is_not(None),
            PassengerWebLaunch.session_expires_at > datetime.now(timezone.utc).replace(tzinfo=None),
        ).with_for_update()
    )
    if launch is None:
        raise ValueError("Session revoked or expired")


async def save_profile_envelope(telegram_id: int, envelope: bytes, *, expected_version: int | None = None,
                                launch_id: int | None = None) -> int:
    metadata = ProfileCrypto.metadata(envelope)
    if metadata["purpose"] != "passenger-profile":
        raise ValueError("Not a passenger profile envelope")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with async_session_maker() as session:
        user = await _lock_owner(session, telegram_id)
        await _require_active_launch(session, telegram_id, launch_id)
        result = await session.execute(
            select(PassengerProfile).where(PassengerProfile.user_id == user.id).with_for_update()
        )
        profile = result.scalar_one_or_none()
        if expected_version is not None and expected_version != (profile.profile_version if profile else 0):
            raise ValueError("Profile changed concurrently")
        if profile:
            # Legacy PP2 data must be explicitly migrated, never silently replaced.
            ProfileCrypto.metadata(bytes(profile.encrypted_payload))
            profile.encrypted_payload = envelope
            profile.profile_id = metadata["profile_id"]
            profile.wrapped_dek = _decode(metadata["wrapped_dek"])
            profile.kek_id = metadata["kek_id"]
            profile.key_version = SCHEMA_VERSION
            profile.profile_version += 1
            profile.updated_at = now
        else:
            profile = PassengerProfile(
                user_id=user.id,
                encrypted_payload=envelope,
                profile_id=metadata["profile_id"],
                wrapped_dek=_decode(metadata["wrapped_dek"]),
                kek_id=metadata["kek_id"],
                key_version=SCHEMA_VERSION,
                profile_version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(profile)
        await session.commit()
        return profile.profile_version


async def rotate_profile_kek(telegram_id: int, crypto: ProfileCrypto) -> bool:
    """Rewrap one owner profile atomically; old KEK stays configured until rotation completes."""
    async with async_session_maker() as session:
        profile = await session.scalar(
            select(PassengerProfile).join(User, PassengerProfile.user_id == User.id)
            .where(User.telegram_id == telegram_id).with_for_update()
        )
        if profile is None:
            return False
        old = bytes(profile.encrypted_payload)
        data = ProfileCrypto.metadata(old)
        if (profile.profile_id != data["profile_id"] or profile.kek_id != data["kek_id"]
                or bytes(profile.wrapped_dek or b"") != _decode(data["wrapped_dek"])):
            raise ValueError("Passenger profile metadata mismatch; refusing rotation")
        crypto.decrypt(old, owner_id=telegram_id)  # Verify every field before changing any key material.
        rotated = crypto.rewrap(old, owner_id=telegram_id)
        new = ProfileCrypto.metadata(rotated)
        profile.encrypted_payload = rotated
        profile.wrapped_dek = _decode(new["wrapped_dek"])
        profile.kek_id = new["kek_id"]
        # Not a passenger edit: existing confirmation snapshot remains the same.
        await session.commit()
        return True


async def delete_passenger_profile(telegram_id: int, *, expected_version: int | None = None,
                                   launch_id: int | None = None) -> bool:
    async with async_session_maker() as session:
        user = await _lock_owner(session, telegram_id)
        await _require_active_launch(session, telegram_id, launch_id)
        profile = await session.scalar(select(PassengerProfile).where(PassengerProfile.user_id == user.id).with_for_update())
        if expected_version is not None and expected_version != (profile.profile_version if profile else 0):
            raise ValueError("Profile changed concurrently")
        deleted = profile is not None
        if profile is not None:
            await session.delete(profile)
        await session.execute(
            update(PassengerWebLaunch)
            .where(PassengerWebLaunch.telegram_id == telegram_id)
            .values(session_hash=None, csrf_hash=None, session_expires_at=None, result_encrypted=None,
                    expires_at=datetime.now(timezone.utc).replace(tzinfo=None), confirmation_hash=None)
        )
        await session.execute(delete(RequestLog).where(
            RequestLog.telegram_id.in_([telegram_id, request_log_identity(telegram_id)])))
        await session.commit()
        return deleted


async def prepare_booking(
    launch_id: int,
    telegram_id: int,
    snapshot_hash: str,
    profile_version: int,
    confirmation_hash: str,
) -> bool:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with async_session_maker() as session:
        result = await session.execute(
            update(PassengerWebLaunch)
            .where(
                PassengerWebLaunch.id == launch_id,
                PassengerWebLaunch.telegram_id == telegram_id,
                PassengerWebLaunch.purpose == "booking",
                PassengerWebLaunch.expires_at > now,
                PassengerWebLaunch.checkout_state.in_(["DRAFT", "READY"]),
                PassengerWebLaunch.session_hash.is_not(None),
                PassengerWebLaunch.session_expires_at > now,
            )
            .values(
                checkout_state="READY",
                snapshot_hash=snapshot_hash,
                confirmed_profile_version=profile_version,
                confirmation_hash=confirmation_hash,
            )
        )
        await session.commit()
        return bool(result.rowcount)


async def begin_booking_invocation(
    launch_id: int,
    telegram_id: int,
    confirmation_token: str,
    snapshot_hash: str,
    profile_version: int,
    *, assistant_browser_hash: str | None = None, assistant_chat: bool = False,
) -> bool:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        async with async_session_maker() as session:
            await _lock_owner(session, telegram_id)
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            grant_guard = []
            if assistant_browser_hash:
                from database.models import AssistantBrowserGrant, AssistantOwnerReviewGrant
                from bot.services.assistant_pairing import checkout_scope_condition
                active = select(1).select_from(AssistantBrowserGrant).where(
                    AssistantBrowserGrant.browser_hash == assistant_browser_hash,
                    AssistantBrowserGrant.telegram_id == telegram_id,
                    checkout_scope_condition(now), AssistantBrowserGrant.expires_at > now,
                )
                if not assistant_chat:
                    active = active.join(
                        AssistantOwnerReviewGrant,
                        AssistantOwnerReviewGrant.browser_hash == AssistantBrowserGrant.browser_hash,
                    ).where(
                        AssistantOwnerReviewGrant.telegram_id == telegram_id,
                        AssistantOwnerReviewGrant.session_hash.is_not(None),
                        AssistantOwnerReviewGrant.expires_at > now,
                    )
                grant_guard.append(active.exists())
            result = await session.execute(
                update(PassengerWebLaunch)
                .where(
                    *grant_guard,
                    PassengerWebLaunch.id == launch_id,
                    PassengerWebLaunch.telegram_id == telegram_id,
                    PassengerWebLaunch.purpose == "booking",
                    PassengerWebLaunch.session_hash.is_not(None),
                    PassengerWebLaunch.session_expires_at > now,
                    PassengerWebLaunch.expires_at > now,
                    PassengerWebLaunch.checkout_state == "READY",
                    PassengerWebLaunch.confirmation_hash == _hash(confirmation_token),
                    PassengerWebLaunch.snapshot_hash == snapshot_hash,
                    PassengerWebLaunch.confirmed_profile_version == profile_version,
                    exists(
                        select(1).select_from(PassengerProfile)
                        .join(User, User.id == PassengerProfile.user_id)
                        .where(User.telegram_id == telegram_id,
                               PassengerProfile.profile_version == profile_version)
                    ),
                )
                .values(
                    checkout_state="INVOKING",
                    booking_attempted_at=now,
                    booking_status="attempting",
                    confirmation_hash=None,
                )
            )
            await session.commit()
            return bool(result.rowcount)
    except IntegrityError:
        # A different launch for the same offer is already being processed.
        return False


async def finish_booking(launch_id: int, state: str, result_encrypted: bytes | None = None) -> None:
    if state not in {"SUCCEEDED", "UNKNOWN", "FAILED_DEFINITE"}:
        raise ValueError("Invalid checkout terminal state")
    async with async_session_maker() as session:
        await session.execute(
            update(PassengerWebLaunch)
            .where(PassengerWebLaunch.id == launch_id, PassengerWebLaunch.checkout_state == "INVOKING")
            .values(
                checkout_state=state,
                booking_status=state.lower(),
                result_encrypted=(case((PassengerWebLaunch.session_hash.is_not(None), result_encrypted), else_=None)
                                  if result_encrypted is not None else None),
            )
        )
        await session.commit()


async def purge_expired_web_data() -> None:
    """Bound retention even when no user opens the Mini App."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with async_session_maker() as session:
        await session.execute(delete(TelegramInitDataReplay).where(TelegramInitDataReplay.expires_at < now))
        # A party handoff is not a booking record. Remove it as soon as its
        # launch or authenticated session expires instead of retaining counts for days.
        await session.execute(delete(PassengerWebLaunch).where(
            PassengerWebLaunch.purpose == "party",
            or_(
                PassengerWebLaunch.session_expires_at <= now,
                (PassengerWebLaunch.session_expires_at.is_(None)) & (PassengerWebLaunch.expires_at <= now),
            ),
        ))
        await session.execute(
            update(PassengerWebLaunch)
            .where(PassengerWebLaunch.created_at < now - timedelta(hours=2))
            .values(result_encrypted=None, session_hash=None, csrf_hash=None, session_expires_at=None)
        )
        await session.execute(
            delete(PassengerWebLaunch).where(
                PassengerWebLaunch.created_at < now - timedelta(days=7),
                or_(
                    PassengerWebLaunch.checkout_state.is_(None),
                    PassengerWebLaunch.checkout_state.in_(["DRAFT", "READY", "FAILED_DEFINITE"]),
                ),
            )
        )
        await session.commit()


async def save_party_counts(owner: int, launch_id: int, version: int, counts: dict) -> bool:
    """Persist only anonymous counts in the short-lived owner-bound launch."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with async_session_maker() as session:
        user = await _lock_owner(session, owner)
        current = await session.scalar(select(PassengerProfile.profile_version).where(PassengerProfile.user_id == user.id))
        if current != version:
            return False
        launch = await session.scalar(select(PassengerWebLaunch).where(
            PassengerWebLaunch.id == launch_id, PassengerWebLaunch.telegram_id == owner,
            PassengerWebLaunch.purpose == "party", PassengerWebLaunch.session_hash.is_not(None),
            PassengerWebLaunch.session_expires_at > now,
        ).with_for_update())
        if launch is None:
            return False
        launch.payload_json = {**launch.payload_json, "counts": counts, "profile_version": version}
        await session.commit()
        return True


async def consume_party_counts(owner: int, token: str, mode: str, day: str) -> dict | None:
    """One-use read. Never decrypt a profile in the Telegram bot process."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with async_session_maker() as session:
        user = await _lock_owner(session, owner)
        launch = await session.scalar(select(PassengerWebLaunch).where(
            PassengerWebLaunch.token_hash == _hash(token), PassengerWebLaunch.telegram_id == owner,
            PassengerWebLaunch.purpose == "party", PassengerWebLaunch.session_hash.is_not(None),
            PassengerWebLaunch.session_expires_at > now,
        ).with_for_update())
        if launch is None:
            return None
        payload = launch.payload_json or {}
        if payload.get("mode") != mode or payload.get("day") != day or not payload.get("counts"):
            return None
        current = await session.scalar(select(PassengerProfile.profile_version).where(PassengerProfile.user_id == user.id))
        if current != payload.get("profile_version"):
            await session.delete(launch)
            await session.commit()
            return None
        counts = payload["counts"]
        await session.delete(launch)
        await session.commit()
        return counts
