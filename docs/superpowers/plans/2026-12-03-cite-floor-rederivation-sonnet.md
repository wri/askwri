# Cite logit floor re-derivation on the Sonnet corpus — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Measure the shipped cite floor (0.09) against the Sonnet-parsed corpus at the product's own retrieval settings, then set the floor the pre-registered rule supports — or keep 0.09 with the measurement on record — shipping exactly one config number plus the evidence.

**Architecture:** A local search-service runs against the qa RDS with `CITE_LOGIT_FLOOR=0` and captures raw per-document rerank scores in response order for four query sets on two retrieval arms. Because the floor only filters a score-ranked suffix, the whole MAP/P/R/F1-vs-floor curve is computed offline from one capture, and the chosen floor is applied as a constant. Two committed numbers (the no-facet gate's cite_02 67.4 and cite_01 43.1 at 0.09 on this corpus) are the fidelity anchor: if the capture does not reproduce them, the decision stops.

**Tech Stack:** Python 3.12-targeted `search-service` (venv ships 3.14 locally), pydantic-settings, FastAPI service, psycopg, requests, pytest; Next.js/TypeScript eval harness read-only as the metric reference.

**Spec:** `docs/superpowers/specs/2026-12-03-cite-floor-rederivation-sonnet-design.md`

**Outcome (2026-12-03):** the pre-registered rule kept 0.09 (rule 1's precondition
lapsed; every candidate below 0.07 failed the precision guard). The owner then asked
for 0.05 on recall grounds; the branch proposes it as an explicit override of that
guard, not its output, and merging is the owner's decision. The measured evidence,
the override, the rollback and the follow-up are in
`docs/research/2026-12-03-cite-floor-rederivation-sonnet.md`.

## Global Constraints

- **Decision arm is `expansion: false`** (production's arm, deterministic, the only gated arm). The expansion-on arm is captured and reported as informational only; it is never a pass/fail check.
- Capture request params are the product's `CITE_PRESET` exactly: `vector_top_k=500`, `bm25_top_k=500`, `rerank_top_n=500`, `fusion_top_k=500`, `dense_weight=0.5`, `sparse_weight=0.5`, `similarity_threshold=0.0`, `include_metadata=true`, `rerank=true`, `max_results=100` (inert above the pool ceiling). `rerank_candidates` stays at the product's 100 — do not raise it.
- MAP/average-precision semantics mirror `evaluation/lib/metrics.ts` exactly: rank positions 1-based, no double counting, mean over **positive cases only**, `k=25`, denominator = expected documents minus `missing_from_corpus`.
- Fidelity anchor at floor 0.09 on the decision arm: `cite_02` MAP **67.4** and `cite_01` MAP **43.1**, tolerance ±1pp. A miss stops the decision.
- Only `cite_logit_floor` may change. `cite_strong_threshold` / `cite_partial_threshold`, retrieval, fusion, rerank and answer-mode code are untouched.
- No test asserts a specific floor value. `tests/test_bedrock_rerank.py:59-62` pins the ordering and the 0.02-0.15 sanity range; the derived value must satisfy it.
- Python commands run from `search-service/` with the main checkout's venv:
  `PY=/Users/davidgutelius/dev/askwrimvp/search-service/venv/bin/python`.
- DB access only through `./scripts/with-remote-env.sh qa …` (from the repo root). Never hardcode host/credentials.

## Review Focus

Inputs/failure modes the spec implies where a silent mistake changes the headline:

1. **A negative case (`expected_external_ids: []`) entering the MAP mean.** The harness's `overall_map` is over positives only; including the 3 negatives moves cite_02's MAP. → Task 1 test.
2. **An expected document absent from the corpus counted in the denominator.** The harness excludes `missing_from_corpus`; counting it makes the floor look worse than it is. → Task 1 test.
3. **A `null`/absent `raw_score` crashing or being treated as relevant.** Must be treated as below every floor and never crash. → Task 1 test.
4. **A list shortened by the floor going unreported.** The whole hypothesis lives in lists shorter than 25, so per-case list length and cut relevant docs must be visible. → Task 1 test.
5. **Duplicate `doc_id`s in one response** (translation-merge path can repeat a document): AP must count a document once, at its best rank. → Task 1 test.

## Task 1: The floor-sweep helpers

**Files:**
- Create: `search-service/scripts/cite_floor.py`
- Test: `search-service/tests/test_cite_floor.py`

**Interfaces:**
- Consumes: nothing.
- Produces:
  - `average_precision(expected: list[str], retrieved: list[str]) -> float`
  - `map_at_floor(cases: list[dict], floor: float, k: int = 25) -> float`
  - `recall_at_floor(cases: list[dict], floor: float, k: int = 25) -> float`
  - `case_table(cases: list[dict], floor: float, k: int = 25) -> list[dict]` — rows `{"id", "n_docs", "relevant_retrieved", "relevant_attainable", "relevant_cut"}`
  - `band_precision(rows: list[dict], bands: tuple[tuple[float, float], ...] = BANDS) -> list[dict]` — rows `{"lo", "hi", "n", "p"}`
  - `BANDS: tuple[tuple[float, float], ...]`

**Case dict shape** (produced by Task 2, consumed by Tasks 4-6):
```python
{"id": str,
 "expected": [str, ...],                 # expected external ids, in fixture order
 "missing_from_corpus": [str, ...],      # expected ids not in the searchable corpus
 "docs": [{"doc_id": str, "raw_score": float | None, "relevant": bool}, ...]}
```
`docs` is in response order (best first). `raw_score` is the reranker's pre-normalisation score.

- [ ] **Step 1: Write the failing tests**

```python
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
```

- [ ] **Step 2: Run them to see them fail**

Run: `cd search-service && $PY -m pytest tests/test_cite_floor.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'scripts.cite_floor'`.

- [ ] **Step 3: Implement `scripts/cite_floor.py`**

Header docstring: these functions exist because the floor only removes a score-ranked suffix, so one floor-0 capture determines every candidate floor's metric; `evaluation/lib/metrics.ts` is the reference, not a redefinition.

`average_precision` body (the one algorithm the tests do not determine line by line — mirror the TypeScript):
```python
def average_precision(expected, retrieved):
    if not expected:
        return 0.0
    expected_set = set(expected)
    found = set()
    total = 0.0
    for i, doc_id in enumerate(retrieved, start=1):
        if doc_id in expected_set and doc_id not in found:
            found.add(doc_id)
            total += len(found) / i
    return total / len(expected)
```

`_retrieved(case, floor, k)`: `[d["doc_id"] for d in case["docs"] if d.get("raw_score") is not None and d["raw_score"] >= floor][:k]` — a null score is below every floor, including 0.0.
`_attainable(case)`: `[e for e in case["expected"] if e not in set(case["missing_from_corpus"])]`.
`map_at_floor` / `recall_at_floor`: mean over cases whose `_attainable(case)` is non-empty; `0.0` for an empty mean.
`relevant_cut` in `case_table`: attainable docs present in `_retrieved(case, 0.0, k)` but absent from `_retrieved(case, floor, k)`.
`BANDS`: `(0.0, 0.05), (0.05, 0.10), (0.10, 0.20), (0.20, 0.30), (0.30, 0.40), (0.40, 0.50), (0.50, 0.60), (0.60, 0.70), (0.70, 1.01)` — the 2026-07-23 table's bands.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd search-service && $PY -m pytest tests/test_cite_floor.py -v`
Expected: PASS (9 tests).

- [ ] **Step 5: Commit**

```bash
git add search-service/scripts/cite_floor.py search-service/tests/test_cite_floor.py
git commit -m "feat(eval): offline floor-sweep helpers for cite retrieval"
```

## Task 2: Capture both arms, the product params, and `--evalset`

**Files:**
- Modify: `search-service/scripts/capture_cite_scores.py`
- Test: `search-service/tests/test_capture_cite_scores.py`

**Interfaces:**
- Consumes: nothing from Task 1.
- Produces: `PRODUCT_PARAMS: dict`, `query(text: str, *, expansion: bool = True, base: str = BASE) -> list[dict]`, `case_query(tc: dict, *, legacy: bool) -> str`, `capture_case(tc: dict, *, expansion: bool, corpus: set[str]) -> dict` (a Task 1 case dict plus `"query"` and `"language"`), `capture_evalset(path: str, *, expansion: bool) -> dict[str, list[dict]]`, and a capture JSON:
```python
{"captured_at": str, "base": str, "params": dict, "corpus": {"searchable": int},
 "decision":       {"golden": [case...], "smoke": [case...], "evalsets": {name: [case...]}},
 "informational":  {"evalsets": {name: [case...]}}}
```
`evalsets` keys are the fixture's file name without `.json` (e.g. `evalset_cite_02`).

- [ ] **Step 1: Write the failing tests**

```python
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
```

- [ ] **Step 2: Run them to see them fail**

Run: `cd search-service && $PY -m pytest tests/test_capture_cite_scores.py -v`
Expected: FAIL — `PRODUCT_PARAMS` missing / `case_query` missing (and the module must be importable: move the `OUT = Path(sys.argv[1])` line inside `main`).

- [ ] **Step 3: Implement the capture changes**

- `PRODUCT_PARAMS = {"max_results": 100, "vector_top_k": 500, "bm25_top_k": 500,
  "rerank_top_n": 500, "fusion_top_k": 500, "dense_weight": 0.5, "sparse_weight": 0.5}`.
- `query(text, *, expansion=True, base=BASE)`: POST `{query: text, mode: "cite",
  similarity_threshold: 0.0, include_metadata: True, rerank: True, **PRODUCT_PARAMS}`
  plus `expansion: False` only when `expansion` is False.
- `case_query(tc, *, legacy)`: legacy joins `question` + `"\n\nTask: " + task_description`;
  non-legacy returns `tc["question"]` alone.
- Update the module docstring: it currently describes the wide 800-lane probe and the
  2026-07-22 use; state the product params, the two arms, the `--evalset` mode and the
  `with-remote-env.sh` requirement for corpus ids.
- `capture_case(tc, *, expansion, corpus)`: one query, then the Task 1 case dict with
  `expected = tc.get("expected_external_ids", [])`,
  `missing_from_corpus = [e for e in expected if e not in corpus]`,
  docs in response order as `{"doc_id": d["doc_id"], "raw_score": d["metadata"].get("raw_score"), "relevant": doc_id in expected}`,
  plus `"query"` and `"language"`.
- `load_corpus()`: `psycopg.connect(os.environ["DATABASE_URL"], sslmode="require")`,
  `SELECT external_id FROM documents WHERE status = 'searchable'`; when `DATABASE_URL` is
  unset, `raise SystemExit("DATABASE_URL not set — invoke via scripts/with-remote-env.sh qa <cmd>")`.
- `capture_evalset(path, *, expansion)`: JSON fixture → `capture_case` per `test_cases`,
  key = `Path(path).stem`.
- `main(argv)`: flags `--evalset PATH` (repeatable, required), `--out PATH` (default
  `evaluation/results/cite-score-capture.json`). Golden and smoke run on the decision arm
  only; evalsets run on both arms. Keep the existing print-per-case lines and add the
  arm name.
- Keep the existing golden/smoke builders' query construction on `case_query(tc, legacy=True)`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd search-service && $PY -m pytest tests/test_capture_cite_scores.py -v`
Expected: PASS (5 tests). Also run `$PY -m pytest tests/ -q -k "cite or bedrock_rerank"` — no regressions.

- [ ] **Step 5: Commit**

```bash
git add search-service/scripts/capture_cite_scores.py search-service/tests/test_capture_cite_scores.py
git commit -m "feat(eval): capture cite scores at product params, both arms, for gen-2 evalsets"
```

## Task 3: Run the capture and prove it against the committed gate numbers

**Files:**
- Create (gitignored artifact): `evaluation/results/cite-floor-sonnet-2026-12-03.json`

**Interfaces:**
- Consumes: Task 2's CLI.
- Produces: the artifact every later task reads.

- [ ] **Step 1: Start the local service against the qa RDS with the floor zeroed**

From the repo root (worktree):
```bash
./scripts/with-remote-env.sh qa bash -c '
  cd search-service &&
  CITE_LOGIT_FLOOR=0 \
  QUERY_UNDERSTANDING_ENABLED=true QUERY_EXPANSION_LANES_ENABLED=true \
  QUERY_UNDERSTANDING_LLM_ENABLED=true DEEP_RESCUE_MAX=10 \
  EXPANSION_FACETS='"'"'["topic","geography"]'"'"' \
  nohup ./venv/bin/python -m app.main > /tmp/cite-floor-service.log 2>&1 &'
```
Wait for boot, then `curl -s http://127.0.0.1:8000/health` → JSON with `"status": "healthy"` or `"ok": true`. Boot reads Postgres only; it does not load the corpus into memory (`RETRIEVAL_BACKEND=postgres`, `KEYWORD_BACKEND=sparse`).

Expected: healthy within ~60 s. If it fails, read `/tmp/cite-floor-service.log` and stop.

- [ ] **Step 2: Capture**

```bash
cd search-service && ./venv/bin/python -m scripts.capture_cite_scores \
  --evalset ../evaluation/evalsets/evalset_cite_01.json \
  --evalset ../evaluation/evalsets/evalset_cite_02.json \
  --out ../evaluation/results/cite-floor-sonnet-2026-12-03.json
```
Expected: one line per case per arm; 11 + 16 + 11 + 16 = 54 decision-arm queries and 27 informational-arm queries. Rerank spend well under $2.

- [ ] **Step 3: Check the fidelity anchor (the gate on this task)**

```bash
cd search-service && ./venv/bin/python - <<'PY'
import json
from scripts.cite_floor import map_at_floor
cap = json.load(open("../evaluation/results/cite-floor-sonnet-2026-12-03.json"))
for arm in ("decision", "informational"):
    for name, cases in cap[arm]["evalsets"].items():
        print(arm, name, "MAP@0.09 =", round(100 * map_at_floor(cases, 0.09), 1))
PY
```
Expected: `decision evalset_cite_02 … 67.4` and `decision evalset_cite_01 … 43.1`, each
within ±1pp. **If either misses: STOP.** Report the number and the hypothesis for the gap;
do not pick a floor. The informational rows (cite_02 74.3 expected) are printed for the
record only — a miss there is noted, not blocking, because that arm is under active work.

- [ ] **Step 4: Stop the service and commit nothing (the artifact is gitignored)**

```bash
pkill -f "python -m app.main" || true
```

## Task 4: The sweep and the tables

**Files:**
- Modify: `search-service/scripts/analyze_cite_scores.py`

**Interfaces:**
- Consumes: Task 1 helpers, Task 3 artifact.
- Produces: printed tables (copied into Task 7's note): per-arm evalset MAP vs floor; per-case list lengths; golden P/R/F1 at k=25; band precision; smoke targets.

- [ ] **Step 1: Add the evalset section and the k=25 golden sweep**

At the top of the module, `from scripts.cite_floor import BANDS, band_precision, case_table, map_at_floor, recall_at_floor` and constants `K = 25`, `SHIPPED = 0.09`, `FLOORS = (0.0, 0.04, 0.05, 0.06, 0.07, 0.08, 0.09, 0.10, 0.12, 0.15, 0.20)`.
Add **`floor_sweep(cases)`** (do not reuse the name `sweep` — the module already has a golden `sweep(floors)`); it walks `FLOORS` and prints `floor | MAP | recall | median list length` via the helpers. Print it for `cap["decision"]["evalsets"]` (labelled "DECISION ARM — the constant is chosen here") and `cap["informational"]["evalsets"]` (labelled "INFORMATIONAL — expansion-on arm, not a gate"). Print `case_table(cases, SHIPPED, K)` for cite_02 decision arm (id, n_docs, relevant_retrieved/attainable, relevant_cut). Add an optional `k` parameter to the existing golden `sweep()` and print both uncapped and k=25.
The existing inline band block is replaced by the Task 1 helper over the golden rows (`cap["decision"]["golden"]`).

- [ ] **Step 2: Run it on the artifact**

```bash
cd search-service && ./venv/bin/python -m scripts.analyze_cite_scores \
  ../evaluation/results/cite-floor-sonnet-2026-12-03.json | tee /tmp/cite-floor-analysis.txt
```
Expected: all sections print; the decision-arm cite_02 row at 0.09 reads 67.4 and the informational arm 74.3 (±1pp); band precision table has the 2026-07-23 bands with the Sonnet corpus's counts.

- [ ] **Step 3: Commit**

```bash
git add search-service/scripts/analyze_cite_scores.py
git commit -m "feat(eval): floor sweep for gen-2 evalsets at product k=25"
```

## Task 5: Apply the pre-registered rule and set the constant

**Files:**
- Modify: `search-service/app/config.py:302-316`

**Interfaces:**
- Consumes: Task 4's tables.
- Produces: the shipped value `F`, saved for Tasks 6-7.

- [ ] **Step 1: Apply the rule to the decision arm**

Write the short justification in three lines before editing anything: (a) the top of the contiguous bands whose precision is under ~5%; (b) does macro precision at `F` stay within 2pt of the value at 0.09 while recall does not fall; (c) are all 16 smoke targets present with rank-1 preserved where it was rank-1. If rule (a) lands within ±0.01 of 0.09, or the guards fail at every candidate, `F = 0.09` and the finding is "the floor does not explain the drop".

- [ ] **Step 2: Set the value and the dated comment**

Replace `cite_logit_floor: float = 0.09` if `F` differs, and extend the block comment
**either way**: derived 2026-12-03 on the Sonnet-parsed qa corpus at the product config,
**on the flags-off arm** (the deterministic arm production serves and the gate measures),
with the measured band table's boundary; `cite_02` MAP at the old vs new floor on both
arms. One sentence: the expansion-on arm is not covered by this derivation and needs its
own when that work ships. When `F == 0.09` the comment records the decision to keep it,
so the commit still carries the evidence.

- [ ] **Step 3: Verify the invariant test still holds**

Run: `cd search-service && $PY -m pytest tests/test_bedrock_rerank.py -v`
Expected: PASS (`0.02 <= cite_logit_floor <= 0.15`, ordering intact).

- [ ] **Step 4: Commit**

```bash
git add search-service/app/config.py
git commit -m "fix(cite): re-derive the logit floor on the Sonnet corpus (#559)"
```

## Task 6: Refresh the no-facet gate baseline

**Files:**
- Modify: `evaluation/baselines/no-facet-gate.json`

**Interfaces:**
- Consumes: Task 3 artifact at Task 5's `F`; Task 1's `map_at_floor`, `recall_at_floor`.
- Produces: gate baseline values that a post-deploy run must reproduce.

- [ ] **Step 1: Print the predicted decision-arm numbers at `F`**

```bash
cd search-service && ./venv/bin/python - <<'PY'
import json
from app.config import get_settings
from scripts.cite_floor import map_at_floor, recall_at_floor
F = get_settings().cite_logit_floor
cap = json.load(open("../evaluation/results/cite-floor-sonnet-2026-12-03.json"))
for name, cases in cap["decision"]["evalsets"].items():
    print(name, round(100 * map_at_floor(cases, F), 1), round(100 * recall_at_floor(cases, F), 1))
PY
```

- [ ] **Step 2: Update the two sets**

Set `map` / `attainable_recall` for `evalset_cite_01.json` and `evalset_cite_02.json` to those numbers (one decimal, same unit as the file). Keep `tolerance_pp: 1`, `corpus_size: 279`, and the evalset versions. Extend the `note` with one dated sentence: the floor moved to `F`, derived on this corpus; the cite_02 residual after the floor is stated in the new research note.

- [ ] **Step 3: Verify the file still parses and is self-consistent**

Run: `cd . && node -e "const g=require('./evaluation/baselines/no-facet-gate.json'); console.log(g.tolerance_pp, Object.keys(g.sets).sort())"`
Expected: `1 [ 'evalset_cite_01.json', 'evalset_cite_02.json' ]`

- [ ] **Step 4: Commit**

```bash
git add evaluation/baselines/no-facet-gate.json
git commit -m "chore(eval): refresh the no-facet gate baseline for the new cite floor"
```

## Task 7: The research note and the records that referenced this gap

**Files:**
- Create: `docs/research/2026-12-03-cite-floor-rederivation-sonnet.md`
- Modify: `docs/research/2026-12-02-sonnet-rebuild-qa-acceptance.md` (the queued sentence "Re-deriving the cite floor on the Sonnet corpus and re-running those sets is the queued follow-up")
- Modify: `docs/runbooks/pdf-parser-migration.md` §15 unresolved items

**Interfaces:**
- Consumes: Task 4's tables, Task 5's decision, Task 6's predictions, Task 3's anchor result.
- Produces: the written record; no code.

- [ ] **Step 1: Write the note**

Sections, in this order, with the measured numbers verbatim from `/tmp/cite-floor-analysis.txt`:
1. Question and why the corpus moved under a constant (the standing rule in `config.py`'s comment).
2. Setup: corpus (279 searchable, 49,529 chunks, Sonnet), the product params, both arms, the two fidelity anchors and whether they held.
3. The sweep: per-arm MAP vs floor for cite_02 and cite_01; the shortened-case table; golden P/R/F1 at k=25; band precision; smoke.
4. The decision: which rule branch fired, the value, the precision/recall trade at `F` vs 0.09.
5. **The residual for #559**: `MAP(F) − MAP(0.09)` on each arm — what part of the −2.7 the floor explains and what it does not, and the bounded-reach statement (a relevant doc outside the 100-chunk pool cannot be recovered by the floor).
6. Reproduce: the two commands from Tasks 3 and 4.
7. What this does not cover: tiers, answer mode, the expansion-on arm's own derivation.

- [ ] **Step 2: Update the two existing documents**

In the acceptance doc, replace the queued sentence with the measured outcome and a link to the new note. In the migration runbook §15's unresolved list, replace the cite-floor item with the same one-line outcome.

- [ ] **Step 3: Commit**

```bash
git add docs/research/2026-12-03-cite-floor-rederivation-sonnet.md \
        docs/research/2026-12-02-sonnet-rebuild-qa-acceptance.md \
        docs/runbooks/pdf-parser-migration.md
git commit -m "research(cite): the Sonnet-corpus floor re-derivation and what it explains (#559)"
```

- [ ] **Step 4: Put the measured answer on issue #559**

```bash
gh issue comment 559 --body "The floor re-derivation is measured and shipped: <F> (was 0.09), derived on the Sonnet corpus at the product config, flags-off arm. At <F>, cite_02 MAP on the decision arm is <x> (0.09: 67.4) and on QA's expansion-on arm <y> (0.09: 74.3). The floor explains <z> of the −2.7 pt on that arm; the remainder is bounded by the 100-chunk rerank pool and is the chunking question. Note: docs/research/2026-12-03-cite-floor-rederivation-sonnet.md"
```
Expected: the numbers are copied from `/tmp/cite-floor-analysis.txt`, not recomputed.

## Task 8: Whole-branch verification and handoff

**Files:** none.

- [ ] **Step 1: Run the suites**

```bash
cd search-service && $PY -m pytest tests/ -q          # expect 4 known env failures: test_probe_rerank_isolation
cd .. && npm test                                       # expect green
```
The 4 `test_probe_rerank_isolation.py` failures are pre-existing (they require `DATABASE_URL` at import); confirm the count is unchanged from the branch baseline.

- [ ] **Step 2: Re-read the diff against the spec's non-goals**

`git diff qa...HEAD --stat` and `git diff qa...HEAD -- search-service/app/config.py src/`. Expected: no change under `src/`; no change to tiers, retrieval, fusion or rerank; `config.py` touched only at the floor constant and its comment.

- [ ] **Step 3: Push and open the PR (base `qa`)**

```bash
git push -u origin fix/559-cite-floor-rederivation
gh pr create --base qa --title "Re-derive the cite logit floor on the Sonnet corpus (#559)" \
  --body "Implements docs/superpowers/specs/2026-12-03-cite-floor-rederivation-sonnet-design.md. Derives cite_logit_floor on the Sonnet-parsed qa corpus at the product config, flags-off arm, against the pre-registered rule. Fidelity anchor: the capture reproduces the committed gate's cite_02 67.4 / cite_01 43.1 at 0.09. Refreshes no-facet-gate.json. Reports the residual for #559."
```
Never target `main`.

- [ ] **Step 4: After the QA deploy, confirm the gate**

The `QA Evalset` workflow runs automatically after `Deploy to QA`. Expected: the no-facet gate passes against the refreshed baseline. If it misses by more than 1pp, open a follow-up with the gate log — do not widen `tolerance_pp`.
