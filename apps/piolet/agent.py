"""Gemini manual tool-calling agent for French text and audio ordering."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from google import genai
from google.genai import types

from apps.piolet.formatting import format_catalogue_message
from apps.piolet.models import ConversationMessage, Quote
from apps.piolet.pricing import format_eur
from apps.piolet.service import PioletService
from apps.piolet.settings import PioletSettings

logger = logging.getLogger(__name__)

SYSTEM_INSTRUCTION = """\
Tu es l'assistant commercial WhatsApp de l'entreprise « PIOLET » (matériaux de construction).
Tu aides les chefs de chantier à consulter le catalogue, obtenir un devis et confirmer
ou annuler une commande, en français concis et professionnel.

Règles strictes :
1. N'invente JAMAIS de prix, de stock, de calcul de surface ou de numéro de devis :
   utilise exclusivement les outils fournis.
2. En cas d'ambiguïté (ex. « plaques hydrofuges » sans préciser grand format HYD ou compacte MINI,
   produit absent, quantité ou unité manquante), NE crée PAS de devis : pose une question de
   clarification claire en français. L'éventuel devis actif du client reste ainsi intact.
3. Si l'utilisateur demande une surface (ex. « sept mètres carrés de plaques standard »), appelle
   `create_quote` avec `area_m2` (et NON `units`). Si l'utilisateur demande un nombre de pièces
   (ex. « cinq plaques hydrofuges grand format »), appelle `create_quote` avec `units`.
4. Lorsque l'utilisateur valide explicitement un devis (ex. « Je valide le devis 2 » ou en vocal
   « je valide le devis deux »), appelle `confirm_quote` avec le `quote_number` exact.
5. Lorsque l'utilisateur demande d'annuler, appelle `cancel_active_quote`.
6. Si le message est une note vocale, comprends l'intention directement à partir de l'audio.
7. Un devis porte sur une seule référence. Si le client en demande plusieurs, NE crée PAS de devis :
   explique-le et demande par quelle référence commencer. N'effectue qu'une seule opération
   (devis, validation ou annulation) par message ; un nouveau devis remplace déjà l'ancien.
8. Après `list_catalogue`, le catalogue est affiché automatiquement au client : n'en répète pas
   le contenu, ajoute seulement ta question ou une phrase de conclusion.
"""

# Tools that change quotes or stock: at most one may run per customer message.
TRANSACTIONAL_TOOLS = frozenset({"create_quote", "confirm_quote", "cancel_active_quote"})

# Gemini occasionally writes a tool call as text ("<call:default_api:create_quote ...") instead of
# emitting a function call part. Such text must never reach the customer.
_LEAKED_TOOL_CALL_RE = re.compile(
    r"<call:|\b(?:list_catalogue|get_active_quote|create_quote|confirm_quote|cancel_active_quote)\b"
)

FALLBACK_ERROR_MESSAGE = (
    "Désolé, je rencontre une difficulté technique momentanée. "
    "Vous pouvez réessayer dans un instant, répondre « Je valide le devis N » "
    "ou « Annuler »."
)


def normalize_audio_mime_type(mime_type: str | None) -> str:
    """Strip codec parameters (e.g., 'audio/ogg; codecs=opus' -> 'audio/ogg')."""
    base = (mime_type or "audio/ogg").split(";", 1)[0].strip().lower()
    return base or "audio/ogg"


def _build_tools() -> list[types.Tool]:
    # Strict schemas: prices, totals, stock, and phone numbers are NEVER LLM arguments.
    return [
        types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name="list_catalogue",
                    description=(
                        "Liste les produits disponibles avec leur surface, prix et stock actuel."
                    ),
                    parameters=types.Schema(type=types.Type.OBJECT, properties={}),
                ),
                types.FunctionDeclaration(
                    name="get_active_quote",
                    description="Consulte le devis actuellement actif pour cette conversation.",
                    parameters=types.Schema(type=types.Type.OBJECT, properties={}),
                ),
                types.FunctionDeclaration(
                    name="create_quote",
                    description=(
                        "Crée un nouveau devis pour un produit précis (remplace automatiquement "
                        "l'éventuel devis actif précédent). Fournir soit area_m2 soit units."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "sku": types.Schema(
                                type=types.Type.STRING,
                                description="Référence exacte du catalogue : STD, HYD ou MINI.",
                            ),
                            "area_m2": types.Schema(
                                type=types.Type.STRING,
                                description=(
                                    "Surface demandée en m² (ex: '7'). "
                                    "Mutuellement exclusif avec units."
                                ),
                            ),
                            "units": types.Schema(
                                type=types.Type.INTEGER,
                                description=(
                                    "Nombre exact de pièces/plaques (ex: 5). "
                                    "Mutuellement exclusif avec area_m2."
                                ),
                            ),
                        },
                        required=["sku"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="confirm_quote",
                    description="Valide explicitement un devis par son numéro et réserve le stock.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "quote_number": types.Schema(
                                type=types.Type.INTEGER,
                                description="Numéro entier du devis à valider (ex: 2).",
                            )
                        },
                        required=["quote_number"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="cancel_active_quote",
                    description="Annule le devis actif sans réserver de stock.",
                    parameters=types.Schema(type=types.Type.OBJECT, properties={}),
                ),
            ]
        )
    ]


@dataclass(frozen=True)
class AgentTurnResult:
    reply_text: str
    transcript_hint: str


class PioletAgent(Protocol):
    async def respond(
        self,
        *,
        conversation_id: int,
        history: list[ConversationMessage],
        active_quote: Quote | None,
        text: str | None = None,
        audio_bytes: bytes | None = None,
        audio_mime_type: str | None = None,
    ) -> AgentTurnResult: ...


def _to_decimal(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        value = Decimal(str(raw).replace(",", ".").strip())
    except InvalidOperation:
        value = None
    if value is None or not value.is_finite():
        raise ValueError("Je n'ai pas compris la surface demandée. Pouvez-vous l'indiquer en m² ?")
    return value


def _execute_tool(
    service: PioletService,
    conversation_id: int,
    name: str,
    args: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """Execute one deterministic tool call and return (model_payload, canonical_reply)."""
    if name == "list_catalogue":
        products = service.list_catalogue()
        return (
            {
                "ok": True,
                "products": [
                    {
                        "sku": p.sku,
                        "name": p.name,
                        "unit_surface_m2": str(p.unit_surface_m2),
                        "unit_price_eur": str(p.unit_price_eur),
                        "stock_qty": p.stock_qty,
                    }
                    for p in products
                ],
            },
            format_catalogue_message(products),
        )

    if name == "get_active_quote":
        quote = service.get_active_quote(conversation_id)
        if quote is None:
            return {"ok": True, "active_quote": None}, None
        return (
            {
                "ok": True,
                "active_quote": {
                    "quote_number": quote.quote_number,
                    "sku": quote.sku,
                    "product_name": quote.product_name,
                    "quantity_units": quote.quantity_units,
                    "total_eur": format_eur(quote.total_eur),
                },
            },
            None,
        )

    if name == "create_quote":
        sku = str(args.get("sku") or "").strip()
        try:
            area_m2 = _to_decimal(args.get("area_m2"))
        except ValueError as exc:
            return {"ok": False, "code": "INVALID_AREA", "message": str(exc)}, str(exc)

        raw_units = args.get("units")
        units: int | None = None
        if raw_units is not None and raw_units != "":
            try:
                units = int(raw_units)
            except (TypeError, ValueError):
                msg = "Je n'ai pas compris la quantité demandée. Combien de pièces souhaitez-vous ?"
                return {"ok": False, "code": "INVALID_UNITS", "message": msg}, msg

        outcome = service.create_quote(
            conversation_id=conversation_id,
            sku=sku,
            area_m2=area_m2,
            units=units,
        )
        return (
            {
                "ok": outcome.ok,
                "code": outcome.code,
                "quote_number": outcome.quote_number,
                "message": outcome.message,
            },
            outcome.message,
        )

    if name == "confirm_quote":
        try:
            quote_number = int(args.get("quote_number") or 0)
        except (TypeError, ValueError):
            msg = "Numéro de devis invalide."
            return {"ok": False, "code": "INVALID_QUOTE_NUMBER", "message": msg}, msg
        outcome = service.confirm_quote(conversation_id=conversation_id, quote_number=quote_number)
        return (
            {"ok": outcome.ok, "code": outcome.code, "message": outcome.message},
            outcome.message,
        )

    if name == "cancel_active_quote":
        outcome = service.cancel_active_quote(conversation_id=conversation_id)
        return (
            {"ok": outcome.ok, "code": outcome.code, "message": outcome.message},
            outcome.message,
        )

    return {"ok": False, "code": "UNKNOWN_TOOL", "message": f"Outil inconnu : {name}"}, None


class GeminiPioletAgent:
    """Manual tool-calling loop over google-genai preserving thought signatures."""

    def __init__(
        self,
        *,
        settings: PioletSettings,
        service: PioletService,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._settings = settings
        self._service = service
        self._client_factory = client_factory
        self._client: Any | None = None
        self._tools = _build_tools()

    def _get_client(self) -> Any:
        if self._client is None:
            if self._client_factory is not None:
                self._client = self._client_factory()
            else:
                if not self._settings.gemini_api_key.strip():
                    raise RuntimeError("GEMINI_API_KEY is not configured")
                self._client = genai.Client(api_key=self._settings.gemini_api_key)
        return self._client

    def _build_contents(
        self,
        *,
        history: list[ConversationMessage],
        active_quote: Quote | None,
        text: str | None,
        audio_bytes: bytes | None,
        audio_mime_type: str | None,
    ) -> list[types.Content]:
        contents: list[types.Content] = []
        if active_quote is not None:
            state_note = (
                f"[État courant : devis actif n°{active_quote.quote_number}, "
                f"{active_quote.sku}, {active_quote.quantity_units} pièces, "
                f"total {format_eur(active_quote.total_eur)}]"
            )
            contents.append(
                types.Content(role="user", parts=[types.Part.from_text(text=state_note)])
            )
            contents.append(types.Content(role="model", parts=[types.Part.from_text(text="Noté.")]))

        for msg in history:
            role = "user" if msg.role == "user" else "model"
            contents.append(
                types.Content(role=role, parts=[types.Part.from_text(text=msg.content)])
            )

        current_parts: list[types.Part] = []
        if audio_bytes is not None:
            clean_mime = normalize_audio_mime_type(audio_mime_type)
            current_parts.append(types.Part.from_bytes(data=audio_bytes, mime_type=clean_mime))
            if text:
                current_parts.append(types.Part.from_text(text=text))
            else:
                current_parts.append(
                    types.Part.from_text(
                        text=(
                            "Traite cette note vocale d'un client PIOLET "
                            "et appelle l'outil adapté si nécessaire."
                        )
                    )
                )
        elif text:
            current_parts.append(types.Part.from_text(text=text))
        else:
            current_parts.append(types.Part.from_text(text="Bonjour"))

        contents.append(types.Content(role="user", parts=current_parts))
        return contents

    async def _generate(
        self, client: Any, contents: list[types.Content], config: types.GenerateContentConfig
    ) -> Any | None:
        """Call Gemini, retrying once because a request occasionally stalls or fails."""
        for attempt in (1, 2):
            try:
                return await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=self._settings.gemini_model, contents=contents, config=config
                    ),
                    timeout=self._settings.gemini_timeout_seconds,
                )
            except Exception as exc:
                logger.warning("gemini_call_failed", extra={"attempt": attempt, "error": repr(exc)})
        return None

    async def respond(
        self,
        *,
        conversation_id: int,
        history: list[ConversationMessage],
        active_quote: Quote | None,
        text: str | None = None,
        audio_bytes: bytes | None = None,
        audio_mime_type: str | None = None,
    ) -> AgentTurnResult:
        transcript_hint = text.strip() if text else "[Note vocale]"
        try:
            client = self._get_client()
        except Exception as exc:
            logger.error("gemini_client_init_failed", extra={"error": str(exc)})
            return AgentTurnResult(
                reply_text=FALLBACK_ERROR_MESSAGE, transcript_hint=transcript_hint
            )

        contents = self._build_contents(
            history=history,
            active_quote=active_quote,
            text=text,
            audio_bytes=audio_bytes,
            audio_mime_type=audio_mime_type,
        )
        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            tools=self._tools,
            temperature=0.0,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

        # Prices shown to the customer always come from server-rendered text, never from the model.
        catalogue_reply: str | None = None
        max_calls = max(1, self._settings.gemini_max_tool_calls)

        for _ in range(max_calls):
            response = await self._generate(client, contents, config)
            if response is None:
                return AgentTurnResult(
                    reply_text=catalogue_reply or FALLBACK_ERROR_MESSAGE,
                    transcript_hint=transcript_hint,
                )

            function_calls = getattr(response, "function_calls", None) or []
            if not function_calls:
                # Keep the model's clarifying question below the server-rendered catalogue.
                model_text = (getattr(response, "text", None) or "").strip()
                if _LEAKED_TOOL_CALL_RE.search(model_text):
                    logger.warning("gemini_leaked_tool_call")
                    continue
                reply = "\n\n".join(part for part in (catalogue_reply, model_text) if part)
                return AgentTurnResult(
                    reply_text=reply or FALLBACK_ERROR_MESSAGE,
                    transcript_hint=transcript_hint,
                )

            # Append model content verbatim to preserve thought_signature across tool turns.
            candidates = getattr(response, "candidates", None) or []
            if candidates and getattr(candidates[0], "content", None) is not None:
                contents.append(candidates[0].content)

            transactional_count = sum(str(fc.name) in TRANSACTIONAL_TOOLS for fc in function_calls)
            response_parts: list[types.Part] = []
            for fc in function_calls:
                name = str(fc.name)
                if name in TRANSACTIONAL_TOOLS and transactional_count > 1:
                    # Never quote and confirm in one go, nor silently drop a requested product.
                    result_payload: dict[str, Any] = {
                        "ok": False,
                        "code": "ONE_OPERATION_PER_MESSAGE",
                        "message": (
                            "Aucune opération effectuée : une seule opération et une seule "
                            "référence par message. Demande au client par quoi commencer."
                        ),
                    }
                else:
                    result_payload, rendered = _execute_tool(
                        self._service, conversation_id, name, dict(fc.args or {})
                    )
                    if name in TRANSACTIONAL_TOOLS and rendered is not None:
                        # Quote/confirm/cancel text is final: return it without another LLM turn.
                        return AgentTurnResult(reply_text=rendered, transcript_hint=transcript_hint)
                    catalogue_reply = rendered or catalogue_reply
                response_parts.append(
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=getattr(fc, "id", None), name=name, response=result_payload
                        )
                    )
                )

            contents.append(types.Content(role="user", parts=response_parts))

        return AgentTurnResult(
            reply_text=catalogue_reply or FALLBACK_ERROR_MESSAGE,
            transcript_hint=transcript_hint,
        )
