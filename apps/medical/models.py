"""SQLAlchemy 2.x models for Exercice 2 dispatch state and privacy-safe audit logs."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from shared.db import Base, utcnow


class DispatchStatus(StrEnum):
    CLAIMED = "CLAIMED"
    UPLOADED = "UPLOADED"
    SENDING = "SENDING"
    SENT = "SENT"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    DELIVERY_UNCERTAIN = "DELIVERY_UNCERTAIN"


class PrescriptionDispatch(Base):
    """Crash-safe, idempotent ledger preventing duplicate prescription sends."""

    __tablename__ = "prescription_dispatches"
    __table_args__ = (
        UniqueConstraint("patient_id", "bilan_sha256", name="uq_dispatch_patient_bilan"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    provider_message_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    patient_id: Mapped[str] = mapped_column(String(64), index=True)
    recipient_e164: Mapped[str] = mapped_column(String(32))
    bilan_sha256: Mapped[str] = mapped_column(String(64), index=True)
    prescription_filename: Mapped[str] = mapped_column(String(255))
    prescription_sha256: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default=DispatchStatus.CLAIMED.value)
    outbound_media_id: Mapped[str | None] = mapped_column(String(255), default=None)
    outbound_message_id: Mapped[str | None] = mapped_column(String(255), default=None)
    last_error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class VerificationAuditLog(Base):
    """Privacy-safe append-only log of every verification decision (no raw PII)."""

    __tablename__ = "verification_audit_logs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    provider_message_id: Mapped[str] = mapped_column(String(255), index=True)
    sender_masked: Mapped[str] = mapped_column(String(64))
    sender_hash: Mapped[str] = mapped_column(String(64), index=True)
    patient_id: Mapped[str | None] = mapped_column(String(64), default=None)
    bilan_sha256: Mapped[str | None] = mapped_column(String(64), default=None)
    outcome: Mapped[str] = mapped_column(String(32))
    reason_code: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
