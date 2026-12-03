# Cite logit floor re-derivation on the Sonnet corpus (2026-12-03)

Issue: #559. Spec: `docs/superpowers/specs/2026-12-03-cite-floor-rederivation-sonnet-design.md`.
Plan: `docs/superpowers/plans/2026-12-03-cite-floor-rederivation-sonnet.md`.

## The question

`cite_logit_floor` (0.09) was derived on a Mistral-parsed, all-cohere corpus on
2026-07-23, and `app/config.py` states the standing rule that the floor moves
with every change to the chunk text. The Sonnet 5.5 re-parse changed the text of
612 of 624 documents, on qa **and** on production (`document_texts.parse_backend`:
612 sonnet / 8 mistral; the 2026-12-02 release loaded the same text into
production, so the stale constant was serving real users). Issue #559 asks
whether the floor explains any of `cite_02`'s −2.7 pt MAP.

## Setup

- Corpus: qa RDS, 279 searchable documents, 49,528 sonnet chunks + 100 mistral.
  Same text as production (`fingerprint-corpus.sh`: texts MATCH).
- Service: local `search-service` against the qa RDS with `CITE_LOGIT_FLOOR=0`,
  `RETRIEVAL_BACKEND=postgres`, `KEYWORD_BACKEND=sparse` (Postgres-backed; no
  corpus loaded into memory).
- Request params: the product's `CITE_PRESET` exactly — dense 500, sparse 500,
  rerankTopN 500, fusionTopK 500, alpha 0.5/0.5, `similarity_threshold` 0.0,
  rerank on — with `max_results=100` so the floor, not the response cap, is what
  truncates a short list. `rerank_candidates` stayed at the product's 100.
- **Decision arm: `expansion: false`** — production's arm, deterministic, and the
  only arm the QA gate measures. QA's expansion-on arm was captured beside it and
  is informational only; that work is in flight and is not gated here.
- Sets: `cite_02` (16 cases, 13 positive), `cite_01` (11 cases), the gen-1
  golden cite set (11 queries, legacy `Task:` text), the 16-query non-English
  smoke set.
- Capture: 2026-12-03T07:56:06Z, `evaluation/results/cite-floor-sonnet-2026-12-03.json`
  (gitignored; reproduce with the commands at the end).

**Fidelity.** At the shipped floor the decision arm reproduces the committed
no-facet gate exactly — not within tolerance, exactly:

| set | MAP@0.09 | gate | recall@0.09 | gate |
|---|---|---|---|---|
| cite_01 | **43.1** | 43.1 | **69.9** | 69.9 |
| cite_02 | **67.4** | 67.4 | **84.4** | 84.4 |

The informational (as-is) arm locally gives cite_01 42.6 / cite_02 60.3, not
QA's 74.3: the local process does not carry QA's deployed sidecar/lane
environment. It is recorded, not used.

## The sweep (decision arm, product k=25)

| floor | cite_02 MAP | cite_02 recall | cite_01 MAP | cite_01 recall |
|---|---|---|---|---|
| 0.00 | 68.0 | 85.1 | 44.8 | 79.0 |
| 0.04 | 68.0 | 85.1 | 44.8 | 79.0 |
| 0.05 | 67.4 | 84.4 | 44.8 | 79.0 |
| 0.06 | 67.4 | 84.4 | 44.2 | 75.8 |
| 0.07 | 67.4 | 84.4 | 43.4 | 71.7 |
| 0.08 | 67.4 | 84.4 | 43.1 | 69.9 |
| **0.09** | **67.4** | **84.4** | **43.1** | **69.9** |
| 0.10 | 67.4 | 84.4 | 42.7 | 68.8 |
| 0.12 | 67.4 | 84.4 | 42.2 | 66.1 |
| 0.15 | 67.1 | 81.8 | 41.1 | 63.2 |
| 0.20 | 66.5 | 81.1 | 40.6 | 62.1 |

Median returned docs on cite_02 fall from 39.5 (floor 0) to 22.0 (0.09) and 13.0
(0.20); cite_01 from 40 to 17 to 10.

**The floor costs cite_02 at most 0.6 MAP points**, and only at a floor of 0.04
or below. One relevant document is cut by the shipped floor (`d1`, one of 11
expected); every other case's short list is short because the candidate pool ran
out, not because the floor trimmed it.

`cite_01` is a different story: a floor of 0.05 buys **+1.7 MAP and +9.1 recall**
(43.1→44.8, 69.9→79.0). It also costs **4.9 pt** golden macro precision at k=25
(34.9→30.0), which is the pre-registered guard's limit (2 pt). Recorded as an
option below, not taken.

## The bands

Golden EN set, decision arm, fixed bands from the 2026-07-23 table:

| band | n | precision |
|---|---|---|
| [0.00,0.05) | 228 | 14.0% |
| [0.05,0.10) | 88 | 18.2% |
| [0.10,0.20) | 71 | 16.9% |
| [0.20,0.30) | 39 | 28.2% |
| [0.30,0.40) | 18 | 27.8% |
| [0.40,0.50) | 20 | 50.0% |
| [0.50,0.60) | 33 | 51.5% |
| [0.60,0.70) | 7 | 28.6% |
| [0.70,1.01) | 2 | 50.0% |

The 2026-07-23 cliff — 3.9% below 0.10, a 5x jump to 20.5% in [0.10,0.20) —
**is gone**. On the Sonnet text, precision is flat at 14-18% from 0.00 to 0.20;
the only real step is at 0.40. Relevant documents moved down: a quarter of them
now score below 0.042.

Smoke (non-English, decision arm): 16/16 targets present, 16/16 at rank 1, best
scores 0.809-0.953 — far above any candidate floor.

## The decision: keep 0.09, and the rule says so

Applied to the decision arm, the pre-registered rule:

1. **Junk-band boundary: precondition fails.** There is no contiguous band under
   ~5% to sit on any more (lowest two: 14.0%, 18.2%).
2. **Precision guard (≥ −2 pt vs 0.09's 34.9%):** 0.08 → 34.0 passes; 0.07 →
   31.8, 0.06 → 30.9, 0.05 → 30.0 all fail.
3. **Smoke guard:** passes at every candidate.
4. Reported: cite_02 68.0 at ≤0.04, 67.4 at 0.05-0.12.
5. The only admissible boundary (0.08) is within ±0.01 of 0.09 and moves neither
   evalset → **the floor stays 0.09**.

This is now recorded in `app/config.py`, with the arm it was derived on and the
fact that the expansion-on arm is not covered.

## What this means for #559

`cite_02`'s −2.7 pt is **not the floor**: the floor's total leverage is +0.6 pt,
available only below the precision guard. At least **2.1 pt of the drop is
something else** — chunk boundaries, the rerank window's composition after the
text changed, or query understanding — and the next step in the issue (compare
the cases whose rank moved) inherits it, with the floor ruled out.

The floor's reach is also bounded by the pipeline: the reranker sees at most
`rerank_candidates=100` chunks, so a relevant document that never enters that
pool cannot be recovered by lowering the floor. Any residual above 2.1 pt is
therefore a retrieval-pool question, not a threshold one.

## Recorded options, not taken

- **Floor 0.05 for cite_01's recall** (+1.7 MAP, +9.1 recall, −4.9 precision).
  Rejected by the pre-registered 2 pt precision guard. It is a deliberate
  recall-for-precision purchase like the 2026-07-23 floor-0.06 note; it needs
  its own decision and its own guard, not a bundle with this re-derivation.
- **Tier boundaries (0.30 / 0.70)** were not re-derived. The band table above
  says [0.30,0.40) and [0.60,0.70) are weak bands (27.8%, 28.6%) with small n;
  a tier re-derivation is a separate change.

## Caveats

- The gen-1 golden set's recall can exceed 100% at low floors: two cases carry a
  duplicate URL, so a document pair sharing a slug counts twice against a set of
  unique slugs. It affects the golden P/R/F1 table only, not the evalsets.
- One capture, one corpus state; no run-to-run variance is measured here.
  `cite_02`'s only reproducibility estimate remains 1.2 pt MAP (two identical
  Sonnet runs).
- The captured local as-is arm is not QA's deployed expansion arm (60.3 vs
  74.3), so this note makes no claim about that arm's floor.

## Reproduce

```bash
# service -> qa RDS, floor zeroed, QA's retrieval flags
CITE_LOGIT_FLOOR=0 ./scripts/with-remote-env.sh qa bash -c 'cd search-service &&
  ./venv/bin/python -m app.main'   # see the plan's Task 3 for the detached form
cd search-service && ./venv/bin/python -m scripts.capture_cite_scores \
  --evalset ../evaluation/evalsets/evalset_cite_01.json \
  --evalset ../evaluation/evalsets/evalset_cite_02.json \
  --out ../evaluation/results/cite-floor-sonnet-2026-12-03.json
./venv/bin/python -m scripts.analyze_cite_scores \
  ../evaluation/results/cite-floor-sonnet-2026-12-03.json
```
