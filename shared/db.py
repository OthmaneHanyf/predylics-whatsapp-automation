"""Cross-dialect SQLAlchemy 2.x setup (SQLite WAL default, PostgreSQL ready)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import DateTime, Engine, String, create_engine, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Dialect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    """Return timezone-aware current UTC datetime."""
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Shared declarative base (each app binds its own Engine/database file)."""


class DecimalString(TypeDecorator[Decimal]):
    """Exact Decimal storage: canonical string on SQLite, NUMERIC on PostgreSQL."""

    impl = String(32)
    cache_ok = True

    def __init__(self, precision: int = 12, scale: int = 2, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.precision = precision
        self.scale = scale
        self._quantizer = Decimal(10) ** (-scale)

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        if dialect.name == "postgresql":
            return dialect.type_descriptor(postgresql.NUMERIC(self.precision, self.scale))
        return dialect.type_descriptor(String(32))

    def process_bind_param(self, value: Decimal | None, dialect: Dialect) -> Any:
        if value is None:
            return None
        quantized = Decimal(value).quantize(self._quantizer)
        if dialect.name == "postgresql":
            return quantized
        return str(quantized)

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        if isinstance(value, Decimal):
            return value.quantize(self._quantizer)
        return Decimal(str(value)).quantize(self._quantizer)


class InboundEvent(Base):
    """Durable deduplication ledger for inbound Meta webhook messages."""

    __tablename__ = "inbound_events"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    provider_message_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    phone_number_id: Mapped[str] = mapped_column(String(64), index=True)
    event_type: Mapped[str] = mapped_column(String(32))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def create_db_engine(database_url: str) -> Engine:
    """Create a SQLAlchemy engine tuned for SQLite WAL concurrency or PostgreSQL."""
    is_sqlite = database_url.startswith("sqlite")
    if not is_sqlite:
        return create_engine(database_url, pool_pre_ping=True)

    is_memory = database_url in {"sqlite://", "sqlite:///:memory:"}
    if not is_memory:
        raw_path = database_url.removeprefix("sqlite:///")
        if raw_path and raw_path != ":memory:":
            Path(raw_path).expanduser().parent.mkdir(parents=True, exist_ok=True)

    engine_kwargs: dict[str, Any] = {
        "connect_args": {"check_same_thread": False, "timeout": 30.0},
    }
    if is_memory:
        engine_kwargs["poolclass"] = StaticPool

    engine = create_engine(database_url, **engine_kwargs)

    @event.listens_for(engine, "connect")
    def _configure_sqlite_connection(dbapi_conn: Any, _connection_record: Any) -> None:
        # Disable Python sqlite3 implicit transactions so SQLAlchemy emits BEGIN IMMEDIATE.
        dbapi_conn.isolation_level = None
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
        finally:
            cursor.close()

    @event.listens_for(engine, "begin")
    def _emit_begin_immediate(conn: Any) -> None:
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Return a sessionmaker configured with expire_on_commit=False."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@contextmanager
def session_scope(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Provide a transactional SQLAlchemy session scope."""
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def register_inbound_event(
    session_factory: sessionmaker[Session],
    *,
    provider_message_id: str,
    phone_number_id: str,
    event_type: str,
) -> bool:
    """Persist an inbound webhook message ID once.

    Returns True if inserted (first sighting), False if duplicate.
    """
    try:
        with session_scope(session_factory) as session:
            session.add(
                InboundEvent(
                    provider_message_id=provider_message_id,
                    phone_number_id=phone_number_id,
                    event_type=event_type,
                )
            )
        return True
    except IntegrityError:
        return False


__all__ = [
    "Base",
    "DecimalString",
    "InboundEvent",
    "create_db_engine",
    "create_session_factory",
    "register_inbound_event",
    "session_scope",
    "utcnow",
]
