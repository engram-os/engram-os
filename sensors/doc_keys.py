"""Structured key extraction and embed-text construction for ingested documents.

Kept free of import-time side effects (unlike sensors/ingestor.py, which creates
the identity file and inbox dirs on import) so the retrieval eval can reuse the
exact production logic.
"""
import re

PATTERNS = {
    "insurer":      r"(?i)(?:claim\s+denial\s+notice|prior\s+authorization[\w\s]*)\s*[—\-]+\s*(.+)",
    "claim_number": r"(?i)claim\s*(?:number|#|no\.?)\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-]+)",
    "auth_number":  r"(?i)authorization\s+number\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-]+)",
    "reference":    r"(?i)reference(?:\s*(?:number|no\.?))?\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-]+)",
    "patient":      r"(?i)patient\s*[:\-]\s*([A-Z][A-Z\-]+)",
    "dos":          r"(?i)date\s+of\s+service\s*[:\-]\s*(\d{4}-\d{2}-\d{2})",
    "cpt_code":     r"(?i)CPT\s*[:\-]?\s*(\d{5})",
    "icd10":        r"\b([A-Z]\d{2}\.\d{1,4})\b",
    "denial_code":  r"(?i)\b(CO-\d+|PR-\d+|OA-\d+|PI-\d+)\b",
}

def extract_document_keys(text: str) -> dict:
    """Extract structured identifiers for composite identity and discriminative embedding."""
    keys = {}
    for field, pattern in PATTERNS.items():
        match = re.search(pattern, text)
        if match:
            keys[field] = match.group(1).strip()
    return keys


def build_embed_text(keys: dict) -> str | None:
    """Build a natural language embed sentence from extracted keys.

    Key:value format embeds in a different region of the vector space than
    natural language queries. Since deduplication is handled by the composite
    key hash (SHA256), embed_text can be optimised purely for retrieval.
    """
    if not keys:
        return None
    parts = []
    if "insurer" in keys:
        parts.append(keys["insurer"])
    patient = keys.get("patient", "")
    if patient:
        # LAST-FIRST → First Last
        name_parts = patient.replace("-", " ").split()
        if len(name_parts) == 2:
            patient_nl = f"{name_parts[1]} {name_parts[0]}".title()
        else:
            patient_nl = patient.replace("-", " ").title()
        parts.append(f"claim for {patient_nl}")
    if "claim_number" in keys:
        parts.append(f"claim number {keys['claim_number']}")
    if "auth_number" in keys:
        parts.append(f"authorization number {keys['auth_number']}")
    if "denial_code" in keys:
        parts.append(f"denied with code {keys['denial_code']}")
    if "cpt_code" in keys:
        parts.append(f"CPT {keys['cpt_code']}")
    if "icd10" in keys:
        parts.append(keys["icd10"])
    return " ".join(parts) if parts else None
