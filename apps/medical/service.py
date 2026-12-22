"""Deterministic fail-closed medical PDF verification and dispatch service."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from apps.medical.models import DispatchStatus, PrescriptionDispatch, VerificationAuditLog
from apps.medical.registry import LoadedRegistry, MedicalRegistryLoader
from apps.medical.settings import MedicalSettings
from shared.config import ConfigLoadError
from shared.db import session_scope, utcnow
from shared.logging import hash_sender, mask_phone
from shared.pdf import PdfValidationError, parse_medical_pdf
from shared.whatsapp.client import WhatsAppClient, WhatsAppError
from shared.whatsapp.phone import normalize_e164
from shared.whatsapp.schemas import InboundWhatsAppMessage

logger = logging.getLogger(__name__)

# Neutral French responses that avoid leaking whether a phone/patient exists.
MSG_GENERIC_REFUSAL = (
    "Nous ne pouvons pas traiter automatiquement ce document. "
    "Veuillez vérifier qu'il s'agit bien de votre bilan au format PDF ou contacter le cabinet."
)
MSG_DUPLICATE_NOTICE = "Ce bilan a déjà été traité. Aucun nouvel envoi n'a été effectué."
MSG_SERVICE_UNAVAILABLE = (
    "Le service de transmission est momentanément indisponible. "
    "Veuillez réessayer plus tard ou contacter le cabinet."
)
MSG_DELIVERY_UNCERTAIN = (
    "L'envoi de votre document n'a pas pu être confirmé. "
    "Si vous ne l'avez pas reçu, veuillez contacter le cabinet."
)
MSG_PRESCRIPTION_CAPTION = "Voici votre ordonnance autorisée par le médecin."

# A claim still in a pre-send state after this delay belongs to a crashed worker.
STALE_CLAIM_AFTER = timedelta(minutes=5)
_PRE_SEND_STATUSES = (DispatchStatus.CLAIMED.value, DispatchStatus.UPLOADED.value)
_UNCONFIRMED_STATUSES = (DispatchStatus.SENDING.value, DispatchStatus.DELIVERY_UNCERTAIN.value)


def _is_retryable(dispatch: PrescriptionDispatch) -> bool:
    """True only when the prescription certainly never left (failed or crashed before sending)."""
    if dispatch.status == DispatchStatus.FAILED_RETRYABLE.value:
        return True
    updated_at = dispatch.updated_at
    if updated_at.tzinfo is None:  # SQLite returns naive UTC datetimes.
        updated_at = updated_at.replace(tzinfo=UTC)
    return dispatch.status in _PRE_SEND_STATUSES and updated_at < utcnow() - STALE_CLAIM_AFTER


@dataclass(frozen=True)
class ProcessResult:
    outcome: str
    reason_code: str


class MedicalDispatchService:
    """Zero-LLM pipeline: verify sender + registry + inbound PDF + outbound PDF + send."""

    def __init__(
        self,
        *,
        settings: MedicalSettings,
        session_factory: sessionmaker[Session],
        registry_loader: MedicalRegistryLoader,
        whatsapp_client: WhatsAppClient,
    ) -> None:
        self._settings = settings
        self._sf = session_factory
        self._registry_loader = registry_loader
        self._wa = whatsapp_client

    def _audit(
        self,
        *,
        provider_message_id: str,
        sender_ref: str,
        outcome: str,
        reason_code: str,
        patient_id: str | None = None,
        bilan_sha256: str | None = None,
    ) -> None:
        masked = mask_phone(sender_ref)
        hashed = hash_sender(sender_ref, self._settings.audit_hash_salt)
        with session_scope(self._sf) as session:
            session.add(
                VerificationAuditLog(
                    provider_message_id=provider_message_id,
                    sender_masked=masked,
                    sender_hash=hashed,
                    patient_id=patient_id,
                    bilan_sha256=bilan_sha256,
                    outcome=outcome,
                    reason_code=reason_code,
                )
            )
        logger.info(
            "medical_dispatch_decision",
            extra={
                "wamid": provider_message_id,
                "sender": masked,
                "patient_id": patient_id,
                "outcome": outcome,
                "reason_code": reason_code,
            },
        )

    async def _conclude(
        self,
        msg: InboundWhatsAppMessage,
        outcome: str,
        reason_code: str,
        *,
        sender: str | None = None,
        patient_id: str | None = None,
        bilan_sha256: str | None = None,
        notify: str | None = None,
    ) -> ProcessResult:
        """Audit the decision, optionally notify the patient, and build the result."""
        recipient = sender or msg.sender_raw
        self._audit(
            provider_message_id=msg.message_id,
            sender_ref=recipient,
            patient_id=patient_id,
            bilan_sha256=bilan_sha256,
            outcome=outcome,
            reason_code=reason_code,
        )
        if notify is not None:
            try:
                await self._wa.send_text(
                    phone_number_id=msg.phone_number_id, to=recipient, body=notify
                )
            except WhatsAppError:
                logger.warning("medical_notify_failed", extra={"sender": mask_phone(recipient)})
        return ProcessResult(outcome, reason_code)

    def _claim_or_inspect(
        self,
        *,
        provider_message_id: str,
        patient_id: str,
        recipient_e164: str,
        bilan_sha256: str,
        prescription_filename: str,
        prescription_sha256: str,
    ) -> tuple[str, PrescriptionDispatch | None]:
        """Atomically claim the dispatch slot before any outbound Meta HTTP call.

        `provider_message_id` identifies the owner of the claim: taking over a retryable
        dispatch replaces it, so a slow previous worker can no longer send.
        """
        with session_scope(self._sf) as session:
            existing_msg = session.scalar(
                select(PrescriptionDispatch).where(
                    PrescriptionDispatch.provider_message_id == provider_message_id
                )
            )
            if existing_msg is not None:
                return "DUPLICATE_MESSAGE", existing_msg

            existing_doc = session.scalar(
                select(PrescriptionDispatch)
                .where(
                    PrescriptionDispatch.patient_id == patient_id,
                    PrescriptionDispatch.bilan_sha256 == bilan_sha256,
                )
                .with_for_update()
            )
            if existing_doc is not None:
                if not _is_retryable(existing_doc):
                    return "DUPLICATE_DOCUMENT", existing_doc
                # Restart from scratch: the doctor may have replaced the prescription since.
                existing_doc.provider_message_id = provider_message_id
                existing_doc.recipient_e164 = recipient_e164
                existing_doc.prescription_filename = prescription_filename
                existing_doc.prescription_sha256 = prescription_sha256
                existing_doc.status = DispatchStatus.CLAIMED.value
                existing_doc.outbound_media_id = None
                existing_doc.last_error = None
                return "CLAIMED", existing_doc

            row = PrescriptionDispatch(
                provider_message_id=provider_message_id,
                patient_id=patient_id,
                recipient_e164=recipient_e164,
                bilan_sha256=bilan_sha256,
                prescription_filename=prescription_filename,
                prescription_sha256=prescription_sha256,
                status=DispatchStatus.CLAIMED.value,
            )
            session.add(row)
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                return "DUPLICATE_DOCUMENT", None
            return "CLAIMED", row

    def _update_dispatch(
        self, dispatch: PrescriptionDispatch, status: DispatchStatus, **values: Any
    ) -> bool:
        """Advance the state machine; return False if another message took over the claim."""
        with session_scope(self._sf) as session:
            result = session.execute(
                update(PrescriptionDispatch)
                .where(
                    PrescriptionDispatch.id == dispatch.id,
                    PrescriptionDispatch.provider_message_id == dispatch.provider_message_id,
                )
                .values(status=status.value, **values)
            )
            return result.rowcount == 1

    async def process_message(self, msg: InboundWhatsAppMessage) -> ProcessResult:
        """Execute all deterministic gates before sending a pre-authorized prescription."""
        # Gate 1: Load registry dynamically (fail closed on missing/corrupt YAML).
        try:
            registry: LoadedRegistry = self._registry_loader.load()
        except ConfigLoadError:
            return await self._conclude(
                msg, "REJECTED", "CONFIG_INVALID", notify=MSG_SERVICE_UNAVAILABLE
            )

        expected_phone_id = (
            self._settings.medical_phone_number_id.strip() or registry.doctor_phone_number_id
        )
        if msg.phone_number_id != expected_phone_id:
            return await self._conclude(msg, "IGNORED", "WRONG_PHONE_NUMBER_ID")

        # Gate 2: Normalize sender phone to strict E.164.
        try:
            sender = normalize_e164(msg.sender_raw)
        except ValueError:
            return await self._conclude(msg, "REJECTED", "INVALID_SENDER_PHONE")

        # Gate 3: Require a PDF document message.
        if msg.message_type != "document" or not msg.media_id:
            return await self._conclude(
                msg, "REJECTED", "NOT_A_DOCUMENT", sender=sender, notify=MSG_GENERIC_REFUSAL
            )
        if (msg.mime_type or "").split(";", 1)[0].strip().lower() != "application/pdf":
            return await self._conclude(
                msg, "REJECTED", "INVALID_MIME_TYPE", sender=sender, notify=MSG_GENERIC_REFUSAL
            )

        # Gate 4: Lookup sender and verify explicit authorization flag.
        entry = registry.by_phone.get(sender)
        if entry is None:
            return await self._conclude(
                msg, "REJECTED", "SENDER_NOT_REGISTERED", sender=sender, notify=MSG_GENERIC_REFUSAL
            )
        patient_id = entry.patient_id
        if not entry.authorized:
            return await self._conclude(
                msg,
                "REJECTED",
                "PRESCRIPTION_NOT_AUTHORIZED",
                sender=sender,
                patient_id=patient_id,
                notify=MSG_GENERIC_REFUSAL,
            )

        # Gate 5: Download and strictly validate inbound lab-result PDF.
        max_bytes = self._settings.medical_max_pdf_bytes
        max_pages = self._settings.medical_max_pdf_pages
        try:
            media = await self._wa.download_media(media_id=msg.media_id, max_bytes=max_bytes)
            bilan = parse_medical_pdf(
                media.content, expected_kind="bilan", max_bytes=max_bytes, max_pages=max_pages
            )
        except (WhatsAppError, PdfValidationError) as exc:
            return await self._conclude(
                msg,
                "REJECTED",
                exc.code if isinstance(exc, PdfValidationError) else "MEDIA_DOWNLOAD_FAILED",
                sender=sender,
                patient_id=patient_id,
                notify=MSG_GENERIC_REFUSAL,
            )

        async def conclude(
            outcome: str, reason_code: str, notify: str | None = None
        ) -> ProcessResult:
            return await self._conclude(
                msg,
                outcome,
                reason_code,
                sender=sender,
                patient_id=patient_id,
                bilan_sha256=bilan.sha256,
                notify=notify,
            )

        # Gate 6: Cross-check extracted PDF patient ID against mapped sender.
        if bilan.patient_id != patient_id:
            return await conclude("REJECTED", "PATIENT_ID_MISMATCH", MSG_GENERIC_REFUSAL)

        # Gate 7: Resolve prescription file safely and self-check its PDF contents.
        try:
            rx_path = registry.resolve_prescription_path(entry)
            rx_bytes = rx_path.read_bytes()
            rx_pdf = parse_medical_pdf(
                rx_bytes, expected_kind="ordonnance", max_bytes=max_bytes, max_pages=max_pages
            )
        except (ConfigLoadError, OSError, PdfValidationError):
            return await conclude("REJECTED", "PRESCRIPTION_FILE_INVALID", MSG_GENERIC_REFUSAL)
        if rx_pdf.patient_id != patient_id:
            return await conclude("REJECTED", "PRESCRIPTION_PATIENT_MISMATCH", MSG_GENERIC_REFUSAL)

        # Gate 8: Atomic idempotency claim BEFORE calling Meta upload/send.
        action, dispatch = self._claim_or_inspect(
            provider_message_id=msg.message_id,
            patient_id=patient_id,
            recipient_e164=sender,
            bilan_sha256=bilan.sha256,
            prescription_filename=rx_path.name,
            prescription_sha256=rx_pdf.sha256,
        )
        if action == "DUPLICATE_MESSAGE":
            return await conclude("IGNORED", "DUPLICATE_MESSAGE")
        if action == "DUPLICATE_DOCUMENT" or dispatch is None:
            unconfirmed = dispatch is not None and dispatch.status in _UNCONFIRMED_STATUSES
            notice = MSG_DELIVERY_UNCERTAIN if unconfirmed else MSG_DUPLICATE_NOTICE
            return await conclude("IGNORED", "DUPLICATE_DOCUMENT", notice)

        # Step 8a: Upload the prescription PDF (nothing is visible to the patient yet).
        try:
            outbound_media_id = await self._wa.upload_media(
                phone_number_id=expected_phone_id,
                filename=rx_path.name,
                content=rx_bytes,
                mime_type="application/pdf",
            )
        except WhatsAppError as exc:
            self._update_dispatch(
                dispatch, DispatchStatus.FAILED_RETRYABLE, last_error=str(exc)[:500]
            )
            return await conclude("FAILED", "UPLOAD_FAILED", MSG_SERVICE_UNAVAILABLE)
        self._update_dispatch(
            dispatch, DispatchStatus.UPLOADED, outbound_media_id=outbound_media_id
        )

        # Step 8b: Transition to SENDING before send_document to prevent blind double-send.
        if not self._update_dispatch(dispatch, DispatchStatus.SENDING):
            return await conclude("IGNORED", "DUPLICATE_DOCUMENT")
        try:
            outbound_message_id = await self._wa.send_document(
                phone_number_id=expected_phone_id,
                to=sender,
                media_id=outbound_media_id,
                filename=rx_path.name,
                caption=MSG_PRESCRIPTION_CAPTION,
            )
        except WhatsAppError as exc:
            # A definite rejection is safe to retry; an ambiguous failure never is.
            status = (
                DispatchStatus.DELIVERY_UNCERTAIN
                if exc.uncertain
                else DispatchStatus.FAILED_RETRYABLE
            )
            self._update_dispatch(dispatch, status, last_error=str(exc)[:500])
            if exc.uncertain:
                return await conclude("FAILED", "DELIVERY_UNCERTAIN", MSG_DELIVERY_UNCERTAIN)
            return await conclude("FAILED", "SEND_REJECTED", MSG_SERVICE_UNAVAILABLE)

        self._update_dispatch(
            dispatch, DispatchStatus.SENT, outbound_message_id=outbound_message_id
        )
        return await conclude("SENT", "PRESCRIPTION_SENT")
