"""The capture must be able to reproduce the harness's measurement: the
product preset, the bare question, and expansion off only on the decision arm.
Every one of these was a silent-divergence bug at some point."""
from scripts import capture_cite_scores as cap


class Resp:
    def __init__(self, docs):
        self._docs = docs
    def raise_for_status(self):
        pass
    def json(self):
        return {"docs": self._docs}


def _install(monkeypatch, docs=None):
    sent = []
    monkeypatch.setattr(cap.requests, "post",
                        lambda url, json=None, timeout=None: sent.append(json) or Resp(docs or []))
    return sent


def test_request_body_is_the_product_preset(monkeypatch):
    sent = _install(monkeypatch)
    cap.query("q", expansion=True)
    body = sent[0]
    assert {k: body[k] for k in cap.PRODUCT_PARAMS} == cap.PRODUCT_PARAMS
    assert body["mode"] == "cite" and body["rerank"] is True
    assert body["similarity_threshold"] == 0.0 and body["include_metadata"] is True


def test_decision_arm_sends_expansion_false_and_informational_omits_it(monkeypatch):
    sent = _install(monkeypatch)
    cap.query("q", expansion=False)
    cap.query("q", expansion=True)
    assert sent[0]["expansion"] is False
    assert "expansion" not in sent[1]


def test_evalset_query_is_the_bare_question():
    tc = {"question": "What has WRI published?", "task_description": ""}
    assert cap.case_query(tc, legacy=False) == "What has WRI published?"


def test_golden_query_keeps_its_task_suffix():
    tc = {"question": "Q", "task_description": "find sources"}
    assert cap.case_query(tc, legacy=True) == "Q\n\nTask: find sources"


def test_evalset_relevance_uses_expected_external_ids(monkeypatch):
    _install(monkeypatch, docs=[{"doc_id": "hit", "metadata": {"raw_score": 0.5}},
                                {"doc_id": "miss", "metadata": {"raw_score": 0.1}}])
    tc = {"id": "c1", "question": "q", "expected_external_ids": ["hit"]}
    case = cap.capture_case(tc, expansion=False, corpus={"hit", "miss"})
    assert case["expected"] == ["hit"] and case["missing_from_corpus"] == []
    assert [d["relevant"] for d in case["docs"]] == [True, False]
    assert [d["raw_score"] for d in case["docs"]] == [0.5, 0.1]


def test_negative_case_with_no_expected_ids_yields_an_empty_expected_list(monkeypatch):
    # d8/d9/d10 in cite_02 are negative cases: an empty list is legitimate and
    # must not fall through to a retrieval_ground_truth key that is not there.
    _install(monkeypatch, docs=[{"doc_id": "x", "metadata": {"raw_score": 0.5}}])
    tc = {"id": "n1", "question": "q", "expected_external_ids": []}
    case = cap.capture_case(tc, expansion=False, corpus={"x"})
    assert case["expected"] == [] and case["missing_from_corpus"] == []
    assert [d["relevant"] for d in case["docs"]] == [False]



def test_empty_top_level_expected_ids_wins_over_nested_ground_truth(monkeypatch):
    # run-evalset.ts uses ?? on expected_external_ids: an empty top-level list
    # means negative, and a populated nested list must not resurrect it.
    _install(monkeypatch, docs=[])
    tc = {"id": "n2", "question": "q", "expected_external_ids": [],
          "retrieval_ground_truth": {"expected_external_ids": ["hit"]}}
    case = cap.capture_case(tc, expansion=False, corpus={"hit"})
    assert case["expected"] == []


def test_null_top_level_expected_ids_falls_through_like_double_question(monkeypatch):
    # run-evalset.ts uses ?? : null means "missing", [] means "negative".
    _install(monkeypatch, docs=[])
    tc = {"id": "n3", "question": "q", "expected_external_ids": None,
          "retrieval_ground_truth": {"expected_external_ids": ["hit"]}}
    case = cap.capture_case(tc, expansion=False, corpus={"hit"})
    assert case["expected"] == ["hit"]
