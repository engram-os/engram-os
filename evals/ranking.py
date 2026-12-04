"""Pure ranking and scoring helpers for the retrieval eval.

No I/O, and no qdrant_client/ollama imports, so tests/conftest.py stubs never
apply and these functions are tested against real logic.
"""
import re
from collections.abc import Iterable, Sequence

# Alphanumeric runs, allowing internal '-' or '.' between alphanumerics, so
# 2026-AET-19032, CO-4 and M54.5 survive as single tokens.
_TOKEN = re.compile(r"[a-z0-9]+(?:[-.][a-z0-9]+)*")


def tokenize(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def _require_relevant(relevant: set[str]) -> None:
    if not relevant:
        raise ValueError(
            "relevant is empty: score no_answer queries with no_answer_false_positive"
        )


def _require_k(k: int) -> None:
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")


def recall_at_k(ranked: Sequence[str], relevant: set[str], k: int) -> float:
    _require_relevant(relevant)
    _require_k(k)
    return len(relevant & set(ranked[:k])) / len(relevant)


def mrr_at_k(ranked: Sequence[str], relevant: set[str], k: int) -> float:
    _require_relevant(relevant)
    _require_k(k)
    for rank, doc_id in enumerate(ranked[:k], start=1):
        if doc_id in relevant:
            return 1 / rank
    return 0.0


def threshold_metrics(
    hits: Sequence[tuple[str, float]], relevant: set[str], cutoff: float
) -> dict:
    """Metrics over what production would actually pass to the LLM."""
    _require_relevant(relevant)
    passed = [doc_id for doc_id, score in hits if score >= cutoff]
    found = relevant.intersection(passed)
    return {
        "passed": passed,
        "recall": len(found) / len(relevant),
        # None, not 0.0: "the cutoff blocked everything" is a different failure
        # from "everything it let through was wrong".
        "precision": len(found) / len(passed) if passed else None,
    }


def no_answer_false_positive(hits: Sequence[tuple[str, float]], cutoff: float) -> bool:
    return any(score >= cutoff for _, score in hits)


def rrf_fuse(rankings: Iterable[Sequence[str]], k: int = 60) -> list[str]:
    """Reciprocal rank fusion. Ties break by id so runs are reproducible."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, doc_id in enumerate(ranking, start=1):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1 / (k + rank)
    return sorted(scores, key=lambda doc_id: (-scores[doc_id], doc_id))


def mean_ignoring_none(values: Iterable[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return sum(present) / len(present) if present else None
