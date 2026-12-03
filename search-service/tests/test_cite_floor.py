"""Floor sweeps must mirror evaluation/lib/metrics.ts exactly: 1-based ranks,
one count per document, positives only, denominator excludes corpus gaps."""
import pytest

from scripts.cite_floor import (
    average_precision, band_precision, case_table, map_at_floor, recall_at_floor,
)


def _case(cid, expected, docs, missing=()):
    return {"id": cid, "expected": list(expected),
            "missing_from_corpus": list(missing),
            "docs": [{"doc_id": d, "raw_score": s, "relevant": d in expected}
                     for d, s in docs]}


def test_average_precision_matches_the_harness_metric():
    # metrics.ts: sum(found.size / (i+1)) / expected.length, 1-based index
    assert average_precision(["a", "b"], ["a", "x", "b"]) == pytest.approx((1 / 1 + 2 / 3) / 2)


def test_duplicate_doc_ids_count_once_at_their_best_rank():
    assert average_precision(["a"], ["x", "a", "a"]) == pytest.approx(1 / 2)


def test_lowering_the_floor_recovers_a_tail_document():
    case = _case("c", ["a", "b"], [("a", 0.9), ("x", 0.5), ("b", 0.3)])
    assert map_at_floor([case], 0.4, 25) == pytest.approx(0.5)
    assert map_at_floor([case], 0.09, 25) == pytest.approx((1 + 2 / 3) / 2)


def test_cap_truncates_before_scoring():
    docs = [(f"d{i}", 0.9 - i / 100) for i in range(30)]
    case = _case("c", ["d25"], docs)
    assert map_at_floor([case], 0.0, 25) == pytest.approx(0.0)


def test_negative_cases_are_not_in_the_mean():
    pos = _case("p", ["a"], [("a", 0.9)])
    neg = _case("n", [], [("x", 0.9), ("y", 0.8)])
    assert map_at_floor([pos, neg], 0.09, 25) == pytest.approx(1.0)
    assert recall_at_floor([pos, neg], 0.09, 25) == pytest.approx(1.0)


def test_missing_from_corpus_leaves_the_denominator():
    case = _case("c", ["a", "gone"], [("a", 0.9)], missing=["gone"])
    assert map_at_floor([case], 0.09, 25) == pytest.approx(1.0)
    assert recall_at_floor([case], 0.09, 25) == pytest.approx(1.0)


def test_null_score_is_below_every_floor_and_not_fatal():
    case = _case("c", ["a"], [("a", 0.9), ("x", None)])
    assert map_at_floor([case], 0.0, 25) == pytest.approx(1.0)
    assert case_table([case], 0.0, 25)[0]["n_docs"] == 1


def test_case_table_shows_the_shortened_list_and_the_cut_documents():
    case = _case("c", ["a", "b"], [("a", 0.9), ("x", 0.05), ("b", 0.03)])
    row = case_table([case], 0.09, 25)[0]
    assert row == {"id": "c", "n_docs": 1, "relevant_retrieved": 1,
                   "relevant_attainable": 2, "relevant_cut": 1}


def test_band_precision():
    rows = [{"raw_score": 0.03, "relevant": False},
            {"raw_score": 0.07, "relevant": False},
            {"raw_score": 0.12, "relevant": True}]
    got = {r["lo"]: r for r in band_precision(rows)}
    assert got[0.0]["n"] == 1 and got[0.0]["p"] == 0.0
    assert got[0.1]["n"] == 1 and got[0.1]["p"] == 1.0


def test_band_precision_ignores_null_scores():
    # A null score is below every floor everywhere — it must not be counted as
    # an irrelevant member of the lowest band, which the floor rule reads.
    rows = [{"raw_score": None, "relevant": True},
            {"raw_score": 0.03, "relevant": False}]
    got = {r["lo"]: r for r in band_precision(rows)}
    assert got[0.0]["n"] == 1


def test_case_table_counts_duplicate_doc_ids_as_separate_list_rows():
    # n_docs is a list length, not a set size: the service can return a doc
    # twice (translation merge), and the per-case table must not undercount it.
    case = {"id": "c", "expected": ["a"], "missing_from_corpus": [],
            "docs": [{"doc_id": "a", "raw_score": 0.9, "relevant": True},
                     {"doc_id": "a", "raw_score": 0.8, "relevant": True},
                     {"doc_id": "x", "raw_score": 0.1, "relevant": False}]}
    row = case_table([case], 0.05, 25)[0]
    assert row["n_docs"] == 3
