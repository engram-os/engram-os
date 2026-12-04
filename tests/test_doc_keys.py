"""
Characterisation tests for sensors/doc_keys.py.

These pin the CURRENT behaviour of document-key extraction and embed-text
construction, moved verbatim out of sensors/ingestor.py. Tests suffixed
_KNOWN_BUG document behaviour that is wrong but intentionally unchanged by
the move; a deliberate fix should update them.
"""
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sensors.doc_keys import build_embed_text, extract_document_keys

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DENIAL = (
    "Claim Denial Notice — Aetna\n"
    "Patient: SMITH-JANE\n"
    "Claim Number: 2026-AET-19032\n"
    "Date of Service: 2026-09-12\n"
    "CPT: 99214\n"
    "Diagnosis: M54.5\n"
    "Denial Code: CO-4\n"
    "Reason: The procedure code is inconsistent with the modifier used."
)

PRIOR_AUTH = (
    "Prior Authorization Approval — Humana\n"
    "Patient: LEE-SUSAN\n"
    "Authorization Number: PA-HUM-8813\n"
    "CPT: 27447\n"
    "Diagnosis: M17.11\n"
    "Status: Approved."
)


# ── extract_document_keys ─────────────────────────────────────────────────────

def test_extracts_all_denial_fields():
    assert extract_document_keys(DENIAL) == {
        "insurer": "Aetna",
        "claim_number": "2026-AET-19032",
        "patient": "SMITH-JANE",
        "dos": "2026-09-12",
        "cpt_code": "99214",
        "icd10": "M54.5",
        "denial_code": "CO-4",
    }


def test_extracts_prior_auth_fields():
    assert extract_document_keys(PRIOR_AUTH) == {
        "insurer": "Humana",
        "auth_number": "PA-HUM-8813",
        "patient": "LEE-SUSAN",
        "cpt_code": "27447",
        "icd10": "M17.11",
    }


def test_plain_text_yields_no_keys():
    assert extract_document_keys("just some notes about lunch") == {}


def test_icd10_without_decimal_not_extracted_KNOWN_BUG():
    # I10 (hypertension) is a valid ICD-10 code; the pattern requires ".digits".
    assert "icd10" not in extract_document_keys("Diagnosis: I10")


def test_natural_case_patient_name_truncated_KNOWN_BUG():
    # Pattern stops at the first space, so only the LAST-FIRST format survives.
    assert extract_document_keys("Patient: Jane Smith")["patient"] == "Jane"


# ── build_embed_text ──────────────────────────────────────────────────────────

def test_denial_embed_text_format():
    assert build_embed_text(extract_document_keys(DENIAL)) == (
        "Aetna claim for Jane Smith claim number 2026-AET-19032 "
        "denied with code CO-4 CPT 99214 M54.5"
    )


def test_prior_auth_described_as_claim_KNOWN_BUG():
    assert build_embed_text(extract_document_keys(PRIOR_AUTH)) == (
        "Humana claim for Susan Lee authorization number PA-HUM-8813 CPT 27447 M17.11"
    )


def test_multi_part_name_is_title_cased_not_reordered():
    keys = {"patient": "DE-LA-CRUZ-MARIA"}
    assert build_embed_text(keys) == "claim for De La Cruz Maria"


def test_empty_keys_returns_none():
    assert build_embed_text({}) is None


def test_keys_with_no_embeddable_fields_returns_none():
    # dos is extracted but never used in the embed sentence.
    assert build_embed_text({"dos": "2026-01-02"}) is None


# ── Module contract: the reason doc_keys exists ───────────────────────────────

def test_import_has_no_filesystem_side_effects(tmp_path):
    """Importing doc_keys must not create identity files or inbox dirs."""
    env = {**os.environ, "HOME": str(tmp_path), "PYTHONPATH": str(PROJECT_ROOT)}
    env.pop("ENGRAM_USER_ID", None)
    result = subprocess.run(
        [sys.executable, "-c",
         "import sys, sensors.doc_keys; "
         "assert 'core.identity' not in sys.modules; "
         "assert 'sensors.ingestor' not in sys.modules"],
        env=env, cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.iterdir()) == []


# ── Wiring: ingestor still uses these functions ───────────────────────────────

def test_ingestor_posts_embed_text_built_by_doc_keys(tmp_path):
    inbox = tmp_path / "inbox"
    for d in (inbox, inbox / "processed", inbox / "failed"):
        d.mkdir()
    (inbox / "denial.txt").write_text(DENIAL)

    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"status": "stored", "id": "abc123"}

    from sensors import ingestor
    with (
        patch.object(ingestor, "INBOX_DIR", str(inbox)),
        patch.object(ingestor, "PROCESSED_DIR", str(inbox / "processed")),
        patch.object(ingestor, "FAILED_DIR", str(inbox / "failed")),
        patch.object(ingestor.gateway, "post", return_value=mock_resp) as post,
    ):
        ingestor.scan_inbox()

    payload = post.call_args.kwargs["json"]
    assert payload["embed_text"] == build_embed_text(extract_document_keys(DENIAL))
    assert payload["document_keys"]["claim_number"] == "2026-AET-19032"
