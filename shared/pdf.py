"""Strict PDF validation and deterministic patient/document extraction."""

from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass
from typing import Literal

from pypdf import PdfReader

DocumentKind = Literal["bilan", "ordonnance"]

# Matches the exact fictional identifier line while ignoring decoy digits in headers.
_PATIENT_ID_RE = re.compile(r"Identifiant\s+patient\s+fictif\s*/\s*(P\d{2,})", re.IGNORECASE)
_BILAN_MARKER_RE = re.compile(r"\bBilan\s+fictif\b", re.IGNORECASE)
_ORDONNANCE_MARKER_RE = re.compile(r"\bOrdonnance\s+fictive\b", re.IGNORECASE)


class PdfValidationError(ValueError):
    """Raised when a PDF fails structural, kind, or patient-ID verification."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ParsedMedicalPdf:
    """Verified metadata extracted deterministically from a medical fixture PDF."""

    sha256: str
    kind: DocumentKind
    patient_id: str
    page_count: int


def sha256_hex(data: bytes) -> str:
    """Return lowercase SHA-256 hex digest."""
    return hashlib.sha256(data).hexdigest()


def extract_pdf_text(data: bytes, *, max_bytes: int, max_pages: int) -> tuple[str, int]:
    """Validate basic PDF structure and extract full text layer safely."""
    if not data:
        raise PdfValidationError("PDF_EMPTY", "PDF payload is empty")
    if len(data) > max_bytes:
        raise PdfValidationError("PDF_TOO_LARGE", f"PDF exceeds max size ({max_bytes} bytes)")
    if not data.startswith(b"%PDF-"):
        raise PdfValidationError("PDF_INVALID_MAGIC", "File does not start with %PDF- header")

    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
    except Exception as exc:
        raise PdfValidationError("PDF_CORRUPT", "Unable to parse PDF") from exc

    if reader.is_encrypted:
        raise PdfValidationError("PDF_ENCRYPTED", "Encrypted PDFs are rejected")

    page_count = len(reader.pages)
    if page_count == 0 or page_count > max_pages:
        raise PdfValidationError(
            "PDF_INVALID_PAGE_COUNT",
            f"PDF page count {page_count} outside allowed range [1, {max_pages}]",
        )

    try:
        text = "\n".join((page.extract_text() or "") for page in reader.pages).strip()
    except Exception as exc:
        raise PdfValidationError("PDF_TEXT_EXTRACT_FAILED", "Unable to extract PDF text") from exc

    if not text:
        raise PdfValidationError("PDF_NO_TEXT", "PDF contains no extractable text")
    return text, page_count


def detect_document_kind(text: str) -> DocumentKind:
    """Classify the PDF strictly as either 'bilan' or 'ordonnance'."""
    is_bilan = bool(_BILAN_MARKER_RE.search(text))
    is_ordonnance = bool(_ORDONNANCE_MARKER_RE.search(text))
    if is_bilan and not is_ordonnance:
        return "bilan"
    if is_ordonnance and not is_bilan:
        return "ordonnance"
    if is_bilan and is_ordonnance:
        raise PdfValidationError(
            "PDF_AMBIGUOUS_KIND",
            "PDF contains conflicting bilan and ordonnance markers",
        )
    raise PdfValidationError("PDF_UNKNOWN_KIND", "PDF lacks required document kind marker")


def extract_single_patient_id(text: str) -> str:
    """Extract exactly one patient identifier (normalized uppercase) or fail closed."""
    matches = {m.upper() for m in _PATIENT_ID_RE.findall(text)}
    if not matches:
        raise PdfValidationError("PDF_MISSING_PATIENT_ID", "No patient identifier found in PDF")
    if len(matches) > 1:
        raise PdfValidationError(
            "PDF_MULTIPLE_PATIENT_IDS",
            f"Multiple distinct patient identifiers found: {sorted(matches)}",
        )
    return next(iter(matches))


def parse_medical_pdf(
    data: bytes,
    *,
    expected_kind: DocumentKind,
    max_bytes: int = 10 * 1024 * 1024,
    max_pages: int = 20,
) -> ParsedMedicalPdf:
    """Validate structure, document kind, and single patient ID for a medical PDF."""
    text, page_count = extract_pdf_text(data, max_bytes=max_bytes, max_pages=max_pages)
    kind = detect_document_kind(text)
    if kind != expected_kind:
        raise PdfValidationError(
            "PDF_WRONG_KIND",
            f"Expected {expected_kind} PDF, got {kind}",
        )
    patient_id = extract_single_patient_id(text)
    return ParsedMedicalPdf(
        sha256=sha256_hex(data),
        kind=kind,
        patient_id=patient_id,
        page_count=page_count,
    )
