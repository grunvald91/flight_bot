from datetime import datetime, date, timezone

# Existing DateTime columns store naive UTC; preserve the database contract.
def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)

from sqlalchemy import (
    BigInteger, String, Integer, Float, Boolean, DateTime, Date,
    Text, JSON, LargeBinary, ForeignKey, UniqueConstraint, Index, false,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    first_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utc_now)

    search_history: Mapped[list["SearchHistory"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    favorites: Mapped[list["Favorite"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    subscriptions: Mapped[list["PriceSubscription"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    settings: Mapped["UserSettings"] = relationship(back_populates="user", uselist=False, cascade="all, delete-orphan")


class SearchHistory(Base):
    __tablename__ = "search_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    origin: Mapped[str] = mapped_column(String(10), nullable=False)
    destination: Mapped[str | None] = mapped_column(String(10), nullable=True)
    depart_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    return_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    search_type: Mapped[str] = mapped_column(String(20), nullable=False)  # "route" | "cheapest"
    results_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utc_now)

    user: Mapped["User"] = relationship(back_populates="search_history")


class Favorite(Base):
    __tablename__ = "favorites"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    origin: Mapped[str] = mapped_column(String(10), nullable=False)
    destination: Mapped[str] = mapped_column(String(10), nullable=False)
    price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    airline: Mapped[str | None] = mapped_column(String(100), nullable=True)
    link: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utc_now)

    user: Mapped["User"] = relationship(back_populates="favorites")

    __table_args__ = (
        UniqueConstraint("user_id", "origin", "destination", name="uq_user_route"),
    )


class PriceCache(Base):
    __tablename__ = "price_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cache_key: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    response_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utc_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class PriceSubscription(Base):
    __tablename__ = "price_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    origin: Mapped[str] = mapped_column(String(120), nullable=False)
    destination: Mapped[str] = mapped_column(String(120), nullable=False)
    transport: Mapped[str] = mapped_column(String(12), nullable=False, default="avia", server_default="avia")
    depart_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    return_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    max_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    min_price_drop: Mapped[int | None] = mapped_column(Integer, nullable=True)  # мин. снижение для уведомления
    last_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_paused: Mapped[bool] = mapped_column(Boolean, default=False)
    notify_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utc_now)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped["User"] = relationship(back_populates="subscriptions")


class RequestLog(Base):
    __tablename__ = "request_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    first_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    request_type: Mapped[str] = mapped_column(String(50), nullable=False)  # "command" | "inline" | "callback" | "message"
    request_data: Mapped[str | None] = mapped_column(Text, nullable=True)  # текст запроса / callback_data
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utc_now, index=True)


class UserSettings(Base):
    __tablename__ = "user_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)

    # Фильтры рейсов
    direct_flights_only: Mapped[bool] = mapped_column(Boolean, default=False)
    # Последний выбор переключателя «Без пересадок» в поиске («Дешёвые на месяц» и «Дешёвые за границу»).
    # Отдельно от direct_flights_only, который относится к уведомлениям о ценах.
    search_direct_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    notifications_enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    # Настройки уведомлений
    min_price_drop: Mapped[int | None] = mapped_column(Integer, nullable=True)  # переопределяет глобальный MIN_PRICE_DROP

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utc_now, onupdate=_utc_now)

    user: Mapped["User"] = relationship(back_populates="settings")


class PassengerProfile(Base):
    """Encrypted passenger data. No personal field is stored in plaintext."""

    __tablename__ = "passenger_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    encrypted_payload: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    # Nullable only for pre-migration rows; crypto refuses legacy PP2 envelopes.
    profile_id: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True)
    wrapped_dek: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    kek_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    key_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    profile_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=_utc_now,
        onupdate=_utc_now,
        nullable=False,
    )


class PassengerWebLaunch(Base):
    """Short-lived, single-use bridge from a Telegram button to the HTTPS form."""

    __tablename__ = "passenger_web_launches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    purpose: Mapped[str] = mapped_column(String(20), nullable=False)
    payload_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    session_hash: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True, index=True)
    csrf_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    checkout_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    checkout_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    snapshot_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_profile_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    confirmation_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    booking_attempted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    booking_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    result_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utc_now, nullable=False)


class TelegramInitDataReplay(Base):
    __tablename__ = "telegram_init_data_replays"

    init_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utc_now, nullable=False)


Index(
    "uq_passenger_checkout_provider_attempt",
    PassengerWebLaunch.telegram_id,
    PassengerWebLaunch.checkout_hash,
    unique=True,
    postgresql_where=PassengerWebLaunch.checkout_state.in_(["INVOKING", "UNKNOWN", "SUCCEEDED"]),
)


class GroundSearchHistory(Base):
    __tablename__ = "ground_search_history"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    transport: Mapped[str] = mapped_column(String(12), nullable=False)
    origin: Mapped[str] = mapped_column(String(120), nullable=False)
    destination: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utc_now, nullable=False)
    __table_args__ = (Index("ix_ground_history_owner_mode", "user_id", "transport", "created_at"),)


class AssistantBrowserGrant(Base):
    """Only token digests and the account that approved checkout; no passenger details."""

    __tablename__ = "assistant_browser_grants"

    browser_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    approval_hash: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, index=True, nullable=True)
    scope: Mapped[str] = mapped_column(String(40), nullable=False, default="prepare_passenger_checkout")
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)



class AssistantFlightQuote(Base):
    """Server-sourced flight selection, with no passenger data."""
    __tablename__ = "assistant_flight_quotes"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    browser_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    launch_id: Mapped[int | None] = mapped_column(Integer, nullable=True, unique=True)
    receipt_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)



class AssistantOwnerReviewGrant(Base):
    """The owner can review a quote independently of the assistant browser."""
    __tablename__ = "assistant_owner_review_grants"

    browser_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    invitation_hash: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    session_hash: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


class AssistantGuestInvitation(Base):
    """Single-use Telegram enrollment, separate from browser and owner review grants."""

    __tablename__ = "assistant_guest_invitations"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    issuer_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, index=True, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


class AssistantSelfServiceSetting(Base):
    """Single bot-wide switch. No row means self-service is disabled."""

    __tablename__ = "assistant_self_service_setting"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_by: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AssistantSelfServiceEnrollment(Base):
    """Admission belongs to the private Telegram account that requested it."""

    __tablename__ = "assistant_self_service_enrollments"
    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


class PurchaseFollowup(Base):
    """User-reported purchase intent; never a provider payment receipt."""
    __tablename__ = "purchase_followups"
    __table_args__ = (
        UniqueConstraint("telegram_id", "trip_key", name="uq_purchase_followup_trip"),
        Index("ix_purchase_followup_due", "state", "due_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    trip_key: Mapped[str] = mapped_column(String(64), nullable=False)
    token: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    trip: Mapped[dict] = mapped_column(JSON, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    due_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

class PurchaseReminder(Base):
    """Durable, owner-confirmed trip departure reminder."""
    __tablename__ = "purchase_reminders"
    __table_args__ = (
        UniqueConstraint("followup_id", "direction", "hours", name="uq_purchase_reminder"),
        Index("ix_purchase_reminder_due", "state", "due_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    followup_id: Mapped[int] = mapped_column(ForeignKey("purchase_followups.id", ondelete="CASCADE"), nullable=False)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    hours: Mapped[int] = mapped_column(Integer, nullable=False)
    departure_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    due_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")

class FlightStatusQuota(Base):
    """Conservative local budget for the dedicated AirLabs key (UTC month)."""
    __tablename__ = "flight_status_quota"

    month: Mapped[str] = mapped_column(String(7), primary_key=True)
    used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class FlightStatusBoard(Base):
    """Shared hourly airport observation; claimed before external requests."""
    __tablename__ = "flight_status_boards"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    rows: Mapped[list | None] = mapped_column(JSON, nullable=True)


class FlightStatusNotice(Base):
    """Last explicit operational change delivered/claimed per owner and flight."""
    __tablename__ = "flight_status_notices"

    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    flight_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    event: Mapped[str] = mapped_column(String(128), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


class MixedConnectionWatch(Base):
    """Explicit owner confirmation of both separately bought tickets."""
    __tablename__ = "mixed_connection_watches"

    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    watch_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    route: Mapped[dict] = mapped_column(JSON, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
