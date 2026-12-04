"""Unit tests for evals/ranking.py — pure scoring helpers for the retrieval eval.

ranking.py must never import qdrant_client or ollama (conftest stubs them), so
these run in the normal suite against real logic.
"""
import math

import pytest

from evals.ranking import (
    mean_ignoring_none,
    mrr_at_k,
    no_answer_false_positive,
    recall_at_k,
    rrf_fuse,
    threshold_metrics,
    tokenize,
)


# ── recall_at_k ───────────────────────────────────────────────────────────────

def test_recall_all_relevant_in_top_k():
    assert recall_at_k(["a", "b", "c"], {"a", "b"}, k=5) == 1.0


def test_recall_partial():
    assert recall_at_k(["a", "x", "y"], {"a", "b"}, k=5) == 0.5


def test_recall_ignores_hits_beyond_k():
    assert recall_at_k(["x", "y", "a"], {"a"}, k=2) == 0.0


def test_recall_ranked_shorter_than_k():
    assert recall_at_k(["a"], {"a"}, k=10) == 1.0


def test_recall_rejects_empty_relevant():
    with pytest.raises(ValueError):
        recall_at_k(["a"], set(), k=5)


def test_recall_rejects_k_below_one():
    with pytest.raises(ValueError):
        recall_at_k(["a"], {"a"}, k=0)


# ── mrr_at_k ──────────────────────────────────────────────────────────────────

def test_mrr_first_relevant_at_rank_three():
    assert math.isclose(mrr_at_k(["x", "y", "a", "b"], {"a", "b"}, k=10), 1 / 3)


def test_mrr_zero_when_no_relevant_in_top_k():
    assert mrr_at_k(["x", "y", "a"], {"a"}, k=2) == 0.0


def test_mrr_rejects_empty_relevant():
    with pytest.raises(ValueError):
        mrr_at_k(["a"], set(), k=5)


# ── threshold_metrics ─────────────────────────────────────────────────────────

def test_threshold_recall_and_precision():
    hits = [("a", 0.80), ("b", 0.50), ("c", 0.40)]
    m = threshold_metrics(hits, {"a", "c"}, cutoff=0.45)
    assert m["passed"] == ["a", "b"]
    assert m["recall"] == 0.5
    assert m["precision"] == 0.5


def test_threshold_is_inclusive():
    m = threshold_metrics([("a", 0.45)], {"a"}, cutoff=0.45)
    assert m["passed"] == ["a"]


def test_threshold_precision_none_when_nothing_passes():
    m = threshold_metrics([("a", 0.30)], {"a"}, cutoff=0.45)
    assert m["recall"] == 0.0
    assert m["precision"] is None


def test_threshold_rejects_empty_relevant():
    with pytest.raises(ValueError):
        threshold_metrics([("a", 0.9)], set(), cutoff=0.45)


# ── no_answer_false_positive ──────────────────────────────────────────────────

def test_no_answer_fp_when_any_hit_clears_cutoff():
    assert no_answer_false_positive([("x", 0.30), ("y", 0.46)], cutoff=0.45) is True


def test_no_answer_clean_when_all_below_cutoff():
    assert no_answer_false_positive([("x", 0.44)], cutoff=0.45) is False


def test_no_answer_clean_with_no_hits():
    assert no_answer_false_positive([], cutoff=0.45) is False


# ── rrf_fuse ──────────────────────────────────────────────────────────────────

def test_rrf_single_list_preserves_order():
    assert rrf_fuse([["a", "b", "c"]]) == ["a", "b", "c"]


def test_rrf_doc_in_both_lists_wins():
    # y: 1/62 + 1/61  >  x: 1/61
    assert rrf_fuse([["x", "y"], ["y", "z"]])[0] == "y"


def test_rrf_ties_broken_by_id():
    assert rrf_fuse([["q"], ["p"]]) == ["p", "q"]


def test_rrf_empty_input():
    assert rrf_fuse([]) == []


# ── tokenize ──────────────────────────────────────────────────────────────────

def test_tokenize_keeps_claim_number_whole():
    assert tokenize("Claim 2026-AET-19032 denied") == ["claim", "2026-aet-19032", "denied"]


def test_tokenize_keeps_codes_and_drops_trailing_punctuation():
    assert tokenize("CO-4, M54.5.") == ["co-4", "m54.5"]


def test_tokenize_keeps_auth_number_whole():
    assert tokenize("PA-HUM-8813") == ["pa-hum-8813"]


def test_tokenize_splits_possessive():
    # Pinned, not ideal: "'s" becomes a stray "s" token. BM25 IDF makes it near-zero weight.
    assert tokenize("Jane Smith's visit") == ["jane", "smith", "s", "visit"]


# ── mean_ignoring_none ────────────────────────────────────────────────────────

def test_mean_skips_none():
    assert mean_ignoring_none([1.0, None, 0.0]) == 0.5


def test_mean_all_none_is_none():
    assert mean_ignoring_none([None, None]) is None


def test_mean_empty_is_none():
    assert mean_ignoring_none([]) is None
