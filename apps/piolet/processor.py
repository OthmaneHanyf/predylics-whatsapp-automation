"""Message processor combining per-thread locking, fast-path commands, and Gemini."""

from __future__ import annotations

import asyncio
import logging

from apps.piolet.agent import FALLBACK_ERROR_MESSAGE, PioletAgent
from apps.piolet.commands import parse_fast_path_command
from apps.piolet.service import PioletService
from apps.piolet.settings import PioletSettings
from shared.logging import mask_phone
from shared.whatsapp.client import WhatsAppClient, WhatsAppError
from shared.whatsapp.phone import normalize_e164
from shared.whatsapp.schemas import InboundWhatsAppMessage

logger = logging.getLogger(__name__)

MSG_UNSUPPORTED_TYPE = (
    "Je prends en charge uniquement les messages texte et les notes vocales. "
    "Envoyez par exemple : « Il me faut 7 m² de plaques standard »."
)


class PioletMessageProcessor:
    """Serialized per-conversation orchestrator for Exercice 1."""

    def __init__(
        self,
        *,
        settings: PioletSettings,
        service: PioletService,
        agent: PioletAgent,
        whatsapp_client: WhatsAppClient,
    ) -> None:
        self._settings = settings
        self._service = service
        self._agent = agent
        self._wa = whatsapp_client
        self._locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def process_message(self, msg: InboundWhatsAppMessage) -> str | None:
        """Process one inbound WhatsApp message and return the outbound reply text."""
        try:
            sender_e164 = normalize_e164(msg.sender_raw)
        except ValueError:
            logger.warning("piolet_invalid_sender", extra={"wamid": msg.message_id})
            return None

        lock = self._get_lock(sender_e164)
        async with lock:
            conversation_id = self._service.get_or_create_conversation(
                wa_phone_e164=sender_e164,
                phone_number_id=msg.phone_number_id,
            )

            reply_text: str
            user_log: str

            if msg.message_type == "text" and msg.text:
                user_log = msg.text.strip()
                fast_cmd = parse_fast_path_command(msg.text)
                if fast_cmd is not None:
                    if fast_cmd.kind == "confirm" and fast_cmd.quote_number is not None:
                        outcome = self._service.confirm_quote(
                            conversation_id=conversation_id,
                            quote_number=fast_cmd.quote_number,
                        )
                    else:
                        outcome = self._service.cancel_active_quote(conversation_id=conversation_id)
                    reply_text = outcome.message
                else:
                    history = self._service.get_recent_messages(
                        conversation_id, limit=self._settings.piolet_history_limit
                    )
                    active_quote = self._service.get_active_quote(conversation_id)
                    turn = await self._agent.respond(
                        conversation_id=conversation_id,
                        history=history,
                        active_quote=active_quote,
                        text=msg.text,
                    )
                    reply_text = turn.reply_text
                    user_log = turn.transcript_hint

            elif msg.message_type == "audio" and msg.media_id:
                try:
                    media = await self._wa.download_media(
                        media_id=msg.media_id,
                        max_bytes=self._settings.piolet_max_audio_bytes,
                    )
                    history = self._service.get_recent_messages(
                        conversation_id, limit=self._settings.piolet_history_limit
                    )
                    active_quote = self._service.get_active_quote(conversation_id)
                    turn = await self._agent.respond(
                        conversation_id=conversation_id,
                        history=history,
                        active_quote=active_quote,
                        audio_bytes=media.content,
                        audio_mime_type=msg.mime_type or media.mime_type,
                    )
                    reply_text = turn.reply_text
                    user_log = turn.transcript_hint
                except WhatsAppError as exc:
                    logger.warning(
                        "piolet_audio_download_failed",
                        extra={"wamid": msg.message_id, "error": str(exc)},
                    )
                    reply_text = FALLBACK_ERROR_MESSAGE
                    user_log = "[Note vocale illisible]"
            else:
                reply_text = MSG_UNSUPPORTED_TYPE
                user_log = f"[{msg.message_type}]"

            self._service.append_message(conversation_id, "user", user_log)
            self._service.append_message(conversation_id, "assistant", reply_text)

            try:
                await self._wa.send_text(
                    phone_number_id=msg.phone_number_id,
                    to=sender_e164,
                    body=reply_text,
                )
            except WhatsAppError as exc:
                logger.warning(
                    "piolet_send_failed",
                    extra={
                        "wamid": msg.message_id,
                        "sender": mask_phone(sender_e164),
                        "error": str(exc),
                    },
                )
            return reply_text
