"""Tests for shared platform utilities (config, DB, HMAC, phone, PDF, client)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import ValidationError

from shared.config import CommonSettings, ConfigLoadError, FailClosedFileCache
from shared.db import (
    Base,
    DecimalString,
    create_db_engine,
    create_session_factory,
    register_inbound_event,
)
from shared.logging import mask_phone
from shared.pdf import PdfValidationError, parse_medical_pdf
from shared.whatsapp.client import MetaGraphWhatsAppClient, WhatsAppError
from shared.whatsapp.phone import normalize_e164
from shared.whatsapp.schemas import WebhookPayload, extract_inbound_messages
from shared.whatsapp.webhook import (
    compute_meta_signature,
    is_webhook_authorized,
    verify_meta_signature,
    verify_webhook_challenge,
)


def test_prod_blocks_unsigned_webhooks() -> None:
    with pytest.raises(ValidationError, match="ALLOW_UNSIGNED_WEBHOOKS"):
        CommonSettings(app_env="prod", allow_unsigned_webhooks=True)


def test_fail_closed_file_cache_clears_on_corrupt_yaml(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text("value: 1\n", encoding="utf-8")
    cache = FailClosedFileCache(cfg, lambda d: int(d["value"]))
    assert cache.get() == 1

    cfg.write_text("value: [broken\n", encoding="utf-8")
    with pytest.raises(ConfigLoadError):
        cache.get()

    cfg.unlink()
    with pytest.raises(ConfigLoadError):
        cache.get()


def test_mask_phone() -> None:
    assert mask_phone("+33612345678") == "+33*******78"
    assert mask_phone(None) == "<unknown>"
    assert mask_phone("12") == "****"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("33612345678", "+33612345678"),
        ("+33612345678", "+33612345678"),
        ("+33 6 12 34 56 78", "+33612345678"),
        ("06 12 34 56 78", "+33612345678"),
        ("0033612345678", "+33612345678"),
    ],
)
def test_normalize_e164_variants(raw: str, expected: str) -> None:
    assert normalize_e164(raw) == expected


def test_normalize_e164_rejects_invalid() -> None:
    with pytest.raises(ValueError):
        normalize_e164("not-a-phone")
    with pytest.raises(ValueError):
        normalize_e164("")


def test_webhook_challenge_and_hmac() -> None:
    assert (
        verify_webhook_challenge(
            mode="subscribe",
            verify_token="tok",
            challenge="12345",
            expected_token="tok",
        )
        == "12345"
    )
    assert (
        verify_webhook_challenge(
            mode="subscribe",
            verify_token="bad",
            challenge="12345",
            expected_token="tok",
        )
        is None
    )

    body = b'{"hello":"world"}'
    sig = compute_meta_signature(body, "secret")
    assert verify_meta_signature(body, sig, "secret") is True
    assert verify_meta_signature(body + b" ", sig, "secret") is False
    assert verify_meta_signature(body, "sha1=abc", "secret") is False

    settings = CommonSettings(app_env="dev", meta_app_secret="secret", allow_unsigned_webhooks=True)
    assert is_webhook_authorized(body, None, settings) is True


def test_extract_inbound_messages_ignores_statuses() -> None:
    payload = WebhookPayload.model_validate(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "metadata": {"phone_number_id": "1001"},
                                "statuses": [{"id": "wamid.s1", "status": "delivered"}],
                                "messages": [
                                    {
                                        "id": "wamid.m1",
                                        "from": "33600000001",
                                        "type": "text",
                                        "text": {"body": "Bonjour"},
                                    }
                                ],
                            },
                        }
                    ]
                }
            ],
        }
    )
    msgs = extract_inbound_messages(payload)
    assert len(msgs) == 1
    assert msgs[0].message_id == "wamid.m1"
    assert msgs[0].phone_number_id == "1001"
    assert msgs[0].text == "Bonjour"


def test_sqlite_inbound_event_dedup_and_decimal_string(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite:///{tmp_path / 'shared.db'}")
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)
    assert (
        register_inbound_event(
            sf, provider_message_id="wamid.1", phone_number_id="1001", event_type="text"
        )
        is True
    )
    assert (
        register_inbound_event(
            sf, provider_message_id="wamid.1", phone_number_id="1001", event_type="text"
        )
        is False
    )

    dt = DecimalString(12, 2)
    sqlite_dialect = engine.dialect
    assert dt.process_bind_param(Decimal("9.2"), sqlite_dialect) == "9.20"
    assert dt.process_result_value("14.8", sqlite_dialect) == Decimal("14.80")
    engine.dispose()


def test_parse_real_fixture_pdfs(
    bilan_p01_bytes: bytes,
    bilan_p02_bytes: bytes,
    ordonnance_p01_bytes: bytes,
    ordonnance_p02_bytes: bytes,
) -> None:
    p1 = parse_medical_pdf(bilan_p01_bytes, expected_kind="bilan")
    assert p1.kind == "bilan"
    assert p1.patient_id == "P01"

    p2 = parse_medical_pdf(bilan_p02_bytes, expected_kind="bilan")
    assert p2.patient_id == "P02"
    assert p1.sha256 != p2.sha256

    o1 = parse_medical_pdf(ordonnance_p01_bytes, expected_kind="ordonnance")
    assert o1.patient_id == "P01"

    o2 = parse_medical_pdf(ordonnance_p02_bytes, expected_kind="ordonnance")
    assert o2.patient_id == "P02"

    # An ordonnance uploaded as a bilan must be rejected deterministically.
    with pytest.raises(PdfValidationError) as exc_info:
        parse_medical_pdf(ordonnance_p01_bytes, expected_kind="bilan")
    assert exc_info.value.code == "PDF_WRONG_KIND"

    with pytest.raises(PdfValidationError) as exc_info2:
        parse_medical_pdf(b"not a pdf", expected_kind="bilan")
    assert exc_info2.value.code == "PDF_INVALID_MAGIC"


@respx.mock
async def test_meta_graph_client_download_strips_auth_on_redirect() -> None:
    respx.get("https://graph.facebook.com/v27.0/med123").mock(
        return_value=httpx.Response(
            200,
            json={
                "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/med123",
                "mime_type": "application/pdf",
            },
        )
    )
    first_hop = respx.get("https://lookaside.fbsbx.com/whatsapp_business/attachments/med123").mock(
        return_value=httpx.Response(302, headers={"Location": "https://cdn.fbcdn.net/file.pdf"})
    )
    second_hop = respx.get("https://cdn.fbcdn.net/file.pdf").mock(
        return_value=httpx.Response(200, content=b"%PDF-1.4\nhello")
    )

    async with httpx.AsyncClient() as http:
        client = MetaGraphWhatsAppClient(access_token="tok-xyz", http_client=http)
        downloaded = await client.download_media(media_id="med123", max_bytes=1024)

    assert downloaded.content.startswith(b"%PDF-")
    assert downloaded.mime_type == "application/pdf"
    assert first_hop.calls[0].request.headers["authorization"] == "Bearer tok-xyz"
    assert "authorization" not in second_hop.calls[0].request.headers


@respx.mock
async def test_meta_graph_client_blocks_disallowed_media_host() -> None:
    respx.get("https://graph.facebook.com/v27.0/medbad").mock(
        return_value=httpx.Response(200, json={"url": "https://evil.example.com/x.pdf"})
    )
    async with httpx.AsyncClient() as http:
        client = MetaGraphWhatsAppClient(access_token="tok-xyz", http_client=http)
        with pytest.raises(WhatsAppError, match="disallowed host"):
            await client.download_media(media_id="medbad", max_bytes=1024)


@pytest.mark.parametrize(
    ("error", "uncertain"),
    [
        (httpx.ConnectError("refused"), False),  # The request never left.
        (httpx.LocalProtocolError("empty token"), False),
        (httpx.ReadTimeout("slow"), True),
        (httpx.ReadError("reset"), True),
        (httpx.RemoteProtocolError("disconnected"), True),
    ],
)
@respx.mock
async def test_meta_graph_client_flags_ambiguous_sends(
    error: httpx.HTTPError, uncertain: bool
) -> None:
    respx.post("https://graph.facebook.com/v27.0/doc1/messages").mock(side_effect=error)
    client = MetaGraphWhatsAppClient(access_token="tok-xyz")
    with pytest.raises(WhatsAppError) as exc_info:
        await client.send_document(
            phone_number_id="doc1", to="+33611111111", media_id="m", filename="o.pdf"
        )
    assert exc_info.value.uncertain is uncertain


def test_non_ascii_signature_and_token_are_rejected_cleanly() -> None:
    assert verify_meta_signature(b"{}", "sha256=é", "secret") is False
    assert (
        verify_webhook_challenge(
            mode="subscribe", verify_token="é", challenge="1", expected_token="token"
        )
        is None
    )
