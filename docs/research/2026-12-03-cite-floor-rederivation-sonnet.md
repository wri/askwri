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

Median documents above the floor (pre-cap; the product returns at most 25) on
cite_02 fall from 39.5 (floor 0) to 22.0 (0.09) and 13.0 (0.20); cite_01 from
40 to 17 to 10.

**The floor costs cite_02 at most 0.6 MAP points**, and only at a floor of 0.04
or below. One relevant document is cut by the shipped floor (`d1`, one of 11
expected); every other case's short list is short because the candidate pool ran
out, not because the floor trimmed it.

`cite_01` is a different story: a floor of 0.05 buys **+1.7 MAP and +9.1 recall**
(43.1→44.8, 69.9→79.0). It also costs **4.9 pt** golden macro precision at k=25
(34.9→30.0), beyond the pre-registered guard's 2 pt limit. That is the trade the
owner took — see "The decision" below.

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

Smoke (non-English, decision arm): 16/16 fixture queries have their target
present, 16/16 at rank 1, best scores 0.809-0.953 — far above any candidate
floor. (The harness's own smoke run drops `nq-pt-02` entirely and one
`nq-es-01` target as known-defect, so it reads 15 queries; the guard here is
insensitive to that — the weakest target is 0.809 against a candidate floor of
at most 0.20 — so the capture counts the fixture as written.)

## The decision: the pre-registered rule kept 0.09; the owner confirmed 0.05

Applied to the decision arm, the pre-registered rule:

1. **Junk-band boundary: precondition fails.** There is no contiguous band under
   ~5% to sit on any more (lowest two: 14.0%, 18.2%).
2. **Precision guard (≥ −2 pt vs 0.09's 34.9%):** 0.08 → 34.0 passes; 0.07 →
   31.8, 0.06 → 30.9, 0.05 → 30.0 all fail.
3. **Smoke guard:** passes at every candidate.
4. Reported: cite_02 68.0 at ≤0.04, 67.4 at 0.05-0.12.
5. The only admissible boundary (0.08) is within ±0.01 of 0.09 and moves neither
   evalset → the rule **kept 0.09**.

**Then the owner confirmed 0.05 on recall grounds, as an explicit override of
that guard — not its output, and not a ruling that 0.09 was wrong.** Cite mode
exists to widen an annotated bibliography, and recall at the tail is worth more
to it than list precision. The precision cost below is accepted and owed a
follow-up: see "The 0.05 experiment" at the end. The rule's own
premise had already lapsed (its junk band no longer exists), so the guard it
used to protect a cliff was protecting a flat line. 0.05 is the boundary at the
top of the worst remaining band ([0.00,0.05), 14.0% precise), and the table
below is exactly what it buys and costs. Rollback is one constant.

Read the numbers, not the label: *the rule said keep 0.09 and was overridden for
recall; 0.05 is a monitored product experiment, not a finding that the bands
support it.*

## What 0.05 buys and costs

Per case, decision arm, k=25:

| cite_01 case | P@25 0.09 → 0.05 | R@25 0.09 → 0.05 | AP 0.09 → 0.05 |
|---|---|---|---|
| q3_children_pollution | 35.3 → 30.4 | 75.0 → 87.5 | 53.4 → 57.5 |
| q7_jakarta_housing | 18.2 → 17.6 | 50.0 → 75.0 | 18.3 → 23.3 |
| q8_hydrogen | 13.3 → 12.0 | 66.7 → 100.0 | 50.0 → 54.2 |
| q10_urban_finance_since_2020 | 21.4 → 20.8 | 30.0 → 50.0 | 5.1 → 9.4 |
| q11_urban_finance_exclude_ebuses | 10.5 → 12.0 | 18.2 → 27.3 | 12.7 → 14.0 |
| q1,q2,q4,q5,q6,q9 | unchanged | unchanged | unchanged |

| cite_02 case | P@25 0.09 → 0.05 | R@25 | AP |
|---|---|---|---|
| d2_dockless-bike-sharing | 33.3 → 27.3 | 100 → 100 | 100 → 100 |
| d7_electric-buses | 43.8 → 41.2 | 50 → 50 | 50 → 50 |
| d14_pawan-mulukutla-authorship | 45.5 → 43.5 | 100 → 100 | 95.7 → 95.7 |
| d3_container-port | 9.1 → 7.1 | 100 → 100 | 100 → 100 |
| d16_urban-tree-inventory | 4.5 → 4.0 | 100 → 100 | 33.3 → 33.3 |
| d1,d4,d5,d6,d11,d12,d13,d15 | unchanged | unchanged | unchanged |

**What the [0.05, 0.09) band actually contains** (decision arm, everything the
floor would add at 0.05):

| set | documents | relevant | band precision |
|---|---|---|---|
| cite_01 | 74 | **6** | 8.1% |
| cite_02 | 86 | **0** | 0.0% |
| golden EN | 72 | 11 | 15.3% |
| smoke non-EN | 25 | 0 | 0.0% |

So the recall purchase is real but narrow: **6 relevant cite_01 documents**
(q3, q7, q8, q10, q11 — the LVC / urban-finance / hydrogen queries), **zero on
cite_02**, zero on the non-English smoke set. In exchange the list grows by 86
irrelevant cite_02 documents and golden macro precision falls 4.9 pt; median
list length on cite_01 goes 17 → 25, and 6 of 16 cite_01 cases now fill the cap
(9 of 16 on cite_02).

Why take it anyway: cite mode is recall-first by design (the 2026-07-23
derivation rejected the F1 peak for the same reason), every added document
sits below the `cite_partial_threshold` and is labelled **weak**, the list is
capped at 25 regardless, and an unlabelled document is not a wrong one — the
precision numbers here are a floor, not an estimate.

## What this means for #559, and where the residual lives

**The floor does not explain the drop on the arm that can be measured.** On the
flags-off arm — production's arm, and the only one the gate measures — the
floor's total leverage is +0.6 pt, available only below the precision guard, and
the pre-re-parse (Mistral) side was never captured, so "at most 0.6 pt" is a
bound on this corpus versus any floor ≤0.04, not a measured A/B.

**The −2.7 itself was measured on QA's expansion-on arm**, where this local
capture cannot resolve the floor at all: the as-is arm locally reads 60.3, not
QA's 74.3 (local env ≠ QA's deployed sidecar/lane config), and on that arm the
sweep is flat anyway — 60.3 at every floor from 0.00 to 0.12, 60.0 at 0.15,
59.3 at 0.20. So the expansion-on arm's floor share is **unresolved here** and
belongs to the expansion workstream; what this change settles is that on the
production-equivalent arm the floor is worth ≤0.6 pt, which is the lever this
constant controls.

The capture also shows where the rest lives. For each cite_02 positive case on
the decision arm at floor 0 — the full captured list, before any cap:

| case | expected | in top 25 | in list | **absent from the list** |
|---|---|---|---|---|
| d7_electric-buses | 14 | 7 | 7 | **7** |
| d12_heat-resilience | 13 | 7 | 7 | **6** |
| d1_zero-emission-trucks | 11 | 8 | 8 | **3** |
| d4_public-transport-financing | 9 | 6 | 7 | 2 |
| d5_transport-since-2022 | 5 | 4 | 4 | 1 |
| d11_coalition-urban-transitions | 23 | 19 | 22 | 1 |
| d2,d3,d6,d13,d14,d15,d16 | — | all | all | 0 |

**Most of the loss is expected documents that are absent from the captured
list altogether** — 20 of the 104 expected-document slots across the 13 positive
cases (81 unique ids; a few documents appear in more than one case) — while only
4 are in the list but below the k=25 cap (d4: 1, d11: 3). *Absent from the list*
is as far as this capture can speak: it records the returned documents, not the
stage-1 candidate set, so a document can be missing because fusion dropped it,
because the `cite_rerank_per_doc_cap=2` selection passed over it, because the
`rerank_candidates=100` window is narrower than the fused list, **or** because
retrieval never surfaced it. The capture does not distinguish those stages.

**Best hypothesis for the residual ≥2.1 pt**, in order: (1) the re-parse changed
which chunks carry a document's expected content, so its matching chunk falls
outside the 100-chunk rerank window or is out-selected by the per-document cap;
(2) chunk boundaries split a passage that used to be one retrievable chunk;
(3) query understanding's contribution changed with the new text. The
discriminating evidence is (a) the per-case `retrieved_ids` in the two committed
baseline reports (`...qa-mistral-prod-clone` vs `...qa-sonnet-corpus`) — which
expected documents moved, and whether the same documents are absent on both
arms — and (b) one instrumented re-run that records the stage-1 fused candidate
ids and the rerank window (`return_intermediate_results` already exposes
`debug.fused_nodes` and `debug.rerank_window_ids`) for the cases that lost
documents (d7, d12, d1, d4). Until (b) runs, this note does not claim which
stage drops them.

**A fresh Mistral-vs-Sonnet capture is not available**: both environments now
serve Sonnet text (only 8-9 `mistral` rows remain of 624), so re-running the A/B
would need a paid re-parse. The committed per-case reports are the evidence to
start from.

## The 0.05 experiment: what to watch, and rollback

0.05 is a monitored experiment, not a settled optimum. Watch for:

- **List noise in real use.** The user-visible cost is the weak-tier tail: on
  cite_01 a query typically gains ~7 rows, about half a relevant source among
  them. If cite lists read as padded, revert the constant to 0.09 — the gate
  baseline in this PR goes back with it.
- **Per-mode or query-shape floors.** The gain is concentrated in 5 of 11
  cite_01 queries and zero of 13 cite_02 positives. A single global constant
  cannot express that; a per-mode or per-query-shape floor could, and the
  per-case tables above are the starting evidence.
- **Which documents the extra band is.** If the added band is junk-band
  retrieval (short-doc chunks, multilingual chunking, or a whole short document
  scoring above a long one's chunk), the fix belongs upstream of the floor.

Before any further floor work, re-derive the tiers (0.30 / 0.70) on the same
corpus: the band table says [0.30,0.40) and [0.60,0.70) are weak (27.8%,
28.6%) with small n, and tier boundaries and floor boundaries should be decided
together.

## Where the regression lives

Issue **#559** (OPEN, owner: repo owner) is the durable home. Its premise "the
floor explains part of it" is now answered: the floor is cleared, and the note
above replaces that hypothesis with a pool/chunking one. The next step is the
per-case diff of the two committed baseline reports described above. This note
and the config comment are the durable record of the floor measurement; the PR
references #559 so the state stays connected.


## Caveats

- The full local Python suite in this worktree reports 4 failures and 20 errors
  with a `.env` present: all are local-infrastructure tests (`npm run
  migration:run` against a non-existent docker DB, `KEYWORD_BACKEND=sparse but
  document_chunks.sparse is unpopulated`, subprocess/boto3 paths). The same
  failures and skips appear on the untouched branch; none are in code this
  change touches.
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
# 1. the service: qa RDS, floor zeroed, QA's retrieval flags. Run it detached
#    (a backgrounded child keeps the launching shell's pipes open, so launch it
#    from a setsid/double-fork wrapper or another terminal).
CITE_LOGIT_FLOOR=0 QUERY_UNDERSTANDING_ENABLED=true QUERY_EXPANSION_LANES_ENABLED=true \
QUERY_UNDERSTANDING_LLM_ENABLED=true DEEP_RESCUE_MAX=10 \
EXPANSION_FACETS='["topic","geography"]' \
./scripts/with-remote-env.sh qa bash -c 'cd search-service && ./venv/bin/python -m app.main'
# wait for GET /health -> {"status":"healthy"} before continuing

# 2. capture and analyze (DATABASE_URL comes from with-remote-env.sh)
./scripts/with-remote-env.sh qa bash -c 'cd search-service &&
  ./venv/bin/python -m scripts.capture_cite_scores \
  --evalset ../evaluation/evalsets/evalset_cite_01.json \
  --evalset ../evaluation/evalsets/evalset_cite_02.json \
  --out ../evaluation/results/cite-floor-sonnet-2026-12-03.json
./venv/bin/python -m scripts.analyze_cite_scores \
  ../evaluation/results/cite-floor-sonnet-2026-12-03.json
```
