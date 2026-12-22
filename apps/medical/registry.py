"""Dynamic fail-closed registry loader for doctor number and patient authorizations."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from shared.config import ConfigLoadError, FailClosedFileCache
from shared.whatsapp.phone import normalize_e164


class PatientRegistryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    patient_id: str = Field(min_length=2, max_length=32)
    phone: str
    prescription_file: str = Field(min_length=1, max_length=255)
    authorized: bool = False

    @field_validator("patient_id")
    @classmethod
    def _upper_patient_id(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("phone")
    @classmethod
    def _normalize_phone(cls, value: str) -> str:
        return normalize_e164(value)

    @field_validator("prescription_file")
    @classmethod
    def _reject_traversal_hint(cls, value: str) -> str:
        cleaned = value.strip()
        if Path(cleaned).is_absolute() or ".." in Path(cleaned).parts:
            raise ValueError("prescription_file must be a relative path inside prescriptions_dir")
        return cleaned


class RawRegistryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doctor_phone_number_id: str = Field(min_length=1)
    prescriptions_dir: str = "./apps/medical/config/prescriptions"
    patients: list[PatientRegistryEntry] = Field(default_factory=list)


@dataclass(frozen=True)
class LoadedRegistry:
    doctor_phone_number_id: str
    prescriptions_dir: Path
    by_phone: dict[str, PatientRegistryEntry]

    def resolve_prescription_path(self, entry: PatientRegistryEntry) -> Path:
        """Resolve and strictly confine a prescription file inside prescriptions_dir."""
        base_dir = self.prescriptions_dir.resolve()
        candidate = (base_dir / entry.prescription_file).resolve()
        if not candidate.is_relative_to(base_dir):
            raise ConfigLoadError("Prescription path escapes prescriptions_dir")
        if not candidate.is_file():
            raise ConfigLoadError(f"Prescription file missing: {entry.prescription_file}")
        return candidate


class MedicalRegistryLoader:
    """Stat + SHA-256 hot-reloading registry with strict fail-closed semantics."""

    def __init__(self, registry_path: Path, *, prescriptions_dir_override: Path | None = None):
        self._prescriptions_override = prescriptions_dir_override
        self._cache = FailClosedFileCache(registry_path, self._parse)

    def _parse(self, data: dict[str, Any]) -> LoadedRegistry:
        raw = RawRegistryConfig.model_validate(data)
        by_phone: dict[str, PatientRegistryEntry] = {}
        seen_ids: set[str] = set()
        for entry in raw.patients:
            if entry.phone in by_phone:
                raise ValueError(f"Duplicate phone number in registry: {entry.phone}")
            if entry.patient_id in seen_ids:
                raise ValueError(f"Duplicate patient_id in registry: {entry.patient_id}")
            by_phone[entry.phone] = entry
            seen_ids.add(entry.patient_id)

        prescriptions_dir = (
            self._prescriptions_override
            if self._prescriptions_override is not None
            else Path(raw.prescriptions_dir)
        )
        return LoadedRegistry(
            doctor_phone_number_id=raw.doctor_phone_number_id.strip(),
            prescriptions_dir=prescriptions_dir,
            by_phone=by_phone,
        )

    def load(self) -> LoadedRegistry:
        return self._cache.get()

    def effective_phone_number_id(self, env_override: str) -> str:
        """Resolve doctor phone_number_id (env var takes precedence over YAML)."""
        if env_override.strip():
            return env_override.strip()
        return self.load().doctor_phone_number_id
