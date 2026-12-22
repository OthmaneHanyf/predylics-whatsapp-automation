"""Exact-command regex fast-path bypassing the LLM for critical state transitions."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

_FR_WORDS: dict[str, int] = {
    "un": 1,
    "une": 1,
    "deux": 2,
    "trois": 3,
    "quatre": 4,
    "cinq": 5,
    "six": 6,
    "sept": 7,
    "huit": 8,
    "neuf": 9,
    "dix": 10,
    "onze": 11,
    "douze": 12,
    "treize": 13,
    "quatorze": 14,
    "quinze": 15,
    "seize": 16,
    "dix sept": 17,
    "dix huit": 18,
    "dix neuf": 19,
    "vingt": 20,
}

_CONFIRM_RE = re.compile(
    r"^(?:je\s+)?valid(?:e|er)\s+le\s+devis\s+(?:n[°o]?\s*)?(\d+|[a-z]+(?:\s+[a-z]+)?)$"
)
_CANCEL_RE = re.compile(r"^(?:annuler|annule|j\s*['’]?\s*annule)$")


@dataclass(frozen=True)
class FastPathCommand:
    kind: Literal["confirm", "cancel"]
    quote_number: int | None = None


def _normalize_command_text(text: str) -> str:
    stripped = text.strip().lower()
    stripped = "".join(
        ch for ch in unicodedata.normalize("NFKD", stripped) if not unicodedata.combining(ch)
    )
    stripped = re.sub(r"[.!?,;:«»\"'()\-]+", " ", stripped)
    return re.sub(r"\s+", " ", stripped).strip()


def parse_fast_path_command(text: str) -> FastPathCommand | None:
    """Parse unambiguous confirm/cancel commands deterministically."""
    normalized = _normalize_command_text(text)
    if not normalized:
        return None

    if _CANCEL_RE.fullmatch(normalized):
        return FastPathCommand(kind="cancel")

    match = _CONFIRM_RE.fullmatch(normalized)
    if not match:
        return None

    token = match.group(1).strip()
    if token.isdigit():
        num = int(token)
        return FastPathCommand(kind="confirm", quote_number=num) if num > 0 else None

    word_num = _FR_WORDS.get(token)
    if word_num is not None:
        return FastPathCommand(kind="confirm", quote_number=word_num)
    return None
