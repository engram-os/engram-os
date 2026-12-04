"""Retrieval eval: scores Engram's memory search against hand-labelled fixtures.

Embeds with the real Ollama and searches an in-memory Qdrant wrapped in the
production EncryptedMemoryClient. Never touches the live second_brain collection.

    venv/bin/python -m evals.retrieval_eval [--configs A,B,C,D] [--cutoff 0.45] [--no-cache]

Configs:
    A  dense, as production does today
    B  dense with nomic task prefixes (search_document: / search_query:)
    C  BM25 over stored memory text
    D  reciprocal rank fusion of A and C
"""
import argparse
import hashlib
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet
from qdrant_client import QdrantClient
from qdrant_client.http import models
from rank_bm25 import BM25Okapi

from core.llm_client import OllamaEngine
from core.memory_client import EncryptedMemoryClient
from core.network_gateway import gateway
from evals.ranking import (
    mean_ignoring_none,
    mrr_at_k,
    no_answer_false_positive,
    recall_at_k,
    rrf_fuse,
    threshold_metrics,
    tokenize,
)
from sensors.doc_keys import build_embed_text, extract_document_keys

EVAL_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = EVAL_DIR / "fixtures"
CACHE_PATH = EVAL_DIR / ".cache" / "embeddings.json"
RESULTS_DIR = EVAL_DIR / "results"

# Must match the model hard-coded in OllamaEngine.embed (core/llm_client.py).
# It is part of the cache key; if production changes model, change it here.
EMBED_MODEL = "nomic-embed-text:latest"
VECTOR_SIZE = 768
COLLECTION = "eval_memories"
USER_ID = "eval-user"
TOP_K = 10  # production limit in api/chat.py
DOC_PREFIX, QUERY_PREFIX = "search_document: ", "search_query: "
ALL_CONFIGS = ("A", "B", "C", "D")
COSINE_CONFIGS = ("A", "B")  # only these have scores a cutoff means anything for


# ── Fixtures ──────────────────────────────────────────────────────────────────

def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def validate_fixtures(corpus: list[dict], queries: list[dict]) -> list[str]:
    errors = []
    by_id = {doc["id"]: doc for doc in corpus}
    if len(by_id) != len(corpus):
        errors.append("duplicate corpus ids")
    if len({q["id"] for q in queries}) != len(queries):
        errors.append("duplicate query ids")
    for doc in corpus:
        if doc["path"] not in ("ingest", "add_memory"):
            errors.append(f"{doc['id']}: unknown path {doc['path']!r}")
        elif doc["path"] == "ingest" and build_embed_text(extract_document_keys(doc["text"])) is None:
            errors.append(f"{doc['id']}: ingest doc yields no embed_text")
    for q in queries:
        if (q["category"] == "no_answer") == bool(q["relevant_ids"]):
            errors.append(f"{q['id']}: no_answer queries must have no relevant ids, all others need some")
        for rid in q["relevant_ids"]:
            doc = by_id.get(rid)
            if doc is None:
                errors.append(f"{q['id']}: unknown relevant id {rid}")
            elif q["matter_id"] and doc["matter_id"] != q["matter_id"]:
                errors.append(f"{q['id']}: {rid} is outside matter {q['matter_id']}, unreachable under the filter")
    return errors


def text_to_embed(doc: dict) -> str:
    """Mirror api/memory.py: /ingest embeds embed_text when present, /add-memory embeds the text."""
    if doc["path"] == "ingest":
        embed_text = build_embed_text(extract_document_keys(doc["text"]))
        return embed_text if embed_text is not None else doc["text"]
    return doc["text"]


# ── Embeddings ────────────────────────────────────────────────────────────────

class EmbeddingCache:
    """Embeds via Ollama, memoised on disk by sha256(model + exact text sent)."""

    def __init__(self, engine: OllamaEngine, path: Path, enabled: bool) -> None:
        self._engine = engine
        self._path = path
        self._enabled = enabled
        self._store: dict[str, list[float]] = (
            json.loads(path.read_text()) if enabled and path.exists() else {}
        )
        self._dirty = False

    def embed(self, text: str) -> list[float]:
        key = hashlib.sha256(f"{EMBED_MODEL}\n{text}".encode()).hexdigest()
        if key not in self._store:
            vector = self._engine.embed(text)
            # OllamaEngine.embed swallows every error and returns None. Scoring a
            # missing vector would look like bad recall, so stop the run instead.
            if not vector:
                raise RuntimeError(
                    f"Ollama returned no embedding. Is it running at {os.environ['OLLAMA_HOST']} "
                    f"with {EMBED_MODEL} pulled?"
                )
            self._store[key] = vector
            self._dirty = True
        return self._store[key]

    def save(self) -> None:
        if self._enabled and self._dirty:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(self._store))


# ── Retrieval ─────────────────────────────────────────────────────────────────

def build_dense_index(corpus: list[dict], cache: EmbeddingCache, doc_prefix: str) -> EncryptedMemoryClient:
    memory = EncryptedMemoryClient(QdrantClient(":memory:"), Fernet.generate_key())
    memory._qdrant.create_collection(
        COLLECTION,
        vectors_config=models.VectorParams(size=VECTOR_SIZE, distance=models.Distance.COSINE),
    )
    for doc in corpus:
        embed_text = text_to_embed(doc)
        memory.write(
            collection_name=COLLECTION,
            point_id=str(uuid.uuid5(uuid.NAMESPACE_URL, doc["id"])),
            vector=cache.embed(doc_prefix + embed_text),
            payload={  # same shape as api/memory.py, plus fixture_id to map hits back
                "memory": doc["text"],
                "embed_text": embed_text,
                "user_id": USER_ID,
                "matter_id": doc["matter_id"] or "",
                "type": doc["path"],
                "fixture_id": doc["id"],
            },
            classification="PUBLIC",  # search never filters on classification
        )
    return memory


def dense_search(memory: EncryptedMemoryClient, cache: EmbeddingCache, query: dict, query_prefix: str) -> list[tuple[str, float]]:
    must = [models.FieldCondition(key="user_id", match=models.MatchValue(value=USER_ID))]
    if query["matter_id"]:
        must.append(models.FieldCondition(key="matter_id", match=models.MatchValue(value=query["matter_id"])))
    result = memory.search(
        collection_name=COLLECTION,
        query_vector=cache.embed(query_prefix + query["query"]),
        query_filter=models.Filter(must=must),
        limit=TOP_K,
        score_threshold=-1.0,  # cosine floor: keep the full top-k, apply the cutoff afterwards
    )
    return [(point.payload["fixture_id"], point.score) for point in result.points]


def bm25_search(index: BM25Okapi, corpus: list[dict], query: dict) -> list[tuple[str, float]]:
    # Score against the whole corpus, then filter: IDF comes from the full
    # collection, as it would in production, not from the matter subset.
    scores = index.get_scores(tokenize(query["query"]))
    in_scope = [
        (doc["id"], float(score))
        for doc, score in zip(corpus, scores)
        if score > 0 and (not query["matter_id"] or doc["matter_id"] == query["matter_id"])
    ]
    # Zero-score docs share no terms with the query; padding top-k with them would
    # credit BM25 with chance hits.
    return sorted(in_scope, key=lambda hit: (-hit[1], hit[0]))[:TOP_K]


def run_retrieval(configs: set[str], corpus: list[dict], queries: list[dict], cache: EmbeddingCache) -> dict[str, dict]:
    hits: dict[str, dict] = {}
    if configs & {"A", "D"}:
        memory = build_dense_index(corpus, cache, doc_prefix="")
        hits["A"] = {q["id"]: dense_search(memory, cache, q, query_prefix="") for q in queries}
    if "B" in configs:
        memory = build_dense_index(corpus, cache, doc_prefix=DOC_PREFIX)
        hits["B"] = {q["id"]: dense_search(memory, cache, q, query_prefix=QUERY_PREFIX) for q in queries}
    if configs & {"C", "D"}:
        index = BM25Okapi([tokenize(doc["text"]) for doc in corpus])
        hits["C"] = {q["id"]: bm25_search(index, corpus, q) for q in queries}
    if "D" in configs:
        hits["D"] = {
            q["id"]: [
                (doc_id, None)
                for doc_id in rrf_fuse([
                    [doc_id for doc_id, _ in hits["A"][q["id"]]],
                    [doc_id for doc_id, _ in hits["C"][q["id"]]],
                ])[:TOP_K]
            ]
            for q in queries
        }
    return {name: hits[name] for name in ALL_CONFIGS if name in configs}


# ── Scoring ───────────────────────────────────────────────────────────────────

def score_query(query: dict, hits: list[tuple[str, float | None]], cutoff: float, has_cosine: bool) -> dict:
    relevant = set(query["relevant_ids"])
    ranked = [doc_id for doc_id, _ in hits]
    row = {"query_id": query["id"], "category": query["category"], "hits": hits}
    if relevant:
        row["recall@5"] = recall_at_k(ranked, relevant, k=5)
        row["recall@10"] = recall_at_k(ranked, relevant, k=10)
        row["mrr@10"] = mrr_at_k(ranked, relevant, k=10)
        if has_cosine:
            at_cutoff = threshold_metrics(hits, relevant, cutoff)
            row["recall@cutoff"] = at_cutoff["recall"]
            row["precision@cutoff"] = at_cutoff["precision"]
    elif has_cosine:
        row["no_answer_fp"] = no_answer_false_positive(hits, cutoff)
    return row


METRICS = ("recall@5", "recall@10", "mrr@10", "recall@cutoff", "precision@cutoff", "no_answer_fp")


def summarise(rows: list[dict]) -> dict:
    groups: dict[str, list[dict]] = {"ALL": rows}
    for row in rows:
        groups.setdefault(row["category"], []).append(row)
    return {
        group: {
            "n": len(group_rows),
            **{metric: mean_ignoring_none(row.get(metric) for row in group_rows) for metric in METRICS},
            "precision_n": sum(row.get("precision@cutoff") is not None for row in group_rows),
        }
        for group, group_rows in groups.items()
    }


# ── Reporting ─────────────────────────────────────────────────────────────────

def _fmt(value: float | None) -> str:
    return "  —  " if value is None else f"{value:5.2f}"


def print_table(summaries: dict[str, dict]) -> None:
    header = f"{'cfg':<4}{'category':<16}{'n':>3}  {'R@5':>5} {'R@10':>5} {'MRR':>5} {'R@cut':>5} {'P@cut':>5} {'FP':>5}"
    print(header)
    print("─" * len(header))
    for name, summary in summaries.items():
        for group, s in summary.items():
            print(
                f"{name:<4}{group:<16}{s['n']:>3}  {_fmt(s['recall@5'])} {_fmt(s['recall@10'])} "
                f"{_fmt(s['mrr@10'])} {_fmt(s['recall@cutoff'])} {_fmt(s['precision@cutoff'])} {_fmt(s['no_answer_fp'])}"
            )
        print()


def _bar_width(count: int, widest: int) -> int:
    # Never round a non-zero count down to an invisible bar.
    return max(1, round(60 * count / widest)) if count else 0


def print_score_histogram(name: str, queries: list[dict], hits: dict, cutoff: float) -> None:
    relevant_scores, other_scores = [], []
    for q in queries:
        relevant = set(q["relevant_ids"])
        for doc_id, score in hits[q["id"]]:
            (relevant_scores if doc_id in relevant else other_scores).append(score)
    print(f"Config {name}: top-{TOP_K} cosine scores, relevant (R) vs not (·), bar scaled to 60 chars")
    buckets = [
        (i * 0.05, (i + 1) * 0.05,
         sum(i * 0.05 <= s < (i + 1) * 0.05 for s in relevant_scores),
         sum(i * 0.05 <= s < (i + 1) * 0.05 for s in other_scores))
        for i in range(20)
    ]
    widest = max((r + o for _, _, r, o in buckets), default=0) or 1
    for low, high, r, o in buckets:
        if r or o:
            marker = " ◀ cutoff" if low <= cutoff < high else ""
            bar = "R" * _bar_width(r, widest) + "·" * _bar_width(o, widest)
            print(f"  {low:.2f}–{high:.2f} │ {bar:<60} {r:>3} R / {o:>3} ·{marker}")
    print()


def write_results(path: Path, args: argparse.Namespace, results: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "run_at": datetime.now(timezone.utc).isoformat(),
        "embed_model": EMBED_MODEL,
        "ollama_host": os.environ["OLLAMA_HOST"],
        "cutoff": args.cutoff,
        "top_k": TOP_K,
        "fixture_sha256": {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(FIXTURES_DIR.glob("*.jsonl"))
        },
        "configs": results,
    }, indent=2))


# ── Entry point ───────────────────────────────────────────────────────────────

def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--configs", default=",".join(ALL_CONFIGS))
    parser.add_argument("--cutoff", type=float, default=0.45)
    parser.add_argument("--no-cache", action="store_true", help="neither read nor write the embedding cache")
    args = parser.parse_args(argv)
    args.configs = {c.strip().upper() for c in args.configs.split(",") if c.strip()}
    unknown = args.configs - set(ALL_CONFIGS)
    if unknown:
        parser.error(f"unknown configs: {sorted(unknown)}")
    return args


def main(argv: list[str] | None = None, engine: OllamaEngine | None = None) -> int:
    args = parse_args(argv)
    if "OLLAMA_HOST" not in os.environ:
        # The gateway's default (host.docker.internal) only resolves inside Docker.
        os.environ["OLLAMA_HOST"] = "http://localhost:11434"
        print("OLLAMA_HOST unset, using http://localhost:11434")

    corpus = load_jsonl(FIXTURES_DIR / "corpus.jsonl")
    queries = load_jsonl(FIXTURES_DIR / "queries.jsonl")
    errors = validate_fixtures(corpus, queries)
    if errors:
        print("Fixture validation failed:", *errors, sep="\n  ", file=sys.stderr)
        return 1

    # default_model is the chat model; unused here, the eval only embeds.
    engine = engine or OllamaEngine(gateway, default_model=os.getenv("OLLAMA_MODEL", "llama3.1:latest"))
    cache = EmbeddingCache(engine, CACHE_PATH, enabled=not args.no_cache)
    try:
        cache.embed("preflight")
        all_hits = run_retrieval(args.configs, corpus, queries, cache)
    except RuntimeError as e:
        print(f"Aborted: {e}", file=sys.stderr)
        return 3  # 1 = fixture validation, 2 = argparse usage error
    finally:
        cache.save()  # keep whatever was embedded, even on abort

    results, summaries = {}, {}
    for name, hits in all_hits.items():
        rows = [score_query(q, hits[q["id"]], args.cutoff, has_cosine=name in COSINE_CONFIGS) for q in queries]
        summaries[name] = summarise(rows)
        results[name] = {"summary": summaries[name], "queries": rows}

    print(f"\n{len(corpus)} memories, {len(queries)} queries, cutoff {args.cutoff}\n")
    print_table(summaries)
    for name in COSINE_CONFIGS:
        if name in all_hits:
            print_score_histogram(name, queries, all_hits[name], args.cutoff)

    out = RESULTS_DIR / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    write_results(out, args, results)
    print(f"Per-query results: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
