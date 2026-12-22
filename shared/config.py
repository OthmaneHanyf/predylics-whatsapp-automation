"""Shared configuration settings and fail-closed YAML/JSON reloader."""

from __future__ import annotations

import hashlib
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class CommonSettings(BaseSettings):
    """Environment-driven settings shared by both WhatsApp services."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: Literal["dev", "test", "prod"] = "dev"
    log_level: str = "INFO"

    meta_graph_api_version: str = "v27.0"
    meta_graph_base_url: str = "https://graph.facebook.com"
    meta_whatsapp_access_token: str = ""
    meta_app_secret: str = ""
    meta_webhook_verify_token: str = ""
    allow_unsigned_webhooks: bool = False
    meta_media_allowed_hosts: str = "lookaside.fbsbx.com,fbsbx.com,fbcdn.net"
    audit_hash_salt: str = "local-dev-salt"

    @model_validator(mode="after")
    def _block_unsigned_webhooks_in_prod(self) -> CommonSettings:
        if self.app_env == "prod" and self.allow_unsigned_webhooks:
            raise ValueError("ALLOW_UNSIGNED_WEBHOOKS cannot be enabled when APP_ENV=prod")
        return self

    @property
    def allowed_media_host_suffixes(self) -> tuple[str, ...]:
        return tuple(
            h.strip().lower().lstrip(".")
            for h in self.meta_media_allowed_hosts.split(",")
            if h.strip()
        )


class ConfigLoadError(RuntimeError):
    """Raised when an external configuration file is missing or invalid."""


@dataclass(frozen=True)
class _FileFingerprint:
    st_mtime_ns: int
    st_size: int
    st_ino: int
    sha256: str


class FailClosedFileCache[T]:
    """Stat + SHA-256 hot-reloading cache that never serves stale data on error.

    If the backing file disappears, becomes unreadable, or fails parsing/validation,
    the cached value is cleared and ConfigLoadError is raised immediately.
    """

    def __init__(self, path: Path, parser: Callable[[dict[str, Any]], T]) -> None:
        self._path = path
        self._parser = parser
        self._lock = threading.Lock()
        self._fingerprint: _FileFingerprint | None = None
        self._value: T | None = None

    @property
    def path(self) -> Path:
        return self._path

    def get(self) -> T:
        with self._lock:
            try:
                stat = os.stat(self._path)
                raw = self._path.read_bytes()
            except OSError as exc:
                self._clear()
                raise ConfigLoadError(f"Configuration file unavailable: {self._path.name}") from exc

            digest = hashlib.sha256(raw).hexdigest()
            fp = _FileFingerprint(
                st_mtime_ns=stat.st_mtime_ns,
                st_size=stat.st_size,
                st_ino=stat.st_ino,
                sha256=digest,
            )
            if self._value is not None and self._fingerprint == fp:
                return self._value

            try:
                parsed_raw = yaml.safe_load(raw.decode("utf-8"))
                if not isinstance(parsed_raw, dict):
                    raise ValueError("Top-level configuration must be a mapping")
                value = self._parser(parsed_raw)
            except Exception as exc:
                self._clear()
                raise ConfigLoadError(f"Invalid configuration in {self._path.name}: {exc}") from exc

            self._fingerprint = fp
            self._value = value
            return value

    def _clear(self) -> None:
        self._fingerprint = None
        self._value = None
