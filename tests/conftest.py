"""Shared test fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "sample_pdfs"


@pytest.fixture
def bilan_p01_bytes() -> bytes:
    return (FIXTURES_DIR / "bilan-P01.pdf").read_bytes()


@pytest.fixture
def bilan_p02_bytes() -> bytes:
    return (FIXTURES_DIR / "bilan-P02.pdf").read_bytes()


@pytest.fixture
def ordonnance_p01_bytes() -> bytes:
    return (FIXTURES_DIR / "ordonnance-P01.pdf").read_bytes()


@pytest.fixture
def ordonnance_p02_bytes() -> bytes:
    return (FIXTURES_DIR / "ordonnance-P02.pdf").read_bytes()
