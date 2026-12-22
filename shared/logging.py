"""Minimal JSON stdout logging with phone number masking."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any


def mask_phone(phone: str | None) -> str:
    """Return a privacy-safe masked phone string (e.g., '+33******78')."""
    if not phone:
        return "<unknown>"
    cleaned = phone.strip()
    if len(cleaned) <= 4:
        return "****"
    prefix = cleaned[:3] if cleaned.startswith("+") else cleaned[:2]
    suffix = cleaned[-2:]
    masked_len = max(len(cleaned) - len(prefix) - len(suffix), 2)
    return f"{prefix}{'*' * masked_len}{suffix}"


def hash_sender(phone: str, salt: str) -> str:
    """Return a keyed SHA-256 hex digest for correlating a sender without raw PII."""
    return hmac.new(salt.encode("utf-8"), phone.encode("utf-8"), hashlib.sha256).hexdigest()


class JsonFormatter(logging.Formatter):
    """Compact single-line JSON log formatter."""

    _RESERVED = frozenset(
        {
            "args",
            "asctime",
            "created",
            "exc_info",
            "exc_text",
            "filename",
            "funcName",
            "levelname",
            "levelno",
            "lineno",
            "module",
            "msecs",
            "message",
            "msg",
            "name",
            "pathname",
            "process",
            "processName",
            "relativeCreated",
            "stack_info",
            "thread",
            "threadName",
            "taskName",
        }
    )

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in self._RESERVED and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Configure root logger for structured JSON output to stdout."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())
