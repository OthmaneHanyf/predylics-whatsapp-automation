"""Environment settings for Exercice 1 (PIOLET assistant)."""

from __future__ import annotations

from pathlib import Path

from shared.config import CommonSettings


class PioletSettings(CommonSettings):
    """Settings for the PIOLET construction materials ordering service."""

    piolet_phone_number_id: str = ""
    piolet_database_url: str = "sqlite:///./data/piolet.db"
    piolet_catalogue_path: Path = Path("./apps/piolet/config/catalogue.yaml")
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_max_tool_calls: int = 5
    gemini_timeout_seconds: float = 15.0
    piolet_history_limit: int = 12
    piolet_max_audio_bytes: int = 16 * 1024 * 1024
