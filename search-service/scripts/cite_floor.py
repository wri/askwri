"""Offline floor sweeps for cite retrieval.

The relevance floor only removes a suffix of the score-ranked response, so a
single capture taken with the floor zeroed determines the metric at every
candidate floor. These helpers are that arithmetic. `evaluation/lib/metrics.ts`
is the reference implementation, not something to re-derive: rank positions are
1-based, a document counts once at its best rank, the mean is over positive
cases only, and an expected document that is absent from the corpus leaves the
denominator.

Capture case shape (scripts/capture_cite_scores.py):

    {"id": str, "expected": [str], "missing_from_corpus": [str],
     "docs": [{"doc_id": str, "raw_score": float | None, "relevant": bool}]}

`docs` is in response order (best first) and `raw_score` is the reranker's
pre-normalisation score.
"""
from __future__ import annotations

# The 2026-07-23 band table's boundaries: 0.05 steps to 0.20, then wide bands.
BANDS = ((0.0, 0.05), (0.05, 0.10), (0.10, 0.20), (0.20, 0.30), (0.30, 0.40),
         (0.40, 0.50), (0.50, 0.60), (0.60, 0.70), (0.70, 1.01))


def average_precision(expected: list[str], retrieved: list[str]) -> float:
    """evaluation/lib/metrics.ts: sum(found.size / (i + 1)) / expected.length."""
    if not expected:
        return 0.0
    expected_set = set(expected)
    found: set[str] = set()
    total = 0.0
    for i, doc_id in enumerate(retrieved, start=1):
        if doc_id in expected_set and doc_id not in found:
            found.add(doc_id)
            total += len(found) / i
    return total / len(expected)


def _retrieved(case: dict, floor: float, k: int) -> list[str]:
    """The response a user would get at this floor, capped like the product.
    A null score is below every floor, including 0.0: it is not a result the
    pipeline can produce, so it must never enter a metric."""
    return [d["doc_id"] for d in case["docs"]
            if d.get("raw_score") is not None and d["raw_score"] >= floor][:k]


def _attainable(case: dict) -> list[str]:
    missing = set(case.get("missing_from_corpus") or [])
    return [e for e in case["expected"] if e not in missing]


def map_at_floor(cases: list[dict], floor: float, k: int = 25) -> float:
    """Mean average precision over positive cases (negatives have no expected docs)."""
    scores = [average_precision(_attainable(c), _retrieved(c, floor, k))
              for c in cases if _attainable(c)]
    return sum(scores) / len(scores) if scores else 0.0


def recall_at_floor(cases: list[dict], floor: float, k: int = 25) -> float:
    """Mean attained recall over positive cases."""
    values = []
    for c in cases:
        attainable = _attainable(c)
        if not attainable:
            continue
        hit = set(_retrieved(c, floor, k)) & set(attainable)
        values.append(len(hit) / len(attainable))
    return sum(values) / len(values) if values else 0.0


def case_table(cases: list[dict], floor: float, k: int = 25) -> list[dict]:
    """Per-case list length and what this floor cuts — the shortened lists are
    where a floor can cost MAP, so they must be visible, not averaged away."""
    rows = []
    for c in cases:
        attainable = set(_attainable(c))
        unfloored = set(_retrieved(c, 0.0, k))
        kept_list = _retrieved(c, floor, k)
        kept = set(kept_list)
        rows.append({"id": c.get("id"), "n_docs": len(kept_list),
                     "relevant_retrieved": len(kept & attainable),
                     "relevant_attainable": len(attainable),
                     "relevant_cut": len((unfloored & attainable) - kept)})
    return rows


def band_precision(rows: list[dict], bands: tuple = BANDS) -> list[dict]:
    """Relevance rate per score band: the input to the floor rule."""
    out = []
    for lo, hi in bands:
        in_band = [r for r in rows if r.get("raw_score") is not None
                   and lo <= r["raw_score"] < hi]
        relevant = sum(1 for r in in_band if r["relevant"])
        out.append({"lo": lo, "hi": hi, "n": len(in_band),
                    "p": (relevant / len(in_band)) if in_band else None})
    return out
