"""Local CLI simulator for both WhatsApp Cloud API services.

Modes:
  - medical: Runs Exercice 2 end-to-end against real sample PDFs in a temp DB.
  - piolet:  Runs Exercice 1 brief scenario (scripted NLU + real DB/pricing/fast-path).
  - webhook: Sends an HMAC-signed Meta-shaped POST payload to a running HTTP server.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.medical.app import create_medical_app  # noqa: E402
from apps.medical.settings import MedicalSettings  # noqa: E402
from apps.piolet.agent import AgentTurnResult  # noqa: E402
from apps.piolet.app import create_piolet_app  # noqa: E402
from apps.piolet.models import Product  # noqa: E402
from apps.piolet.settings import PioletSettings  # noqa: E402
from shared.whatsapp.client import DownloadedMedia, RecordingWhatsAppClient  # noqa: E402
from shared.whatsapp.schemas import InboundWhatsAppMessage  # noqa: E402
from shared.whatsapp.webhook import compute_meta_signature  # noqa: E402

FIXTURES_DIR = ROOT / "fixtures" / "sample_pdfs"
CATALOGUE_PATH = ROOT / "apps" / "piolet" / "config" / "catalogue.yaml"


class _ScriptedDemoAgent:
    """Deterministic NLU stub matching the PIOLET brief walkthrough without an API key.

    Simulated voice notes carry their transcript as raw bytes instead of real Opus audio.
    """

    async def respond(
        self,
        *,
        conversation_id: int,
        history: list[Any],
        active_quote: Any,
        text: str | None = None,
        audio_bytes: bytes | None = None,
        audio_mime_type: str | None = None,
    ) -> AgentTurnResult:
        del history, active_quote, audio_mime_type
        if audio_bytes is not None:
            text = audio_bytes.decode("utf-8")
        lower = (text or "").lower()
        service = self._service  # type: ignore[attr-defined]
        if "standard" in lower and "7" in lower:
            from decimal import Decimal

            outcome = service.create_quote(
                conversation_id=conversation_id, sku="STD", area_m2=Decimal("7")
            )
            return AgentTurnResult(reply_text=outcome.message, transcript_hint=text or "")
        if "hydrofuge" in lower and "grand format" in lower and "5" in lower:
            outcome = service.create_quote(conversation_id=conversation_id, sku="HYD", units=5)
            return AgentTurnResult(reply_text=outcome.message, transcript_hint=text or "")
        if "hydrofuge" in lower:
            return AgentTurnResult(
                reply_text=(
                    "Nous proposons deux plaques hydrofuges : "
                    "HYD (grand format, 3 m², 14,80 €) ou MINI (compacte, 1,5 m², 8,90 €). "
                    "Laquelle souhaitez-vous et en quelle quantité ?"
                ),
                transcript_hint=text or "",
            )
        return AgentTurnResult(
            reply_text="Pouvez-vous préciser la référence (STD, HYD ou MINI) et la quantité ?",
            transcript_hint=text or "",
        )


def _print_header(title: str) -> None:
    print(f"\n=== {title} ===")


async def run_medical_demo() -> int:
    _print_header("Simulation Exercice 2 — Medical PDF Routing (Zero LLM)")
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        rx_dir = tmp_path / "prescriptions"
        rx_dir.mkdir()
        (rx_dir / "ordonnance-P01.pdf").write_bytes(
            (FIXTURES_DIR / "ordonnance-P01.pdf").read_bytes()
        )
        (rx_dir / "ordonnance-P02.pdf").write_bytes(
            (FIXTURES_DIR / "ordonnance-P02.pdf").read_bytes()
        )

        reg_path = tmp_path / "registry.yaml"
        reg_content = f"""
doctor_phone_number_id: "sim-doctor-01"
prescriptions_dir: "{rx_dir}"
patients:
  - patient_id: "P01"
    phone: "+33600000001"
    prescription_file: "ordonnance-P01.pdf"
    authorized: true
  - patient_id: "P02"
    phone: "+33600000002"
    prescription_file: "ordonnance-P02.pdf"
    authorized: true
"""
        reg_path.write_text(reg_content.strip() + "\n", encoding="utf-8")

        wa = RecordingWhatsAppClient(
            media_store={
                "bilan-p01": DownloadedMedia(
                    content=(FIXTURES_DIR / "bilan-P01.pdf").read_bytes(),
                    mime_type="application/pdf",
                ),
                "bilan-p02": DownloadedMedia(
                    content=(FIXTURES_DIR / "bilan-P02.pdf").read_bytes(),
                    mime_type="application/pdf",
                ),
                "ord-p01": DownloadedMedia(
                    content=(FIXTURES_DIR / "ordonnance-P01.pdf").read_bytes(),
                    mime_type="application/pdf",
                ),
            }
        )
        settings = MedicalSettings(
            app_env="test",
            medical_database_url=f"sqlite:///{tmp_path / 'medical.db'}",
            medical_registry_path=reg_path,
            meta_app_secret="sim-secret",
        )
        app = create_medical_app(settings=settings, whatsapp_client=wa)
        service = app.state.service

        cases = [
            ("P01 envoie bilan-P01.pdf", "w1", "33600000001", "bilan-p01"),
            ("Rejeu doublon bilan-P01.pdf (nouveau wamid)", "w2", "33600000001", "bilan-p01"),
            ("P01 envoie bilan-P02.pdf (mismatch)", "w3", "33600000001", "bilan-p02"),
            ("P01 envoie ordonnance-P01.pdf (mauvais type)", "w4", "33600000001", "ord-p01"),
            ("P02 (format local 06...) envoie bilan-P02.pdf", "w5", "0600000002", "bilan-p02"),
            ("Numéro non inscrit envoie bilan-P01.pdf", "w6", "33600000099", "bilan-p01"),
        ]
        for label, wamid, sender, media_id in cases:
            before = len(wa.sent_messages)
            res = await service.process_message(
                InboundWhatsAppMessage(
                    phone_number_id="sim-doctor-01",
                    message_id=wamid,
                    sender_raw=sender,
                    message_type="document",
                    media_id=media_id,
                    mime_type="application/pdf",
                )
            )
            reply = wa.sent_messages[before:]
            reply_desc = (
                f"{reply[-1].kind}:{reply[-1].filename or reply[-1].body}"
                if reply
                else "(silencieux)"
            )
            print(f"- {label}: {res.outcome} / {res.reason_code} -> {reply_desc}")

        # Edit the live registry between messages: every change applies without a restart.
        registry_edits = [
            (
                "Ordonnance inversée dans le registre (P01 -> P02)",
                "w7",
                reg_content.replace("ordonnance-P01.pdf", "ordonnance-P02.pdf", 1),
            ),
            (
                "Autorisation de P01 révoquée à chaud",
                "w8",
                reg_content.replace("authorized: true", "authorized: false", 1),
            ),
            ("Registre YAML corrompu (fail-closed)", "w9", "doctor_phone_number_id: [broken"),
        ]
        for label, wamid, content in registry_edits:
            reg_path.write_text(content.strip() + "\n", encoding="utf-8")
            res = await service.process_message(
                InboundWhatsAppMessage(
                    phone_number_id="sim-doctor-01",
                    message_id=wamid,
                    sender_raw="33600000001",
                    message_type="document",
                    media_id="bilan-p01",
                    mime_type="application/pdf",
                )
            )
            print(f"- {label}: {res.outcome} / {res.reason_code}")
    return 0


async def run_piolet_demo() -> int:
    _print_header("Simulation Exercice 1 — PIOLET Ordering Flow")
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        voice_note = "Il me faut 7 mètres carrés de plaques standard."
        wa = RecordingWhatsAppClient(
            media_store={
                "voice-1": DownloadedMedia(
                    content=voice_note.encode("utf-8"), mime_type="audio/ogg; codecs=opus"
                )
            }
        )
        agent = _ScriptedDemoAgent()
        settings = PioletSettings(
            app_env="test",
            piolet_phone_number_id="sim-piolet-01",
            piolet_database_url=f"sqlite:///{tmp_path / 'piolet.db'}",
            piolet_catalogue_path=CATALOGUE_PATH,
        )
        app = create_piolet_app(settings=settings, whatsapp_client=wa, agent=agent)
        agent._service = app.state.service  # type: ignore[attr-defined]
        processor = app.state.processor

        turns = [
            ("w1", "audio", voice_note),
            ("w2", "text", "Plutôt des plaques hydrofuges."),
            ("w3", "text", "Non, finalement 5 plaques hydrofuges grand format."),
            ("w4", "text", "Je valide le devis 1"),
            ("w5", "text", "Je valide le devis 2"),
            ("w6", "text", "Il me faut 7 mètres carrés de plaques standard."),
            ("w7", "text", "Annuler"),
        ]
        for wamid, kind, text in turns:
            is_voice = kind == "audio"
            reply = await processor.process_message(
                InboundWhatsAppMessage(
                    phone_number_id="sim-piolet-01",
                    message_id=wamid,
                    sender_raw="33600000010",
                    message_type=kind,
                    text=None if is_voice else text,
                    media_id="voice-1" if is_voice else None,
                    mime_type="audio/ogg; codecs=opus" if is_voice else None,
                )
            )
            label = "Client (note vocale simulée)" if is_voice else "Client"
            print(f"\n{label} : {text}\nPIOLET : {reply}")

        with app.state.session_factory() as session:
            hyd = session.get(Product, "HYD")
            std = session.get(Product, "STD")
            print(
                f"\nStocks après confirmation -> STD: {std.stock_qty}, "
                f"HYD: {hyd.stock_qty} (attendu: 40 et 7)"
            )
    return 0


def run_webhook_post(args: argparse.Namespace) -> int:
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": args.phone_number_id},
                            "messages": [
                                {
                                    "id": args.message_id or f"wamid.sim.{int(time.time() * 1000)}",
                                    "from": args.sender.lstrip("+"),
                                    "timestamp": str(int(time.time())),
                                    "type": "text",
                                    "text": {"body": args.text},
                                }
                            ],
                        },
                    }
                ]
            }
        ],
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if args.secret:
        headers["X-Hub-Signature-256"] = compute_meta_signature(raw, args.secret)

    resp = httpx.post(args.url, content=raw, headers=headers, timeout=15.0)
    print(f"HTTP {resp.status_code}: {resp.text}")
    return 0 if resp.status_code < 400 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Simulateur local WhatsApp Cloud API.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("medical", help="Exécute les scénarios Exercice 2 en local.")
    sub.add_parser("piolet", help="Exécute le scénario Exercice 1 en local.")
    hook = sub.add_parser("webhook", help="Envoie un webhook Meta signé en HTTP.")
    hook.add_argument(
        "--url", required=True, help="URL complète (ex: http://127.0.0.1:8000/webhook)"
    )
    hook.add_argument("--phone-number-id", required=True)
    hook.add_argument("--from", dest="sender", required=True)
    hook.add_argument("--text", required=True)
    hook.add_argument("--secret", default="")
    hook.add_argument("--message-id", default="")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.command == "medical":
        return asyncio.run(run_medical_demo())
    if args.command == "piolet":
        return asyncio.run(run_piolet_demo())
    return run_webhook_post(args)


if __name__ == "__main__":
    raise SystemExit(main())
