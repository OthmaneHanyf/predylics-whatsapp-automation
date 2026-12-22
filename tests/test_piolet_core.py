"""Unit and concurrency tests for Exercice 1 deterministic core."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from apps.piolet.commands import parse_fast_path_command
from apps.piolet.models import Order, Product, Quote, QuoteStatus
from apps.piolet.pricing import ceil_units_for_area, compute_quote_math, format_eur
from apps.piolet.service import PioletService, seed_catalogue
from shared.db import Base, create_db_engine, create_session_factory

CATALOGUE_PATH = (
    Path(__file__).resolve().parent.parent / "apps" / "piolet" / "config" / "catalogue.yaml"
)


def _make_service(tmp_path: Path) -> tuple[PioletService, object]:
    engine = create_db_engine(f"sqlite:///{tmp_path / 'piolet.db'}")
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)
    seed_catalogue(sf, CATALOGUE_PATH)
    return PioletService(sf), sf


@pytest.mark.parametrize(
    ("area", "unit_surface", "expected"),
    [
        ("7", "3", 3),
        ("6.0", "3", 2),
        ("4.5", "1.5", 3),
        ("0.1", "1.5", 1),
        ("3.01", "3", 2),
    ],
)
def test_exact_ceil_units(area: str, unit_surface: str, expected: int) -> None:
    assert ceil_units_for_area(Decimal(area), Decimal(unit_surface)) == expected


def test_quote_math_and_french_formatting() -> None:
    q = compute_quote_math(
        unit_surface_m2=Decimal("3"),
        unit_price_eur=Decimal("9.20"),
        area_m2=Decimal("7"),
    )
    assert q.quantity_units == 3
    assert q.covered_area_m2 == Decimal("9.00")
    assert q.surplus_area_m2 == Decimal("2.00")
    assert q.total_eur == Decimal("27.60")
    assert format_eur(q.total_eur) == "27,60 €"

    q_hyd = compute_quote_math(
        unit_surface_m2=Decimal("3"),
        unit_price_eur=Decimal("14.80"),
        units=5,
    )
    assert q_hyd.total_eur == Decimal("74.00")
    assert format_eur(q_hyd.total_eur) == "74,00 €"


def test_fast_path_commands() -> None:
    c1 = parse_fast_path_command("Je valide le devis 2")
    assert c1 is not None and c1.kind == "confirm" and c1.quote_number == 2

    c2 = parse_fast_path_command("Je valide le devis deux !")
    assert c2 is not None and c2.kind == "confirm" and c2.quote_number == 2

    c3 = parse_fast_path_command("Annuler.")
    assert c3 is not None and c3.kind == "cancel"

    assert parse_fast_path_command("Il me faut 7 m² de plaques standard") is None


def test_brief_scenario_supersede_and_confirm(tmp_path: Path) -> None:
    service, sf = _make_service(tmp_path)
    conv_id = service.get_or_create_conversation(wa_phone_e164="+33611111111", phone_number_id="p1")

    q1 = service.create_quote(conversation_id=conv_id, sku="STD", area_m2=Decimal("7"))
    assert q1.ok and q1.quote_number == 1
    assert "Devis 1" in q1.message
    assert "27,60 €" in q1.message
    assert "surplus 2 m²" in q1.message

    q2 = service.create_quote(conversation_id=conv_id, sku="HYD", units=5)
    assert q2.ok and q2.quote_number == 2
    assert "Devis 2 • Remplace le devis 1" in q2.message
    assert "74,00 €" in q2.message

    # Superseded quote 1 must be rejected.
    rej = service.confirm_quote(conversation_id=conv_id, quote_number=1)
    assert not rej.ok and rej.code == "QUOTE_SUPERSEDED"

    # Cross-thread confirmation must be rejected (IDOR guard).
    other_conv = service.get_or_create_conversation(
        wa_phone_e164="+33699999999", phone_number_id="p1"
    )
    cross = service.confirm_quote(conversation_id=other_conv, quote_number=2)
    assert not cross.ok and cross.code == "QUOTE_NOT_FOUND"

    # Confirming quote 2 decrements HYD stock from 12 -> 7 atomically.
    conf = service.confirm_quote(conversation_id=conv_id, quote_number=2)
    assert conf.ok and "Votre commande est confirmée !" in conf.message

    with sf() as session:  # type: ignore[operator]
        hyd = session.get(Product, "HYD")
        std = session.get(Product, "STD")
        assert hyd is not None and hyd.stock_qty == 7
        assert std is not None and std.stock_qty == 40
        assert len(list(session.scalars(select(Order)))) == 1
        quote1 = session.scalar(select(Quote).where(Quote.quote_number == 1))
        assert quote1 is not None and quote1.status == QuoteStatus.SUPERSEDED.value


def test_cancel_and_out_of_stock_preserve_stock_and_prior_quote(tmp_path: Path) -> None:
    service, sf = _make_service(tmp_path)
    conv_id = service.get_or_create_conversation(wa_phone_e164="+33611111111", phone_number_id="p1")

    q1 = service.create_quote(conversation_id=conv_id, sku="HYD", units=4)
    assert q1.ok

    # Requesting 15 HYD (> 12 stock) fails cleanly without superseding quote 1.
    too_big = service.create_quote(conversation_id=conv_id, sku="HYD", units=15)
    assert not too_big.ok and too_big.code == "INSUFFICIENT_STOCK"
    active = service.get_active_quote(conv_id)
    assert active is not None and active.quote_number == 1

    cancelled = service.cancel_active_quote(conversation_id=conv_id)
    assert cancelled.ok
    rej = service.confirm_quote(conversation_id=conv_id, quote_number=1)
    assert not rej.ok and rej.code == "QUOTE_CANCELLED"

    with sf() as session:  # type: ignore[operator]
        hyd = session.get(Product, "HYD")
        assert hyd is not None and hyd.stock_qty == 12


def test_concurrent_stock_race_prevents_oversell(tmp_path: Path) -> None:
    """Two threads each confirm 8 HYD against stock 12: exactly one must win."""
    service, sf = _make_service(tmp_path)
    c1 = service.get_or_create_conversation(wa_phone_e164="+33611111111", phone_number_id="p1")
    c2 = service.get_or_create_conversation(wa_phone_e164="+33622222222", phone_number_id="p1")

    q1 = service.create_quote(conversation_id=c1, sku="HYD", units=8)
    q2 = service.create_quote(conversation_id=c2, sku="HYD", units=8)
    assert q1.ok and q2.ok

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(service.confirm_quote, conversation_id=c1, quote_number=1)
        f2 = pool.submit(service.confirm_quote, conversation_id=c2, quote_number=1)
        results = [f1.result(), f2.result()]

    codes = sorted(r.code for r in results)
    assert codes == ["INSUFFICIENT_STOCK", "ORDER_CONFIRMED"]

    with sf() as session:  # type: ignore[operator]
        hyd = session.get(Product, "HYD")
        assert hyd is not None and hyd.stock_qty == 4
        assert len(list(session.scalars(select(Order)))) == 1
