"""FastAPI entrypoint for Exercice 2 — Medical PDF Automation (zero LLM)."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError

from apps.medical.models import PrescriptionDispatch, VerificationAuditLog  # noqa: F401
from apps.medical.registry import MedicalRegistryLoader
from apps.medical.service import MedicalDispatchService
from apps.medical.settings import MedicalSettings
from shared.config import ConfigLoadError
from shared.db import Base, create_db_engine, create_session_factory, register_inbound_event
from shared.logging import configure_logging
from shared.whatsapp.client import MetaGraphWhatsAppClient, WhatsAppClient
from shared.whatsapp.schemas import WebhookPayload, extract_inbound_messages
from shared.whatsapp.webhook import is_webhook_authorized, verify_webhook_challenge

logger = logging.getLogger(__name__)


def create_medical_app(
    *,
    settings: MedicalSettings | None = None,
    whatsapp_client: WhatsAppClient | None = None,
) -> FastAPI:
    cfg = settings or MedicalSettings()
    configure_logging(cfg.log_level)

    engine = create_db_engine(cfg.medical_database_url)
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)

    registry_loader = MedicalRegistryLoader(
        cfg.medical_registry_path,
        prescriptions_dir_override=cfg.medical_prescriptions_dir,
    )
    wa_client = whatsapp_client or MetaGraphWhatsAppClient(
        access_token=cfg.meta_whatsapp_access_token,
        graph_api_version=cfg.meta_graph_api_version,
        base_url=cfg.meta_graph_base_url,
        allowed_media_host_suffixes=cfg.allowed_media_host_suffixes,
    )
    service = MedicalDispatchService(
        settings=cfg,
        session_factory=session_factory,
        registry_loader=registry_loader,
        whatsapp_client=wa_client,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        engine.dispose()

    app = FastAPI(title="Medical Prescription Automation API", lifespan=lifespan)
    app.state.settings = cfg
    app.state.session_factory = session_factory
    app.state.registry_loader = registry_loader
    app.state.whatsapp_client = wa_client
    app.state.service = service

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "medical"}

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

        messages = extract_inbound_messages(payload)
        for msg in messages:
            try:
                expected_phone_id = registry_loader.effective_phone_number_id(
                    cfg.medical_phone_number_id
                )
            except ConfigLoadError:
                expected_phone_id = None

            # Ignore messages targeting other WhatsApp phone numbers cleanly.
            if expected_phone_id is not None and msg.phone_number_id != expected_phone_id:
                continue

            is_new = register_inbound_event(
                session_factory,
                provider_message_id=msg.message_id,
                phone_number_id=msg.phone_number_id,
                event_type=msg.message_type,
            )
            if not is_new:
                continue

            background_tasks.add_task(service.process_message, msg)

        return Response(status_code=200)

    return app


app = create_medical_app()
