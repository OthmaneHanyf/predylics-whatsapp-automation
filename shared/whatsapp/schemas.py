"""Minimal Pydantic v2 schemas for Meta WhatsApp Cloud API webhook payloads."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class TextBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    body: str


class MediaBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    mime_type: str = ""
    sha256: str | None = None
    filename: str | None = None


class RawWebhookMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    from_: str = Field(alias="from")
    timestamp: str | None = None
    type: str
    text: TextBody | None = None
    audio: MediaBody | None = None
    document: MediaBody | None = None


class WebhookMetadata(BaseModel):
    model_config = ConfigDict(extra="ignore")
    phone_number_id: str
    display_phone_number: str | None = None


class WebhookValue(BaseModel):
    model_config = ConfigDict(extra="ignore")
    messaging_product: str | None = None
    metadata: WebhookMetadata
    messages: list[RawWebhookMessage] = Field(default_factory=list)
    statuses: list[dict[str, Any]] = Field(default_factory=list)


class WebhookChange(BaseModel):
    model_config = ConfigDict(extra="ignore")
    field: str | None = None
    value: WebhookValue


class WebhookEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str | None = None
    changes: list[WebhookChange] = Field(default_factory=list)


class WebhookPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")
    object: str | None = None
    entry: list[WebhookEntry] = Field(default_factory=list)


@dataclass(frozen=True)
class InboundWhatsAppMessage:
    """Flattened inbound message extracted from a Meta webhook payload."""

    phone_number_id: str
    message_id: str
    sender_raw: str
    message_type: str
    text: str | None = None
    media_id: str | None = None
    mime_type: str | None = None
    filename: str | None = None


def extract_inbound_messages(payload: WebhookPayload) -> list[InboundWhatsAppMessage]:
    """Extract only inbound messages, cleanly ignoring delivery `statuses[]`."""
    results: list[InboundWhatsAppMessage] = []
    for entry in payload.entry:
        for change in entry.changes:
            if change.field and change.field != "messages":
                continue
            phone_number_id = change.value.metadata.phone_number_id
            for msg in change.value.messages:
                if msg.type == "text":
                    results.append(
                        InboundWhatsAppMessage(
                            phone_number_id=phone_number_id,
                            message_id=msg.id,
                            sender_raw=msg.from_,
                            message_type="text",
                            text=msg.text.body if msg.text else None,
                        )
                    )
                elif msg.type == "audio" and msg.audio:
                    results.append(
                        InboundWhatsAppMessage(
                            phone_number_id=phone_number_id,
                            message_id=msg.id,
                            sender_raw=msg.from_,
                            message_type="audio",
                            media_id=msg.audio.id,
                            mime_type=msg.audio.mime_type,
                        )
                    )
                elif msg.type == "document" and msg.document:
                    results.append(
                        InboundWhatsAppMessage(
                            phone_number_id=phone_number_id,
                            message_id=msg.id,
                            sender_raw=msg.from_,
                            message_type="document",
                            media_id=msg.document.id,
                            mime_type=msg.document.mime_type,
                            filename=msg.document.filename,
                        )
                    )
                else:
                    results.append(
                        InboundWhatsAppMessage(
                            phone_number_id=phone_number_id,
                            message_id=msg.id,
                            sender_raw=msg.from_,
                            message_type=msg.type,
                        )
                    )
    return results
