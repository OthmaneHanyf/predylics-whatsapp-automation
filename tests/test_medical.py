"""Tests for Exercice 2 — fail-closed medical PDF automation."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.medical.app import create_medical_app
from apps.medical.models import DispatchStatus, PrescriptionDispatch, VerificationAuditLog
from apps.medical.registry import MedicalRegistryLoader
from apps.medical.service import (
    MSG_DELIVERY_UNCERTAIN,
    MSG_DUPLICATE_NOTICE,
    MSG_SERVICE_UNAVAILABLE,
    MedicalDispatchService,
)
from apps.medical.settings import MedicalSettings
from shared.db import Base, create_db_engine, create_session_factory, utcnow
from shared.whatsapp.client import DownloadedMedia, RecordingWhatsAppClient, WhatsAppError
from shared.whatsapp.schemas import InboundWhatsAppMessage
from shared.whatsapp.webhook import compute_meta_signature


def _write_registry(
    path: Path,
    prescriptions_dir: Path,
    *,
    phone_id: str = "doc-phone-1",
    p01_file: str = "ordonnance-P01.pdf",
    p01_auth: bool = True,
    p01_phone: str = "+33611111111",
    p02_file: str = "ordonnance-P02.pdf",
    p02_auth: bool = True,
    p02_phone: str = "+33622222222",
) -> None:
    content = f"""
doctor_phone_number_id: "{phone_id}"
prescriptions_dir: "{prescriptions_dir}"
patients:
  - patient_id: "P01"
    phone: "{p01_phone}"
    prescription_file: "{p01_file}"
    authorized: {str(p01_auth).lower()}
  - patient_id: "P02"
    phone: "{p02_phone}"
    prescription_file: "{p02_file}"
    authorized: {str(p02_auth).lower()}
"""
    path.write_text(content.strip() + "\n", encoding="utf-8")


def _make_service(
    tmp_path: Path,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
    *,
    phone_id_override: str = "",
) -> tuple[MedicalDispatchService, RecordingWhatsAppClient, Path, Path, object]:
    rx_dir = tmp_path / "rx"
    rx_dir.mkdir(exist_ok=True)
    (rx_dir / "ordonnance-P01.pdf").write_bytes(ordonnance_p01_bytes)
    (rx_dir / "ordonnance-P02.pdf").write_bytes(ordonnance_p02_bytes)
    reg_path = tmp_path / "registry.yaml"
    _write_registry(reg_path, rx_dir)

    settings = MedicalSettings(
        app_env="test",
        medical_database_url=f"sqlite:///{tmp_path / 'medical.db'}",
        medical_registry_path=reg_path,
        medical_phone_number_id=phone_id_override,
        audit_hash_salt="test-salt",
    )
    engine = create_db_engine(settings.medical_database_url)
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)
    wa = RecordingWhatsAppClient()
    loader = MedicalRegistryLoader(reg_path)
    service = MedicalDispatchService(
        settings=settings,
        session_factory=sf,
        registry_loader=loader,
        whatsapp_client=wa,
    )
    return service, wa, reg_path, rx_dir, sf


def _doc_msg(
    message_id: str,
    sender: str,
    media_id: str,
    *,
    phone_number_id: str = "doc-phone-1",
    mime_type: str = "application/pdf",
) -> InboundWhatsAppMessage:
    return InboundWhatsAppMessage(
        phone_number_id=phone_number_id,
        message_id=message_id,
        sender_raw=sender,
        message_type="document",
        media_id=media_id,
        mime_type=mime_type,
        filename="bilan.pdf",
    )


def _age_dispatches(sf: Any) -> None:
    """Pretend every dispatch was last touched long ago."""
    with sf() as session:
        session.execute(
            update(PrescriptionDispatch).values(updated_at=utcnow() - timedelta(minutes=10))
        )
        session.commit()


async def test_happy_path_p01_and_p02_and_fr_phone_variants(
    tmp_path: Path,
    bilan_p01_bytes: bytes,
    bilan_p02_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    service, wa, _reg, _rx, sf = _make_service(tmp_path, ordonnance_p01_bytes, ordonnance_p02_bytes)
    wa.media_store["m1"] = DownloadedMedia(content=bilan_p01_bytes, mime_type="application/pdf")
    wa.media_store["m2"] = DownloadedMedia(content=bilan_p02_bytes, mime_type="application/pdf")

    # Meta sends '+'-less digits for P01 and French local format for P02.
    r1 = await service.process_message(_doc_msg("w1", "33611111111", "m1"))
    r2 = await service.process_message(_doc_msg("w2", "06 22 22 22 22", "m2"))

    assert r1.outcome == "SENT" and r1.reason_code == "PRESCRIPTION_SENT"
    assert r2.outcome == "SENT" and r2.reason_code == "PRESCRIPTION_SENT"
    assert len(wa.sent_messages) == 2
    assert wa.sent_messages[0].kind == "document"
    assert wa.sent_messages[0].filename == "ordonnance-P01.pdf"
    assert wa.sent_messages[0].to == "+33611111111"
    assert wa.sent_messages[1].filename == "ordonnance-P02.pdf"
    assert wa.sent_messages[1].to == "+33622222222"

    # Privacy-safe audit logs never store raw phone numbers.
    with sf() as session:  # type: ignore[operator]
        logs = list(session.scalars(select(VerificationAuditLog)))
        assert len(logs) == 2
        assert all("+33611111111" not in log.sender_masked for log in logs)


async def test_rejects_patient_mismatch_and_uploaded_ordonnance(
    tmp_path: Path,
    bilan_p02_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    service, wa, _reg, _rx, _sf = _make_service(
        tmp_path, ordonnance_p01_bytes, ordonnance_p02_bytes
    )
    wa.media_store["m_mismatch"] = DownloadedMedia(
        content=bilan_p02_bytes, mime_type="application/pdf"
    )
    wa.media_store["m_wrong_kind"] = DownloadedMedia(
        content=ordonnance_p01_bytes, mime_type="application/pdf"
    )

    r1 = await service.process_message(_doc_msg("w_mm", "33611111111", "m_mismatch"))
    r2 = await service.process_message(_doc_msg("w_wk", "33611111111", "m_wrong_kind"))

    assert r1.outcome == "REJECTED" and r1.reason_code == "PATIENT_ID_MISMATCH"
    assert r2.outcome == "REJECTED" and r2.reason_code == "PDF_WRONG_KIND"
    assert all(m.kind == "text" for m in wa.sent_messages)
    assert all("P02" not in (m.body or "") for m in wa.sent_messages)


async def test_rejects_swapped_prescription_file_on_disk(
    tmp_path: Path,
    bilan_p01_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    service, wa, reg_path, rx_dir, _sf = _make_service(
        tmp_path, ordonnance_p01_bytes, ordonnance_p02_bytes
    )
    # Doctor accidentally points P01 to P02's prescription file.
    _write_registry(reg_path, rx_dir, p01_file="ordonnance-P02.pdf")
    wa.media_store["m1"] = DownloadedMedia(content=bilan_p01_bytes, mime_type="application/pdf")

    res = await service.process_message(_doc_msg("w_swap", "33611111111", "m1"))
    assert res.outcome == "REJECTED"
    assert res.reason_code == "PRESCRIPTION_PATIENT_MISMATCH"
    assert all(m.kind != "document" for m in wa.sent_messages)


async def test_dynamic_reload_revocation_and_corrupt_yaml_fail_closed(
    tmp_path: Path,
    bilan_p01_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    service, wa, reg_path, rx_dir, _sf = _make_service(
        tmp_path, ordonnance_p01_bytes, ordonnance_p02_bytes
    )
    wa.media_store["m1"] = DownloadedMedia(content=bilan_p01_bytes, mime_type="application/pdf")

    # Revoke authorization live without restarting.
    _write_registry(reg_path, rx_dir, p01_auth=False)
    r_revoked = await service.process_message(_doc_msg("w_rev", "33611111111", "m1"))
    assert r_revoked.outcome == "REJECTED"
    assert r_revoked.reason_code == "PRESCRIPTION_NOT_AUTHORIZED"

    # Re-authorize, load once to warm cache, then corrupt YAML -> must fail closed!
    _write_registry(reg_path, rx_dir, p01_auth=True)
    reg_path.write_text("doctor_phone_number_id: [broken\n", encoding="utf-8")
    r_corrupt = await service.process_message(_doc_msg("w_bad", "33611111111", "m1"))
    assert r_corrupt.outcome == "REJECTED"
    assert r_corrupt.reason_code == "CONFIG_INVALID"
    assert wa.sent_messages[-1].body == MSG_SERVICE_UNAVAILABLE


async def test_rejects_path_traversal_in_registry(
    tmp_path: Path,
    bilan_p01_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    service, wa, reg_path, rx_dir, _sf = _make_service(
        tmp_path, ordonnance_p01_bytes, ordonnance_p02_bytes
    )
    _write_registry(reg_path, rx_dir, p01_file="../ordonnance-P01.pdf")
    wa.media_store["m1"] = DownloadedMedia(content=bilan_p01_bytes, mime_type="application/pdf")

    res = await service.process_message(_doc_msg("w_trav", "33611111111", "m1"))
    assert res.outcome == "REJECTED"
    assert res.reason_code == "CONFIG_INVALID"
    assert all(m.kind != "document" for m in wa.sent_messages)


async def test_duplicate_document_and_concurrent_race_send_only_once(
    tmp_path: Path,
    bilan_p01_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    service, wa, _reg, _rx, _sf = _make_service(
        tmp_path, ordonnance_p01_bytes, ordonnance_p02_bytes
    )
    wa.media_store["m1"] = DownloadedMedia(content=bilan_p01_bytes, mime_type="application/pdf")

    # Fire two distinct WhatsApp message IDs carrying identical bilan bytes simultaneously.
    results = await asyncio.gather(
        service.process_message(_doc_msg("w_race_1", "33611111111", "m1")),
        service.process_message(_doc_msg("w_race_2", "33611111111", "m1")),
    )
    outcomes = sorted(r.reason_code for r in results)
    assert outcomes == ["DUPLICATE_DOCUMENT", "PRESCRIPTION_SENT"]
    doc_sends = [m for m in wa.sent_messages if m.kind == "document"]
    assert len(doc_sends) == 1
    assert any(m.body == MSG_DUPLICATE_NOTICE for m in wa.sent_messages)


async def test_send_timeout_marks_delivery_uncertain_without_blind_retry(
    tmp_path: Path,
    bilan_p01_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    service, wa, _reg, _rx, sf = _make_service(tmp_path, ordonnance_p01_bytes, ordonnance_p02_bytes)
    wa.media_store["m1"] = DownloadedMedia(content=bilan_p01_bytes, mime_type="application/pdf")

    async def _timeout_send(**_kwargs: object) -> str:
        raise WhatsAppError("timeout", uncertain=True)

    wa.send_document = _timeout_send  # type: ignore[method-assign]

    res1 = await service.process_message(_doc_msg("w_t1", "33611111111", "m1"))
    assert res1.reason_code == "DELIVERY_UNCERTAIN"

    # A second webhook with the same PDF must NOT blind-retry an uncertain send.
    res2 = await service.process_message(_doc_msg("w_t2", "33611111111", "m1"))
    assert res2.reason_code == "DUPLICATE_DOCUMENT"
    # The patient is told the truth both times, never "already processed".
    assert [m.body for m in wa.sent_messages] == [MSG_DELIVERY_UNCERTAIN] * 2

    with sf() as session:  # type: ignore[operator]
        row = session.scalar(select(PrescriptionDispatch))
        assert row is not None
        assert row.status == DispatchStatus.DELIVERY_UNCERTAIN.value


async def test_rejected_send_can_be_retried_with_the_current_prescription(
    tmp_path: Path,
    bilan_p01_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    service, wa, _reg, rx_dir, _sf = _make_service(
        tmp_path, ordonnance_p01_bytes, ordonnance_p02_bytes
    )
    wa.media_store["m1"] = DownloadedMedia(content=bilan_p01_bytes, mime_type="application/pdf")
    real_send = wa.send_document

    async def _rejected_send(**_kwargs: object) -> str:
        raise WhatsAppError("Meta API rejected document (400)")

    wa.send_document = _rejected_send  # type: ignore[method-assign]
    first = await service.process_message(_doc_msg("w_r1", "33611111111", "m1"))
    assert first.reason_code == "SEND_REJECTED"
    assert wa.sent_messages[-1].body == MSG_SERVICE_UNAVAILABLE

    # The doctor updates the prescription before the patient tries again.
    updated_pdf = ordonnance_p01_bytes + b"\n% v2\n"
    (rx_dir / "ordonnance-P01.pdf").write_bytes(updated_pdf)
    wa.send_document = real_send  # type: ignore[method-assign]
    second = await service.process_message(_doc_msg("w_r2", "33611111111", "m1"))

    assert second.reason_code == "PRESCRIPTION_SENT"
    sent = wa.sent_messages[-1]
    assert sent.kind == "document" and sent.media_id is not None
    assert wa.uploaded_media[sent.media_id][1] == updated_pdf


async def test_crash_before_sending_is_recovered_once_the_claim_is_stale(
    tmp_path: Path,
    bilan_p01_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    service, wa, _reg, _rx, sf = _make_service(tmp_path, ordonnance_p01_bytes, ordonnance_p02_bytes)
    wa.media_store["m1"] = DownloadedMedia(content=bilan_p01_bytes, mime_type="application/pdf")
    real_upload = wa.upload_media

    async def _crash(**_kwargs: object) -> str:
        raise RuntimeError("worker killed")

    wa.upload_media = _crash  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await service.process_message(_doc_msg("w_c1", "33611111111", "m1"))
    wa.upload_media = real_upload  # type: ignore[method-assign]

    # A recent claim may still be in progress: do not risk a double send.
    recent = await service.process_message(_doc_msg("w_c2", "33611111111", "m1"))
    assert recent.reason_code == "DUPLICATE_DOCUMENT"

    _age_dispatches(sf)
    recovered = await service.process_message(_doc_msg("w_c3", "33611111111", "m1"))
    assert recovered.reason_code == "PRESCRIPTION_SENT"


async def test_slow_worker_cannot_send_after_losing_its_claim(
    tmp_path: Path,
    bilan_p01_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    service, wa, _reg, _rx, sf = _make_service(tmp_path, ordonnance_p01_bytes, ordonnance_p02_bytes)
    wa.media_store["m1"] = DownloadedMedia(content=bilan_p01_bytes, mime_type="application/pdf")
    real_upload = wa.upload_media

    async def _slow_upload(**kwargs: Any) -> str:
        # While w_s1 uploads, its claim expires and w_s2 takes over and delivers.
        wa.upload_media = real_upload  # type: ignore[method-assign]
        _age_dispatches(sf)
        takeover = await service.process_message(_doc_msg("w_s2", "33611111111", "m1"))
        assert takeover.reason_code == "PRESCRIPTION_SENT"
        return await real_upload(**kwargs)

    wa.upload_media = _slow_upload  # type: ignore[method-assign]
    late = await service.process_message(_doc_msg("w_s1", "33611111111", "m1"))

    assert late.outcome == "IGNORED"
    assert len([m for m in wa.sent_messages if m.kind == "document"]) == 1


async def test_rejects_unknown_sender(
    tmp_path: Path,
    bilan_p01_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    service, wa, _reg, _rx, _sf = _make_service(
        tmp_path, ordonnance_p01_bytes, ordonnance_p02_bytes
    )
    wa.media_store["m1"] = DownloadedMedia(content=bilan_p01_bytes, mime_type="application/pdf")
    res = await service.process_message(_doc_msg("w_unk", "33699999999", "m1"))
    assert res.outcome == "REJECTED" and res.reason_code == "SENDER_NOT_REGISTERED"
    assert all(m.kind != "document" for m in wa.sent_messages)


def test_medical_webhook_hmac_challenge_and_dedup(
    tmp_path: Path,
    bilan_p01_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    rx_dir = tmp_path / "rx"
    rx_dir.mkdir()
    (rx_dir / "ordonnance-P01.pdf").write_bytes(ordonnance_p01_bytes)
    (rx_dir / "ordonnance-P02.pdf").write_bytes(ordonnance_p02_bytes)
    reg_path = tmp_path / "registry.yaml"
    _write_registry(reg_path, rx_dir)

    wa = RecordingWhatsAppClient(
        media_store={"med1": DownloadedMedia(content=bilan_p01_bytes, mime_type="application/pdf")}
    )
    settings = MedicalSettings(
        app_env="test",
        meta_app_secret="sec",
        meta_webhook_verify_token="ver",
        medical_database_url=f"sqlite:///{tmp_path / 'api.db'}",
        medical_registry_path=reg_path,
    )
    app = create_medical_app(settings=settings, whatsapp_client=wa)

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        ok_chal = client.get(
            "/webhook",
            params={"hub.mode": "subscribe", "hub.verify_token": "ver", "hub.challenge": "ok42"},
        )
        assert ok_chal.status_code == 200 and ok_chal.text == "ok42"

        payload = (
            b'{"object":"whatsapp_business_account","entry":[{"changes":[{"field":"messages",'
            b'"value":{"metadata":{"phone_number_id":"doc-phone-1"},"messages":[{"id":"wamid.1",'
            b'"from":"33611111111","type":"document","document":{"id":"med1",'
            b'"mime_type":"application/pdf","filename":"bilan-P01.pdf"}}]}}]}]}'
        )
        assert client.post("/webhook", content=payload).status_code == 401

        sig = compute_meta_signature(payload, "sec")
        r1 = client.post("/webhook", content=payload, headers={"X-Hub-Signature-256": sig})
        r2 = client.post("/webhook", content=payload, headers={"X-Hub-Signature-256": sig})
        assert r1.status_code == 200 and r2.status_code == 200

    assert len([m for m in wa.sent_messages if m.kind == "document"]) == 1
