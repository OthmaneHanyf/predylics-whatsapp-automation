"""Meta WhatsApp Cloud API async client plus recording fake for tests/simulation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urljoin, urlparse

import httpx

# Failures raised before the request left: Meta cannot have accepted the message.
_NEVER_SENT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.LocalProtocolError,
)


class WhatsAppError(RuntimeError):
    """Error raised when communicating with the Meta WhatsApp Cloud API.

    `uncertain` is True when Meta may have accepted the message despite the error.
    """

    def __init__(self, message: str, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain


@dataclass(frozen=True)
class DownloadedMedia:
    """Bytes and MIME type downloaded from WhatsApp media storage."""

    content: bytes
    mime_type: str


class WhatsAppClient(Protocol):
    async def send_text(self, *, phone_number_id: str, to: str, body: str) -> str: ...

    async def download_media(self, *, media_id: str, max_bytes: int) -> DownloadedMedia: ...

    async def upload_media(
        self,
        *,
        phone_number_id: str,
        filename: str,
        content: bytes,
        mime_type: str = "application/pdf",
    ) -> str: ...

    async def send_document(
        self,
        *,
        phone_number_id: str,
        to: str,
        media_id: str,
        filename: str,
        caption: str | None = None,
    ) -> str: ...


def _to_wa_recipient(phone_e164: str) -> str:
    """Meta expects digits without leading '+' in the `to` field."""
    return phone_e164.lstrip("+").strip()


def _is_allowed_host(hostname: str | None, allowed_suffixes: tuple[str, ...]) -> bool:
    if not hostname:
        return False
    host = hostname.lower()
    if not allowed_suffixes:
        return True
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in allowed_suffixes)


class MetaGraphWhatsAppClient:
    """Direct httpx client for Meta WhatsApp Cloud API (Graph API v27.0 default)."""

    def __init__(
        self,
        *,
        access_token: str,
        graph_api_version: str = "v27.0",
        base_url: str = "https://graph.facebook.com",
        allowed_media_host_suffixes: tuple[str, ...] = (
            "lookaside.fbsbx.com",
            "fbsbx.com",
            "fbcdn.net",
        ),
        timeout_seconds: float = 20.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._access_token = access_token
        self._base = f"{base_url.rstrip('/')}/{graph_api_version}"
        self._allowed_media_hosts = allowed_media_host_suffixes
        self._timeout = timeout_seconds
        self._external_client = http_client

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._access_token}"}

    async def _request(self, method: str, url: str, **kwargs: object) -> httpx.Response:
        if self._external_client is not None:
            return await self._external_client.request(method, url, **kwargs)  # type: ignore[arg-type]
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            return await client.request(method, url, **kwargs)  # type: ignore[arg-type]

    async def send_text(self, *, phone_number_id: str, to: str, body: str) -> str:
        url = f"{self._base}/{phone_number_id}/messages"
        payload = {
            "messaging_product": "whatsapp",
            "to": _to_wa_recipient(to),
            "type": "text",
            "text": {"body": body},
        }
        try:
            resp = await self._request("POST", url, headers=self._headers(), json=payload)
        except httpx.HTTPError as exc:
            raise WhatsAppError(
                f"HTTP error sending WhatsApp text: {exc!r}",
                uncertain=not isinstance(exc, _NEVER_SENT_ERRORS),
            ) from exc

        if resp.status_code >= 500:
            raise WhatsAppError(
                f"Meta server error ({resp.status_code}) sending text", uncertain=True
            )
        if resp.status_code >= 400:
            raise WhatsAppError(f"Meta API rejected text ({resp.status_code}): {resp.text[:200]}")

        messages = resp.json().get("messages") or []
        return str(messages[0]["id"]) if messages and "id" in messages[0] else ""

    async def download_media(self, *, media_id: str, max_bytes: int) -> DownloadedMedia:
        """2-step media download: resolve short-lived URL then fetch bytes with bounds."""
        meta_url = f"{self._base}/{media_id}"
        try:
            meta_resp = await self._request("GET", meta_url, headers=self._headers())
        except httpx.HTTPError as exc:
            raise WhatsAppError(f"Failed to resolve media metadata: {exc}") from exc

        if meta_resp.status_code >= 400:
            raise WhatsAppError(f"Meta API failed to resolve media ({meta_resp.status_code})")

        meta = meta_resp.json()
        download_url = meta.get("url")
        mime_type = str(meta.get("mime_type") or "")
        if not download_url or not isinstance(download_url, str):
            raise WhatsAppError("Media metadata missing download URL")
        if int(meta.get("file_size") or 0) > max_bytes:
            raise WhatsAppError(f"Media exceeds max size ({max_bytes} bytes)")

        current_url = download_url
        origin_host = urlparse(current_url).hostname
        for _ in range(4):
            parsed = urlparse(current_url)
            if parsed.scheme != "https":
                raise WhatsAppError("Refusing non-HTTPS media download URL")
            if not _is_allowed_host(parsed.hostname, self._allowed_media_hosts):
                raise WhatsAppError(
                    f"Refusing media download from disallowed host: {parsed.hostname}"
                )

            # Only forward Authorization header to the initial Meta origin host.
            headers = self._headers() if parsed.hostname == origin_host else {}
            try:
                resp = await self._request(
                    "GET", current_url, headers=headers, follow_redirects=False
                )
            except httpx.HTTPError as exc:
                raise WhatsAppError(f"Failed to download media bytes: {exc}") from exc

            if resp.status_code in {301, 302, 303, 307, 308}:
                location = resp.headers.get("location")
                if not location:
                    raise WhatsAppError("Media redirect missing Location header")
                current_url = urljoin(current_url, location)
                continue

            if resp.status_code >= 400:
                raise WhatsAppError(f"Media download failed ({resp.status_code})")

            content = resp.content
            if len(content) > max_bytes:
                raise WhatsAppError(f"Downloaded media exceeds max size ({max_bytes} bytes)")
            header_mime = resp.headers.get("content-type", "")
            return DownloadedMedia(content=content, mime_type=mime_type or header_mime)

        raise WhatsAppError("Too many redirects while downloading media")

    async def upload_media(
        self,
        *,
        phone_number_id: str,
        filename: str,
        content: bytes,
        mime_type: str = "application/pdf",
    ) -> str:
        url = f"{self._base}/{phone_number_id}/media"
        files = {"file": (filename, content, mime_type)}
        data = {"messaging_product": "whatsapp", "type": mime_type}
        try:
            resp = await self._request("POST", url, headers=self._headers(), data=data, files=files)
        except httpx.HTTPError as exc:
            raise WhatsAppError(f"Failed to upload media: {exc}") from exc

        if resp.status_code >= 400:
            raise WhatsAppError(f"Media upload failed ({resp.status_code}): {resp.text[:200]}")

        media_id = resp.json().get("id")
        if not media_id:
            raise WhatsAppError("Media upload response missing id")
        return str(media_id)

    async def send_document(
        self,
        *,
        phone_number_id: str,
        to: str,
        media_id: str,
        filename: str,
        caption: str | None = None,
    ) -> str:
        url = f"{self._base}/{phone_number_id}/messages"
        doc_payload: dict[str, str] = {"id": media_id, "filename": filename}
        if caption:
            doc_payload["caption"] = caption
        payload = {
            "messaging_product": "whatsapp",
            "to": _to_wa_recipient(to),
            "type": "document",
            "document": doc_payload,
        }
        try:
            resp = await self._request("POST", url, headers=self._headers(), json=payload)
        except httpx.HTTPError as exc:
            raise WhatsAppError(
                f"HTTP error sending WhatsApp document: {exc!r}",
                uncertain=not isinstance(exc, _NEVER_SENT_ERRORS),
            ) from exc

        if resp.status_code >= 500:
            raise WhatsAppError(
                f"Meta server error ({resp.status_code}) sending document", uncertain=True
            )
        if resp.status_code >= 400:
            raise WhatsAppError(
                f"Meta API rejected document ({resp.status_code}): {resp.text[:200]}"
            )

        messages = resp.json().get("messages") or []
        return str(messages[0]["id"]) if messages and "id" in messages[0] else ""


@dataclass
class RecordedMessage:
    kind: str
    phone_number_id: str
    to: str
    body: str | None = None
    media_id: str | None = None
    filename: str | None = None
    caption: str | None = None
    provider_message_id: str = ""


@dataclass
class RecordingWhatsAppClient:
    """In-memory WhatsApp client for automated tests and local CLI simulation."""

    media_store: dict[str, DownloadedMedia] = field(default_factory=dict)
    uploaded_media: dict[str, tuple[str, bytes, str]] = field(default_factory=dict)
    sent_messages: list[RecordedMessage] = field(default_factory=list)
    _counter: int = 0

    def _next_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter}"

    async def send_text(self, *, phone_number_id: str, to: str, body: str) -> str:
        msg_id = self._next_id("wamid.out")
        self.sent_messages.append(
            RecordedMessage(
                kind="text",
                phone_number_id=phone_number_id,
                to=to,
                body=body,
                provider_message_id=msg_id,
            )
        )
        return msg_id

    async def download_media(self, *, media_id: str, max_bytes: int) -> DownloadedMedia:
        if media_id not in self.media_store:
            raise WhatsAppError(f"Unknown simulated media_id: {media_id}")
        item = self.media_store[media_id]
        if len(item.content) > max_bytes:
            raise WhatsAppError(f"Media exceeds max size ({max_bytes} bytes)")
        return item

    async def upload_media(
        self,
        *,
        phone_number_id: str,
        filename: str,
        content: bytes,
        mime_type: str = "application/pdf",
    ) -> str:
        media_id = self._next_id("media.out")
        self.uploaded_media[media_id] = (filename, content, mime_type)
        return media_id

    async def send_document(
        self,
        *,
        phone_number_id: str,
        to: str,
        media_id: str,
        filename: str,
        caption: str | None = None,
    ) -> str:
        msg_id = self._next_id("wamid.doc")
        self.sent_messages.append(
            RecordedMessage(
                kind="document",
                phone_number_id=phone_number_id,
                to=to,
                media_id=media_id,
                filename=filename,
                caption=caption,
                provider_message_id=msg_id,
            )
        )
        return msg_id
