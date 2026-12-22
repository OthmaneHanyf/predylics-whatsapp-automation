"""Canonical server-rendered French messages for PIOLET."""

from __future__ import annotations

from apps.piolet.models import Product, Quote, RequestedMode
from apps.piolet.pricing import format_eur, format_number_fr


def format_quote_message(quote: Quote) -> str:
    """Render quote message matching the exact brief format."""
    header = f"Devis {quote.quote_number}"
    if quote.replaces_quote_number is not None:
        header += f" • Remplace le devis {quote.replaces_quote_number}"

    unit_word = "pièce" if quote.quantity_units == 1 else "pièces"
    qty_part = f"{quote.quantity_units} {unit_word}"
    if quote.requested_mode == RequestedMode.AREA.value and quote.requested_area_m2 is not None:
        req = format_number_fr(quote.requested_area_m2)
        cov = format_number_fr(quote.covered_area_m2)
        if quote.surplus_area_m2 > 0:
            sur = format_number_fr(quote.surplus_area_m2)
            qty_part += f" (couvre {cov} m² pour {req} m² demandés, surplus {sur} m²)"
        else:
            qty_part += f" (couvre exactement {cov} m²)"

    return (
        f"{header}. {quote.product_name} ({quote.sku}), "
        f"{qty_part} à {format_eur(quote.unit_price_eur)} chacune. "
        f"Total à payer {format_eur(quote.total_eur)}. "
        f"Pour commander, écrivez ou dites « Je valide le devis {quote.quote_number} ». "
        f"Vous pouvez aussi modifier la demande ou répondre « Annuler »."
    )


def format_confirmation_message(quote: Quote) -> str:
    unit_word = "pièce" if quote.quantity_units == 1 else "pièces"
    return (
        f"Votre commande est confirmée ! "
        f"(Devis {quote.quote_number} : {quote.product_name} ({quote.sku}), "
        f"{quote.quantity_units} {unit_word}, total {format_eur(quote.total_eur)})."
    )


def format_cancelled_message(quote_number: int) -> str:
    return (
        f"Le devis {quote_number} a été annulé. Aucun stock n'a été réservé. "
        f"Vous pouvez envoyer une nouvelle demande à tout moment."
    )


def format_catalogue_message(products: list[Product]) -> str:
    lines = ["Catalogue PIOLET disponible :"]
    for p in products:
        lines.append(
            f"- {p.sku} : {p.name}, {format_number_fr(p.unit_surface_m2)} m²/pièce, "
            f"{format_eur(p.unit_price_eur)}, stock : {p.stock_qty}"
        )
    return "\n".join(lines)
