"""Integration tests for Exercice 1 Gemini agent loop, audio MIME, and webhook wiring."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from apps.piolet.agent import FALLBACK_ERROR_MESSAGE, GeminiPioletAgent, normalize_audio_mime_type
from apps.piolet.app import create_piolet_app
from apps.piolet.service import PioletService, seed_catalogue
from apps.piolet.settings import PioletSettings
from shared.db import Base, create_db_engine, create_session_factory
from shared.whatsapp.client import DownloadedMedia, RecordingWhatsAppClient
from shared.whatsapp.webhook import compute_meta_signature

CATALOGUE_PATH = (
    Path(__file__).resolve().parent.parent / "apps" / "piolet" / "config" / "catalogue.yaml"
)


class _ScriptedModels:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _FakeGeminiClient:
    def __init__(self, responses: list[Any]) -> None:
        self._models = _ScriptedModels(responses)
        self.aio = SimpleNamespace(models=self._models)


def _fc_response(name: str, args: dict[str, Any]) -> Any:
    fc = SimpleNamespace(name=name, args=args)
    return SimpleNamespace(
        function_calls=[fc],
        text="",
        candidates=[SimpleNamespace(content={"role": "model", "parts": []})],
    )


def _text_response(text: str) -> Any:
    return SimpleNamespace(function_calls=[], text=text, candidates=[])


def test_audio_mime_normalization() -> None:
    assert normalize_audio_mime_type("audio/ogg; codecs=opus") == "audio/ogg"
    assert normalize_audio_mime_type(None) == "audio/ogg"
    assert normalize_audio_mime_type("AUDIO/MP4; charset=utf-8") == "audio/mp4"


async def test_agent_executes_canonical_quote_and_preserves_ambiguity(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite:///{tmp_path / 'agent.db'}")
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)
    seed_catalogue(sf, CATALOGUE_PATH)
    service = PioletService(sf)
    conv_id = service.get_or_create_conversation(wa_phone_e164="+33611111111", phone_number_id="p1")

    settings = PioletSettings(app_env="test", gemini_api_key="dummy")
    fake = _FakeGeminiClient(
        [
            # 1. Text: 7 m² standard -> create_quote returns canonical Devis 1 directly.
            _fc_response("create_quote", {"sku": "STD", "area_m2": "7"}),
            # 2. Ambiguous "plaques hydrofuges" -> clarifies without creating/superseding quote.
            _text_response("Souhaitez-vous HYD (grand format 3 m²) ou MINI (compacte 1,5 m²) ?"),
            # 3. Audio note: 5 HYD -> Devis 2 replaces Devis 1.
            _fc_response("create_quote", {"sku": "HYD", "units": 5}),
        ]
    )
    agent = GeminiPioletAgent(settings=settings, service=service, client_factory=lambda: fake)

    t1 = await agent.respond(
        conversation_id=conv_id,
        history=[],
        active_quote=None,
        text="Il me faut sept mètres carrés de plaques standard.",
    )
    assert "Devis 1" in t1.reply_text and "27,60 €" in t1.reply_text

    active_after_1 = service.get_active_quote(conv_id)
    t2 = await agent.respond(
        conversation_id=conv_id,
        history=[],
        active_quote=active_after_1,
        text="Plutôt des plaques hydrofuges",
    )
    assert "HYD" in t2.reply_text and "MINI" in t2.reply_text
    assert service.get_active_quote(conv_id).quote_number == 1  # type: ignore[union-attr]

    t3 = await agent.respond(
        conversation_id=conv_id,
        history=[],
        active_quote=active_after_1,
        audio_bytes=b"OggS-fake-opus",
        audio_mime_type="audio/ogg; codecs=opus",
    )
    assert "Devis 2 • Remplace le devis 1" in t3.reply_text
    assert "74,00 €" in t3.reply_text

    # Confirm codec parameter was stripped before sending inline bytes to Gemini.
    last_contents = fake._models.calls[-1]["contents"]
    user_audio_turn = next(c for c in reversed(last_contents) if hasattr(c, "parts") and c.parts)
    audio_part = user_audio_turn.parts[0]
    assert audio_part.inline_data.mime_type == "audio/ogg"


def _make_agent(tmp_path: Path, responses: list[Any]) -> tuple[GeminiPioletAgent, Any, int, Any]:
    engine = create_db_engine(f"sqlite:///{tmp_path / 'agent.db'}")
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)
    seed_catalogue(sf, CATALOGUE_PATH)
    service = PioletService(sf)
    conv_id = service.get_or_create_conversation(wa_phone_e164="+33611111111", phone_number_id="p1")
    fake = _FakeGeminiClient(responses)
    agent = GeminiPioletAgent(
        settings=PioletSettings(app_env="test", gemini_api_key="dummy"),
        service=service,
        client_factory=lambda: fake,
    )
    return agent, service, conv_id, fake


async def test_catalogue_lookup_keeps_the_clarifying_question(tmp_path: Path) -> None:
    question = "Souhaitez-vous le grand format ou la plaque compacte ?"
    agent, service, conv_id, _fake = _make_agent(
        tmp_path, [_fc_response("list_catalogue", {}), _text_response(question)]
    )
    turn = await agent.respond(
        conversation_id=conv_id, history=[], active_quote=None, text="Des plaques hydrofuges"
    )
    assert "HYD : Plaque hydrofuge grand format" in turn.reply_text
    assert turn.reply_text.endswith(question)
    assert service.get_active_quote(conv_id) is None


@pytest.mark.parametrize(
    "calls",
    [
        # Two products: neither may be dropped silently.
        [
            ("create_quote", {"sku": "STD", "units": 3}),
            ("create_quote", {"sku": "MINI", "units": 2}),
        ],
        # A quote the customer has never seen must not be confirmed.
        [("create_quote", {"sku": "STD", "units": 3}), ("confirm_quote", {"quote_number": 1})],
    ],
)
async def test_several_operations_in_one_turn_are_never_executed(
    tmp_path: Path, calls: list[tuple[str, dict[str, Any]]]
) -> None:
    several = SimpleNamespace(
        function_calls=[SimpleNamespace(name=name, args=args) for name, args in calls],
        text="",
        candidates=[],
    )
    question = "Un devis porte sur une seule référence. Par laquelle commencer ?"
    agent, service, conv_id, fake = _make_agent(tmp_path, [several, _text_response(question)])
    turn = await agent.respond(
        conversation_id=conv_id, history=[], active_quote=None, text="3 STD et 2 MINI"
    )
    assert turn.reply_text == question
    assert service.get_active_quote(conv_id) is None
    assert {p.sku: p.stock_qty for p in service.list_catalogue()} == {
        "HYD": 12,
        "MINI": 20,
        "STD": 40,
    }
    tool_parts = fake._models.calls[-1]["contents"][-1].parts
    assert [p.function_response.response["code"] for p in tool_parts] == [
        "ONE_OPERATION_PER_MESSAGE",
        "ONE_OPERATION_PER_MESSAGE",
    ]


async def test_tool_call_leaked_as_text_is_retried_not_sent(tmp_path: Path) -> None:
    agent, _service, conv_id, _fake = _make_agent(
        tmp_path,
        [
            _text_response('<call:default_api:create_quote sku="STD" area_m2="7">'),
            _fc_response("create_quote", {"sku": "STD", "area_m2": "7"}),
        ],
    )
    turn = await agent.respond(
        conversation_id=conv_id, history=[], active_quote=None, text="7 m² de plaques standard"
    )
    assert turn.reply_text.startswith("Devis 1.")


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"sku": "STD"}, "Quelle quantité souhaitez-vous ?"),
        ({"sku": "STD", "units": -2}, "Le nombre de pièces doit être supérieur à zéro."),
        ({"sku": "STD", "area_m2": "0"}, "La surface demandée doit être supérieure à zéro."),
        ({"sku": "STD", "area_m2": "NaN"}, "Je n'ai pas compris la surface demandée."),
        ({"sku": "XXL", "units": 1}, "Références disponibles : HYD, MINI, STD."),
    ],
)
async def test_invalid_requests_get_a_french_explanation(
    tmp_path: Path, args: dict[str, Any], expected: str
) -> None:
    agent, service, conv_id, _fake = _make_agent(tmp_path, [_fc_response("create_quote", args)])
    turn = await agent.respond(
        conversation_id=conv_id, history=[], active_quote=None, text="Des plaques"
    )
    assert expected in turn.reply_text
    assert service.get_active_quote(conv_id) is None


async def test_stalled_gemini_call_is_retried_once(tmp_path: Path) -> None:
    agent, _service, conv_id, fake = _make_agent(
        tmp_path,
        [TimeoutError("stalled"), _fc_response("create_quote", {"sku": "STD", "area_m2": "7"})],
    )
    turn = await agent.respond(
        conversation_id=conv_id, history=[], active_quote=None, text="7 m² de plaques standard"
    )
    assert turn.reply_text.startswith("Devis 1.")
    assert len(fake._models.calls) == 2


async def test_agent_handles_gemini_timeout_gracefully(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite:///{tmp_path / 'err.db'}")
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)
    seed_catalogue(sf, CATALOGUE_PATH)
    service = PioletService(sf)
    conv_id = service.get_or_create_conversation(wa_phone_e164="+33611111111", phone_number_id="p1")
    fake = _FakeGeminiClient([TimeoutError("boom"), TimeoutError("boom")])
    agent = GeminiPioletAgent(
        settings=PioletSettings(app_env="test", gemini_api_key="dummy"),
        service=service,
        client_factory=lambda: fake,
    )
    turn = await agent.respond(
        conversation_id=conv_id, history=[], active_quote=None, text="Bonjour"
    )
    assert turn.reply_text == FALLBACK_ERROR_MESSAGE


def test_piolet_webhook_end_to_end_with_fast_path_and_dedup(tmp_path: Path) -> None:
    fake = _FakeGeminiClient(
        [
            _fc_response("create_quote", {"sku": "STD", "area_m2": "7"}),
            _fc_response("create_quote", {"sku": "HYD", "units": 5}),
        ]
    )
    wa = RecordingWhatsAppClient(
        media_store={
            "aud2": DownloadedMedia(content=b"OggS-audio", mime_type="audio/ogg; codecs=opus")
        }
    )
    settings = PioletSettings(
        app_env="test",
        meta_app_secret="sec",
        meta_webhook_verify_token="ver",
        piolet_phone_number_id="pio-phone-1",
        piolet_database_url=f"sqlite:///{tmp_path / 'pio.db'}",
        piolet_catalogue_path=CATALOGUE_PATH,
        gemini_api_key="dummy",
    )
    service_holder: dict[str, Any] = {}
    app = create_piolet_app(settings=settings, whatsapp_client=wa)
    app.state.processor._agent = GeminiPioletAgent(
        settings=settings,
        service=app.state.service,
        client_factory=lambda: fake,
    )
    service_holder["svc"] = app.state.service

    def _post(client: TestClient, body: bytes) -> None:
        sig = compute_meta_signature(body, "sec")
        resp = client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sig})
        assert resp.status_code == 200

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

        m1 = (
            b'{"object":"whatsapp_business_account","entry":[{"changes":[{"field":"messages",'
            b'"value":{"metadata":{"phone_number_id":"pio-phone-1"},"messages":[{"id":"w1",'
            b'"from":"33611111111","type":"text","text":{"body":"7 m2 de plaques standard"}}]}}]}]}'
        )
        m2 = (
            b'{"object":"whatsapp_business_account","entry":[{"changes":[{"field":"messages",'
            b'"value":{"metadata":{"phone_number_id":"pio-phone-1"},"messages":[{"id":"w2",'
            b'"from":"33611111111","type":"audio","audio":{"id":"aud2",'
            b'"mime_type":"audio/ogg; codecs=opus"}}]}}]}]}'
        )
        m3 = (
            b'{"object":"whatsapp_business_account","entry":[{"changes":[{"field":"messages",'
            b'"value":{"metadata":{"phone_number_id":"pio-phone-1"},"messages":[{"id":"w3",'
            b'"from":"33611111111","type":"text","text":{"body":"Je valide le devis 2"}}]}}]}]}'
        )
        _post(client, m1)
        _post(client, m1)  # duplicate replay ignored
        _post(client, m2)
        _post(client, m3)  # fast-path bypasses Gemini!

    assert len(wa.sent_messages) == 3
    assert "Devis 1" in (wa.sent_messages[0].body or "")
    assert "Devis 2 • Remplace le devis 1" in (wa.sent_messages[1].body or "")
    assert "Votre commande est confirmée !" in (wa.sent_messages[2].body or "")
    # Confirm Gemini was called only twice (m3 hit the deterministic fast-path).
    assert len(fake._models.calls) == 2
