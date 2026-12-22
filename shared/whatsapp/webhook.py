"""Meta webhook challenge verification and raw-body HMAC-SHA256 checking."""

from __future__ import annotations

import hashlib
import hmac

from shared.config import CommonSettings


def verify_webhook_challenge(
    *,
    mode: str | None,
    verify_token: str | None,
    challenge: str | None,
    expected_token: str,
) -> str | None:
    """Validate Meta's GET hub challenge; return challenge string on match or None."""
    if not expected_token or mode != "subscribe" or not verify_token or challenge is None:
        return None
    # Compare bytes: compare_digest raises TypeError on non-ASCII strings.
    if hmac.compare_digest(verify_token.encode("utf-8"), expected_token.encode("utf-8")):
        return challenge
    return None


def compute_meta_signature(raw_body: bytes, app_secret: str) -> str:
    """Compute the 'sha256=<hex>' header value for a raw webhook body."""
    digest = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_meta_signature(
    raw_body: bytes,
    signature_header: str | None,
    app_secret: str,
) -> bool:
    """Constant-time verification of Meta's X-Hub-Signature-256 header."""
    if not app_secret or not signature_header:
        return False
    if not signature_header.startswith("sha256="):
        return False
    expected = compute_meta_signature(raw_body, app_secret)
    return hmac.compare_digest(signature_header.encode("utf-8"), expected.encode("utf-8"))


def is_webhook_authorized(
    raw_body: bytes,
    signature_header: str | None,
    settings: CommonSettings,
) -> bool:
    """Verify webhook signature, honoring explicit dev-only unsigned bypass."""
    if settings.allow_unsigned_webhooks and settings.app_env != "prod":
        return True
    return verify_meta_signature(raw_body, signature_header, settings.meta_app_secret)
