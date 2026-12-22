"""Exact Decimal/Fraction arithmetic and French currency/number formatting."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction


@dataclass(frozen=True)
class QuoteCalculation:
    quantity_units: int
    covered_area_m2: Decimal
    surplus_area_m2: Decimal
    unit_price_eur: Decimal
    total_eur: Decimal


def ceil_units_for_area(area_m2: Decimal, unit_surface_m2: Decimal) -> int:
    """Compute exact integer units needed to cover area_m2 without float drift."""
    if area_m2 <= 0:
        raise ValueError("La surface demandée doit être supérieure à zéro.")
    if unit_surface_m2 <= 0:
        raise ValueError("La surface unitaire du produit doit être supérieure à zéro.")
    # Rational division guarantees exact multiples (e.g., 4.5 / 1.5 == 3, 6.0 / 3.0 == 2).
    return math.ceil(Fraction(area_m2) / Fraction(unit_surface_m2))


def compute_quote_math(
    *,
    unit_surface_m2: Decimal,
    unit_price_eur: Decimal,
    area_m2: Decimal | None = None,
    units: int | None = None,
) -> QuoteCalculation:
    """Compute exact unit count, covered area, surplus, and EUR total.

    ValueError messages are in French because they are sent to the customer as-is.
    """
    if (area_m2 is None) == (units is None):
        raise ValueError(
            "Quelle quantité souhaitez-vous ? Indiquez une surface en m² ou un nombre de pièces."
        )

    if area_m2 is not None:
        qty = ceil_units_for_area(area_m2, unit_surface_m2)
        covered = (unit_surface_m2 * qty).quantize(Decimal("0.01"))
        surplus = (covered - area_m2).quantize(Decimal("0.01"))
    else:
        assert units is not None
        if units <= 0:
            raise ValueError("Le nombre de pièces doit être supérieur à zéro.")
        qty = units
        covered = (unit_surface_m2 * qty).quantize(Decimal("0.01"))
        surplus = Decimal("0.00")

    unit_price = unit_price_eur.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total = (unit_price * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return QuoteCalculation(
        quantity_units=qty,
        covered_area_m2=covered,
        surplus_area_m2=surplus,
        unit_price_eur=unit_price,
        total_eur=total,
    )


def format_eur(amount: Decimal) -> str:
    """Format Decimal as French euros (e.g., '74,00 €')."""
    quantized = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{quantized:.2f}".replace(".", ",") + " €"


def format_number_fr(value: Decimal) -> str:
    """Format surface cleanly in French (e.g., '9', '1,5', '4,5')."""
    normalized = value.normalize()
    text = format(normalized, "f")
    return text.replace(".", ",")
