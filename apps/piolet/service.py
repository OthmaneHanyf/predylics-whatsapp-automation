"""Deterministic transactional domain service for PIOLET catalogue, quotes, and orders."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from apps.piolet.formatting import (
    format_cancelled_message,
    format_confirmation_message,
    format_quote_message,
)
from apps.piolet.models import (
    Conversation,
    ConversationMessage,
    Order,
    Product,
    Quote,
    QuoteStatus,
    RequestedMode,
)
from apps.piolet.pricing import compute_quote_math
from shared.db import session_scope


@dataclass(frozen=True)
class ActionOutcome:
    ok: bool
    code: str
    message: str
    quote_number: int | None = None
    total_eur: Decimal | None = None


def seed_catalogue(session_factory: sessionmaker[Session], catalogue_path: Path) -> None:
    """Idempotently seed initial products from YAML without overwriting live stock."""
    raw: dict[str, Any] = yaml.safe_load(catalogue_path.read_text(encoding="utf-8"))
    items = raw.get("products") or []
    with session_scope(session_factory) as session:
        for item in items:
            sku = str(item["sku"]).strip().upper()
            if session.get(Product, sku) is not None:
                continue
            session.add(
                Product(
                    sku=sku,
                    name=str(item["name"]).strip(),
                    unit_surface_m2=Decimal(str(item["unit_surface_m2"])),
                    unit_price_eur=Decimal(str(item["unit_price_eur"])),
                    stock_qty=int(item["stock_qty"]),
                )
            )


class PioletService:
    """Deterministic business rules and atomic SQL transactions for Exercice 1."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sf = session_factory

    def list_catalogue(self) -> list[Product]:
        with session_scope(self._sf) as session:
            return list(session.scalars(select(Product).order_by(Product.sku)))

    def get_or_create_conversation(self, *, wa_phone_e164: str, phone_number_id: str) -> int:
        with session_scope(self._sf) as session:
            conv = session.scalar(
                select(Conversation).where(Conversation.wa_phone_e164 == wa_phone_e164)
            )
            if conv is None:
                conv = Conversation(
                    wa_phone_e164=wa_phone_e164,
                    phone_number_id=phone_number_id,
                    next_quote_number=1,
                )
                session.add(conv)
                session.flush()
            return conv.id

    def get_active_quote(self, conversation_id: int) -> Quote | None:
        with session_scope(self._sf) as session:
            return session.scalar(
                select(Quote).where(
                    Quote.conversation_id == conversation_id,
                    Quote.status == QuoteStatus.ACTIVE.value,
                )
            )

    def append_message(self, conversation_id: int, role: str, content: str) -> None:
        if not content.strip():
            return
        with session_scope(self._sf) as session:
            session.add(
                ConversationMessage(
                    conversation_id=conversation_id,
                    role=role,
                    content=content.strip(),
                )
            )

    def get_recent_messages(
        self, conversation_id: int, *, limit: int = 12
    ) -> list[ConversationMessage]:
        with session_scope(self._sf) as session:
            rows = list(
                session.scalars(
                    select(ConversationMessage)
                    .where(ConversationMessage.conversation_id == conversation_id)
                    .order_by(ConversationMessage.id.desc())
                    .limit(limit)
                )
            )
            return list(reversed(rows))

    def create_quote(
        self,
        *,
        conversation_id: int,
        sku: str,
        area_m2: Decimal | None = None,
        units: int | None = None,
    ) -> ActionOutcome:
        """Create a new ACTIVE quote and mark any prior active quote SUPERSEDED (caduc)."""
        normalized_sku = sku.strip().upper()
        try:
            with session_scope(self._sf) as session:
                product = session.get(Product, normalized_sku)
                if product is None:
                    skus = ", ".join(session.scalars(select(Product.sku).order_by(Product.sku)))
                    return ActionOutcome(
                        ok=False,
                        code="UNKNOWN_SKU",
                        message=(
                            f"La référence « {normalized_sku} » n'existe pas dans le catalogue. "
                            f"Références disponibles : {skus}."
                        ),
                    )

                calc = compute_quote_math(
                    unit_surface_m2=product.unit_surface_m2,
                    unit_price_eur=product.unit_price_eur,
                    area_m2=area_m2,
                    units=units,
                )

                if calc.quantity_units > product.stock_qty:
                    return ActionOutcome(
                        ok=False,
                        code="INSUFFICIENT_STOCK",
                        message=(
                            f"Stock insuffisant pour {product.name} ({product.sku}) : "
                            f"{calc.quantity_units} pièces demandées, "
                            f"{product.stock_qty} disponibles. Aucun nouveau devis n'a été créé."
                        ),
                    )

                conv = session.get(Conversation, conversation_id)
                if conv is None:
                    return ActionOutcome(
                        ok=False,
                        code="CONVERSATION_NOT_FOUND",
                        message="Conversation introuvable.",
                    )

                prior = session.scalar(
                    select(Quote).where(
                        Quote.conversation_id == conversation_id,
                        Quote.status == QuoteStatus.ACTIVE.value,
                    )
                )
                replaces_num: int | None = None
                if prior is not None:
                    prior.status = QuoteStatus.SUPERSEDED.value
                    replaces_num = prior.quote_number
                    session.flush()

                quote_num = conv.next_quote_number
                conv.next_quote_number = quote_num + 1

                quote = Quote(
                    conversation_id=conversation_id,
                    quote_number=quote_num,
                    status=QuoteStatus.ACTIVE.value,
                    sku=product.sku,
                    product_name=product.name,
                    requested_mode=(
                        RequestedMode.AREA.value
                        if area_m2 is not None
                        else RequestedMode.UNITS.value
                    ),
                    requested_area_m2=area_m2,
                    quantity_units=calc.quantity_units,
                    covered_area_m2=calc.covered_area_m2,
                    surplus_area_m2=calc.surplus_area_m2,
                    unit_price_eur=calc.unit_price_eur,
                    total_eur=calc.total_eur,
                    replaces_quote_number=replaces_num,
                )
                session.add(quote)
                session.flush()

                return ActionOutcome(
                    ok=True,
                    code="QUOTE_CREATED",
                    message=format_quote_message(quote),
                    quote_number=quote.quote_number,
                    total_eur=quote.total_eur,
                )
        except ValueError as exc:
            return ActionOutcome(ok=False, code="INVALID_QUANTITY", message=str(exc))

    def confirm_quote(self, *, conversation_id: int, quote_number: int) -> ActionOutcome:
        """Atomically verify ACTIVE quote, decrement stock, and record Order."""
        with session_scope(self._sf) as session:
            quote = session.scalar(
                select(Quote).where(
                    Quote.conversation_id == conversation_id,
                    Quote.quote_number == quote_number,
                )
            )
            if quote is None:
                return ActionOutcome(
                    ok=False,
                    code="QUOTE_NOT_FOUND",
                    message=f"Le devis {quote_number} est introuvable pour cette conversation.",
                )

            if quote.status == QuoteStatus.SUPERSEDED.value:
                return ActionOutcome(
                    ok=False,
                    code="QUOTE_SUPERSEDED",
                    message=(
                        f"Le devis {quote_number} est caduc et ne peut plus être validé. "
                        "Veuillez valider votre dernier devis actif."
                    ),
                )

            if quote.status == QuoteStatus.CANCELLED.value:
                return ActionOutcome(
                    ok=False,
                    code="QUOTE_CANCELLED",
                    message=f"Le devis {quote_number} a été annulé et ne peut plus être validé.",
                )

            if quote.status == QuoteStatus.CONFIRMED.value:
                return ActionOutcome(
                    ok=False,
                    code="QUOTE_ALREADY_CONFIRMED",
                    message=f"Le devis {quote_number} a déjà été confirmé.",
                )

            # Atomic conditional stock decrement safe on both SQLite and PostgreSQL.
            stock_res = session.execute(
                update(Product)
                .where(
                    Product.sku == quote.sku,
                    Product.stock_qty >= quote.quantity_units,
                )
                .values(stock_qty=Product.stock_qty - quote.quantity_units)
            )
            if stock_res.rowcount != 1:
                product = session.get(Product, quote.sku)
                avail = product.stock_qty if product else 0
                return ActionOutcome(
                    ok=False,
                    code="INSUFFICIENT_STOCK",
                    message=(
                        f"Désolé, le stock n'est plus suffisant pour valider le devis "
                        f"{quote_number} ({quote.quantity_units} demandées, {avail} disponibles)."
                    ),
                )

            quote_res = session.execute(
                update(Quote)
                .where(
                    Quote.id == quote.id,
                    Quote.status == QuoteStatus.ACTIVE.value,
                )
                .values(status=QuoteStatus.CONFIRMED.value)
            )
            if quote_res.rowcount != 1:
                session.rollback()
                return ActionOutcome(
                    ok=False,
                    code="QUOTE_NOT_ACTIVE",
                    message=f"Le devis {quote_number} n'est plus actif.",
                )

            order = Order(
                quote_id=quote.id,
                conversation_id=conversation_id,
                quote_number=quote.quote_number,
                sku=quote.sku,
                product_name=quote.product_name,
                quantity_units=quote.quantity_units,
                unit_price_eur=quote.unit_price_eur,
                total_eur=quote.total_eur,
            )
            session.add(order)
            session.flush()
            return ActionOutcome(
                ok=True,
                code="ORDER_CONFIRMED",
                message=format_confirmation_message(quote),
                quote_number=quote.quote_number,
                total_eur=quote.total_eur,
            )

    def cancel_active_quote(self, *, conversation_id: int) -> ActionOutcome:
        """Cancel the current ACTIVE quote without modifying stock."""
        with session_scope(self._sf) as session:
            quote = session.scalar(
                select(Quote).where(
                    Quote.conversation_id == conversation_id,
                    Quote.status == QuoteStatus.ACTIVE.value,
                )
            )
            if quote is None:
                return ActionOutcome(
                    ok=False,
                    code="NO_ACTIVE_QUOTE",
                    message="Aucun devis actif à annuler.",
                )
            quote.status = QuoteStatus.CANCELLED.value
            return ActionOutcome(
                ok=True,
                code="QUOTE_CANCELLED",
                message=format_cancelled_message(quote.quote_number),
                quote_number=quote.quote_number,
            )
