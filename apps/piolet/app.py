"""FastAPI entrypoint for Exercice 1 — PIOLET WhatsApp AI Assistant."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError

from apps.piolet.agent import GeminiPioletAgent, PioletAgent
from apps.piolet.models import (  # noqa: F401
    Conversation,
    ConversationMessage,
    Order,
    Product,
    Quote,
)
from apps.piolet.processor import PioletMessageProcessor
from apps.piolet.service import PioletService, seed_catalogue
from apps.piolet.settings import PioletSettings
from shared.db import Base, create_db_engine, create_session_factory, register_inbound_event
from shared.logging import configure_logging
from shared.whatsapp.client import MetaGraphWhatsAppClient, WhatsAppClient
from shared.whatsapp.schemas import WebhookPayload, extract_inbound_messages
from shared.whatsapp.webhook import is_webhook_authorized, verify_webhook_challenge

logger = logging.getLogger(__name__)


def create_piolet_app(
    *,
    settings: PioletSettings | None = None,
    whatsapp_client: WhatsAppClient | None = None,
    agent: PioletAgent | None = None,
) -> FastAPI:
    cfg = settings or PioletSettings()
    configure_logging(cfg.log_level)

    engine = create_db_engine(cfg.piolet_database_url)
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    seed_catalogue(session_factory, cfg.piolet_catalogue_path)

    service = PioletService(session_factory)
    wa_client = whatsapp_client or MetaGraphWhatsAppClient(
        access_token=cfg.meta_whatsapp_access_token,
        graph_api_version=cfg.meta_graph_api_version,
        base_url=cfg.meta_graph_base_url,
        allowed_media_host_suffixes=cfg.allowed_media_host_suffixes,
    )
    resolved_agent = agent or GeminiPioletAgent(settings=cfg, service=service)
    processor = PioletMessageProcessor(
        settings=cfg,
        service=service,
        agent=resolved_agent,
        whatsapp_client=wa_client,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        engine.dispose()

    app = FastAPI(title="PIOLET Construction Ordering Assistant API", lifespan=lifespan)
    app.state.settings = cfg
    app.state.session_factory = session_factory
    app.state.service = service
    app.state.whatsapp_client = wa_client
    app.state.processor = processor

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "piolet"}

    @app.get("/webhook", response_class=PlainTextResponse)
    async def verify_webhook(
        hub_mode: str | None = Query(default=None, alias="hub.mode"),
        hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
        hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
    ) -> PlainTextResponse:
        challenge = verify_webhook_challenge(
            mode=hub_mode,
            verify_token=hub_verify_token,
            challenge=hub_challenge,
            expected_token=cfg.meta_webhook_verify_token,
        )
        if challenge is None:
            raise HTTPException(status_code=403, detail="Webhook verification failed")
        return PlainTextResponse(content=challenge)

    @app.post("/webhook")
    async def receive_webhook(
        request: Request,
        background_tasks: BackgroundTasks,
        x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
    ) -> Response:
        raw_body = await request.body()
        if not is_webhook_authorized(raw_body, x_hub_signature_256, cfg):
            raise HTTPException(status_code=401, detail="Invalid webhook signature")

        try:
            payload = WebhookPayload.model_validate_json(raw_body)
        except ValidationError as exc:
            logger.warning("invalid_webhook_payload", extra={"error": str(exc)})
            return Response(status_code=200)

        expected_phone_id = cfg.piolet_phone_number_id.strip()
        for msg in extract_inbound_messages(payload):
            if expected_phone_id and msg.phone_number_id != expected_phone_id:
                continue

            is_new = register_inbound_event(
                session_factory,
                provider_message_id=msg.message_id,
                phone_number_id=msg.phone_number_id,
                event_type=msg.message_type,
            )
            if not is_new:
                continue

            background_tasks.add_task(processor.process_message, msg)

        return Response(status_code=200)

    return app


app = create_piolet_app()
