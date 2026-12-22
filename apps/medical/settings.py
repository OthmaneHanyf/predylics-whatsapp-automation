"""Environment settings for the medical prescription routing service."""

from __future__ import annotations

from pathlib import Path

from shared.config import CommonSettings


class MedicalSettings(CommonSettings):
    """Settings for Exercice 2 (strictly zero LLM dependencies)."""

    medical_phone_number_id: str = ""
    medical_database_url: str = "sqlite:///./data/medical.db"
    medical_registry_path: Path = Path("./apps/medical/config/registry.yaml")
    medical_prescriptions_dir: Path | None = None
    medical_max_pdf_bytes: int = 10 * 1024 * 1024
    medical_max_pdf_pages: int = 20
