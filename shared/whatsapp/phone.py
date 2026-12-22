"""E.164 phone normalization handling Meta's '+'-less digits and FR local formats."""

from __future__ import annotations

import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberFormat


def normalize_e164(raw: str, *, default_region: str = "FR") -> str:
    """Normalize a phone number string to strict E.164 (e.g., '+33612345678').

    Handles Meta WhatsApp Cloud API's digits-only format ('33612345678'),
    international '00' prefixes ('0033612345678'), and French national numbers
    ('06 12 34 56 78'). Raises ValueError when invalid.
    """
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Phone number is empty")

    digits_only = (
        cleaned.replace(" ", "").replace("-", "").replace(".", "").replace("(", "").replace(")", "")
    )
    candidate = cleaned
    if digits_only.startswith("00"):
        candidate = "+" + digits_only[2:]
    elif digits_only.isdigit() and not digits_only.startswith("0") and len(digits_only) >= 10:
        # Meta WhatsApp Cloud API omits the leading '+' on inbound `from` / `wa_id`.
        candidate = "+" + digits_only

    try:
        parsed = phonenumbers.parse(candidate, default_region)
    except NumberParseException as exc:
        raise ValueError(f"Invalid phone number: {raw!r}") from exc

    if not phonenumbers.is_possible_number(parsed) or not phonenumbers.is_valid_number(parsed):
        raise ValueError(f"Invalid phone number: {raw!r}")

    return phonenumbers.format_number(parsed, PhoneNumberFormat.E164)
