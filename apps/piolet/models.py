"""SQLAlchemy 2.x models for PIOLET catalogue, quotes, orders, and thread history."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from shared.db import Base, DecimalString, utcnow


class QuoteStatus(StrEnum):
    ACTIVE = "ACTIVE"
    SUPERSEDED = "SUPERSEDED"
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"


class RequestedMode(StrEnum):
    AREA = "AREA"
    UNITS = "UNITS"


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (CheckConstraint("stock_qty >= 0", name="ck_products_stock_nonneg"),)

    sku: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    unit_surface_m2: Mapped[Decimal] = mapped_column(DecimalString(10, 2))
    unit_price_eur: Mapped[Decimal] = mapped_column(DecimalString(12, 2))
    stock_qty: Mapped[int] = mapped_column(Integer)


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    wa_phone_e164: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    phone_number_id: Mapped[str] = mapped_column(String(64))
    next_quote_number: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ConversationMessage(Base):
    __tablename__ = "conversation_messages"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # "user" | "assistant"
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Quote(Base):
    __tablename__ = "quotes"
    __table_args__ = (
        UniqueConstraint("conversation_id", "quote_number", name="uq_quote_conv_number"),
        Index(
            "uq_quote_one_active_per_conv",
            "conversation_id",
            unique=True,
            sqlite_where=text("status = 'ACTIVE'"),
            postgresql_where=text("status = 'ACTIVE'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    quote_number: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default=QuoteStatus.ACTIVE.value)
    sku: Mapped[str] = mapped_column(ForeignKey("products.sku"))
    product_name: Mapped[str] = mapped_column(String(128))
    requested_mode: Mapped[str] = mapped_column(String(16))
    requested_area_m2: Mapped[Decimal | None] = mapped_column(DecimalString(10, 2), default=None)
    quantity_units: Mapped[int] = mapped_column(Integer)
    covered_area_m2: Mapped[Decimal] = mapped_column(DecimalString(10, 2))
    surplus_area_m2: Mapped[Decimal] = mapped_column(DecimalString(10, 2))
    unit_price_eur: Mapped[Decimal] = mapped_column(DecimalString(12, 2))
    total_eur: Mapped[Decimal] = mapped_column(DecimalString(12, 2))
    replaces_quote_number: Mapped[int | None] = mapped_column(Integer, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("quotes.id"), unique=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    quote_number: Mapped[int] = mapped_column(Integer)
    sku: Mapped[str] = mapped_column(String(32))
    product_name: Mapped[str] = mapped_column(String(128))
    quantity_units: Mapped[int] = mapped_column(Integer)
    unit_price_eur: Mapped[Decimal] = mapped_column(DecimalString(12, 2))
    total_eur: Mapped[Decimal] = mapped_column(DecimalString(12, 2))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
