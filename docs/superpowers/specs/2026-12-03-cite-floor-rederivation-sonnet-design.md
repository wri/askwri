# Re-derive the cite logit floor on the Sonnet corpus

Date: 2026-12-03. Branch: `fix/559-cite-floor-rederivation`. Issue: #559.

## Intent

The corpus's text changed underneath a constant that was calibrated for the old
text. `cite_logit_floor` (0.09) was derived on a Mistral-parsed, all-cohere
qa corpus on 2026-07-23, and `app/config.py` states the standing rule: the
floor "moves every time the chunk text or embedding model changes". The Sonnet
5.5 re-parse changed the chunk text of 612 of 624 documents, and it is now live
in **production as well as qa** (`document_texts.parse_backend`: 612 sonnet /
8 mistral on qa; production serves the same corpus after the 2026-12-02
release). So this is a live ranking parameter running on text it was never
calibrated on, not an eval artifact.

Issue #559 asks for the −2.7 pt `cite_02` MAP drop to be explained. The first
question it asks is whether the floor explains any of it. This change answers
that with a measurement, then sets the floor the measurement supports — or
leaves it and says so.

**Which drop, on which arm.** The −2.7 is the controlled acceptance run on QA's
expansion-**on** arm (77.0 → 74.3). The flags-off gate moved 73.7 → 67.4
(−6.3), and that number also carries the corpus change (219 → 279 documents), so
it is not the parser's drop. This change derives the floor on the flags-off arm
— production's arm, the only gated one — and reports the expansion-on arm as
informational; the two drops are never subtracted from each other.

## What is already established (measured, 2026-12-03)

| Fact | Evidence |
|---|---|
| `cite_logit_floor` is the only logit floor in the service | `search-service/app/config.py:314`; answer mode has no floor (its filtering is the Next.js route) |
| The floor is applied server-side and the request cannot override it | `search-service/app/main.py:1816`; `similarity_threshold` is unused for cite |
| The Sonnet corpus made the floor bind harder | cite_02 lists shorter than 25 docs on **7/16** cases (Sonnet arm) vs **4/16** (Mistral arm); worst case 24→16, 13→10 |
| Production serves the Sonnet corpus | 49,529 `sonnet` vs 100 `mistral` searchable chunks; identical status split to qa |
| All 81 expected `cite_02` documents are in the qa corpus | SQL check against `documents.external_id` where status='searchable' |
| The eval harness sends **no** retrieval params | `evaluation/lib/gateway-body.ts` — the gateway supplies `CITE_PRESET` |
| Product cite config | `CITE_PRESET`: maxResults 25, denseTopK 500, sparseTopK 500, rerankTopN 500, fusionTopK 500 |
| The rerank pool is capped at **100 chunks**, not 500 | `rerank_candidates=100` (`config.py:266`) cuts the fused list before the Bedrock call, with `cite_rerank_per_doc_cap=2` (`bedrock_rerank.py:90`) |
| QA and production run different retrieval arms | QA: understanding + expansion lanes + LLM sidecar on, `DEEP_RESCUE_MAX=10`, `EXPANSION_FACETS=[topic,geography]` (`qa.tfvars:80-103`). Production: none of them set |
| The gate runs automatically after every QA deploy, 1pp tolerance | `.github/workflows/eval-qa.yml:76-80`, `evaluation/baselines/no-facet-gate.json` |

Three consequences shape the design:

1. **Filtering and capping are order-preserving, so one capture determines
   every floor.** The service applies the floor to the score-ranked document
   list and then truncates to `maxResults`; the offline sweep reproduces that
   order, so no re-run is needed per candidate floor. AP itself is **not
   monotone in the floor**: scoring happens on the returned list, whose indices
   compress when documents below the floor are removed, so a relevant document
   below the cap at a low floor can enter the top 25 at a higher floor and
   *raise* AP. The floor can therefore help as well as hurt; the sweep measures
   it instead of assuming a direction.
2. **The floor is a list-hygiene knob at k=25, not a ranking knob.** Anything
   below the 25th score never reaches a user regardless. So the derivation must
   be done at the product config — not with the historical 800-deep lanes /
   200-cap probe, which measures a different pool.

   The pool is capped at `rerank_candidates=100` chunks *before* the rerank
   call, so the most a user's list can hold is 100 documents (fewer in
   practice: `cite_rerank_per_doc_cap=2` spreads 100 chunks over the docs).
   The floor therefore has a bounded reach: it can only ever trim documents
   that are in that ≤100-chunk pool. If the relevant documents `cite_02` lost
   are not in the pool, the floor cannot be their cause — a useful,
   falsifiable bound rather than a hypothesis.

3. **QA and production do not run the same retrieval arm, and only one of
   them is gated.** QA runs understanding + expansion lanes + the LLM sidecar
   (`qa.tfvars:80-103`); production sets none of them. QA's arm is under active
   development, and the repo already treats it as an experiment: the eval
   workflow gates the `EVAL_EXPANSION=off` arm and says the facet/expansion arm
   "is never gated" (`.github/workflows/eval-qa.yml`). The constant ships to
   the arm production runs — flags off, deterministic — so that is the arm this
   change derives on and the arm its fidelity anchor comes from. The
   expansion-on arm is captured in the same run and reported as informational;
   it is not a decision input, because its distribution is expected to move
   under work that is still in flight.

## Goals

- Quantify how much of cite_02's MAP drop the 0.09 floor explains, on the
  current qa corpus, at the product's own retrieval parameters.
- Re-derive the floor with the documented, reproducible procedure, and either
  change it (with a dated comment recording the derivation) or record that the
  measurement says keep 0.09.
- Make the derivation reproducible for the gen-2 evalset that the issue
  measured, not only for the 11-query gen-1 golden set.

## Non-goals

- Tier thresholds (`cite_strong_threshold` 0.70 / `cite_partial_threshold`
  0.30). Reported as band precision; changed only in a separate change if the
  numbers say they moved.
- Answer mode. It has no logit floor; `answer_02`'s −2.1 is out of scope.
- Choosing or re-deriving a floor for the experimental expansion-on arm. That
  arm is in flight; when it ships, it gets its own derivation. This change
  reports its numbers and does not tune to them.
- Explaining the rest of the −2.7 pt if the floor does not explain it (chunk
  boundaries, rerank-window composition). That is the next step issue 559
  already specifies, and this change will leave a measured residual to hand to
  it.
- Any retrieval/fusion/rerank code change. This change may only move one
  number.

## Anti-goals

- Tuning the floor until cite_02 looks good. The decision rule is
  pre-registered below, before the capture is read.
- Changing the shipped floor on evidence from a corpus that is not the one
  production serves.
- Writing the floor into an env var per environment. One corpus, one constant.

## Approaches considered

**A. Local search-service against qa RDS with `CITE_LOGIT_FLOOR=0`
(chosen).** The documented method from the 2026-07-23 derivation: the deployed
floor cannot be zeroed without a redeploy, so capture from a local process.
With `RETRIEVAL_BACKEND=postgres` + `KEYWORD_BACKEND=sparse` this boots against
Postgres with no corpus in memory (BM25 lives in `document_chunks.sparsevec`),
so it is a query tool, not a corpus load. Cost: ~43 queries × 500 rerank
candidates (about $0.50 of Bedrock rerank), no deploy, no writes.

**B. Zero the floor in qa's task definition, deploy, capture, then land the
value.** Measures the exact deployed code path, but costs two qa deploys and
leaves QA briefly serving an unfloored cite list. Rejected as the measurement
method; still used for the final verification, which requires a deploy anyway.

**C. Reconstruct candidate pools offline and call the reranker directly**
(`probe_rerank_isolation.py` style). Cheapest, but re-implements
dense+sparse+fusion+per-doc grouping; the pool would not be provably the
product's. Rejected — the decision needs the product pipeline or nothing.

## How it will be measured

**Capture** (`scripts/capture_cite_scores.py`, extended):
- One local service, `CITE_LOGIT_FLOOR=0`, pointed at the qa RDS, started
  with QA's retrieval flags (the `qa.tfvars` values) so the default arm is
  QA's arm.
- Request params = the product's `CITE_PRESET` exactly (dense 500, sparse 500,
  rerankTopN 500, fusionTopK 500, alpha 0.5/0.5, `similarity_threshold` 0.0,
  rerank on, `max_results=100` — inert above the pool ceiling, but explicit so
  the floor, not the cap, is what truncates). `rerank_candidates` stays at the
  product's 100: raising it would measure documents no user can ever see.
  All params are recorded in the capture JSON.
- **Two arms, one corpus**: every query runs twice — once with
  `expansion: false` in the request body (the **decision arm**: production's
  arm, deterministic, exactly what `EVAL_EXPANSION=off` sends, and the only arm
  the gate measures) and once as-is (QA's default arm, informational). Same
  service boot serves both; the request body is the only difference.
- Four sets, saved to one JSON:
  1. `cite_02` (16 cases: 13 positive, 3 negative) — the issue's set. New
     `--evalset <path>` mode. Query string is the bare `question`, which is
     what the harness sends (the golden leg's `Task:` suffix is a gen-1
     construction and must not leak into evalset mode). Relevance =
     `expected_external_ids` against `doc_id` (the service returns
     `node_metadata.doc_id`, which is the external id; verified against a live
     row and against the committed baseline reports). Captured on both arms.
  2. `cite_01`, the other gated set, same `--evalset` path. Its decision-arm
     numbers at the new floor are what the gate baseline refresh needs.
     Captured on both arms.
  3. the gen-1 golden cite set (11 queries) — kept on its legacy
     `question + "\n\nTask: " + task_description` construction so its band
     table stays comparable to the 2026-07-23 derivation it feeds. Its role in
     this change is **bands only**; no cross-harness MAP comparison is claimed.
     Decision arm only.
  4. the 16-query non-English smoke set — cross-lingual guard. Decision arm
     only.
- Per doc: `doc_id`/slug, `raw_score`, `relevant`, in response order.

**Fidelity anchor (the reason to trust the capture).** At the shipped floor
0.09, the decision arm must reproduce the committed gate numbers on the same
corpus: `cite_02` overall MAP = **67.4** and `cite_01` = **43.1**. If either
misses by more than the gate's own 1pp tolerance, the capture is not measuring
the product and the decision stops until the difference is explained. This
replaces a post-deploy check as the primary evidence.

The expansion-on arm's 74.3 is recorded alongside as an observation, with its
caveat: it is QA's arm under active change, so a miss there is noted, not
blocking. Comparing the two arms is how the issue's `−2.7` gets attributed
without gating the work in flight.

**Analysis** (`scripts/analyze_cite_scores.py`, plus a small tested helper):
- `MAP(F)` for cite_02 **on the decision arm**, plus the same table on the
  informational arm: keep `raw_score >= F`, truncate to 25, compute
  `averagePrecision(attainable_expected, retrieved)` exactly as
  `evaluation/lib/metrics.ts` does, and average over the **13 positive cases**
  (the harness's `overall_map` is `meanMeasurable` over positives; negatives
  have no expected documents and must not enter the mean — including them
  would move the headline). Sweep F over 0.00-0.20.
- Per-case list length and lost-relevant count as a function of F, over all 16
  cases — this is the step that isolates the shortened lists (7 of 16 on the
  Sonnet arm).
- Golden-set macro P/R/F1 vs F at k=25 (product) and uncapped.
- Band precision on the **golden EN set only** — the set the shipped rule was
  derived from — with the same fixed bands as the 2026-07-23 table (0.05
  steps to 0.20, then 0.10/0.20-wide bands to 1.0). cite_02 is deliberately
  excluded from the rule: deciding the floor on the set the issue measures is
  the anti-goal.
- Smoke: each query's target document present, its rank and score, per
  language.

**Decision rule (pre-registered, before reading the sweep).** All five rules
apply to the **flag-off (decision) arm**. The expansion-on arm is reported
beside them and is not a gate, because it is in flight.

1. Set `F` at the top of the contiguous junk bands — the highest score boundary
   below which band precision stays under ~5% — using the *measured* Sonnet
   bands. This is the rule the shipped 0.09 sits on (2026-07-23: 3.9% below
   0.10, 20.5% in [0.10, 0.20)).
2. Guard: macro precision on the golden set at F must not fall more than 2 pt
   below the shipped floor's value on the same capture. Recall may only rise.
3. Guard: all 16 non-English smoke targets present, rank-1 preserved where it
   was rank-1.
4. Report `MAP(F) − MAP(0.09)` on cite_02 on **both arms** as the issue's
   headline number, with the decision arm labelled as the one the constant was
   chosen on. If the arms disagree on the band boundary, the decision arm wins
   and the other arm's difference is recorded as a re-derivation owed when the
   expansion work ships.
5. If rule 1 returns a floor within ±0.01 of 0.09, or the guards fail at every
   candidate, **keep 0.09** and report that the floor does not explain the drop.
   That is a valid outcome, not a failure.

**Recorded outcome (2026-12-03).** The rule returned 0.09 (rule 1's precondition
lapsed — no band under ~5% survives on the Sonnet corpus — and every candidate
below 0.07 failed the precision guard). The owner then confirmed **0.05** for
recall, as an explicit override of that guard, not its output; the research note
records the measured buy/cost, the rollback and the follow-up. The further
precision/recall investigation is a separate piece of work, not part of this
change. This section stays as the pre-registration, not a description of what
shipped.

## Deliverables

1. `scripts/cite_floor.py` — pure functions `map_at_floor(cases, floor, k)` and
   `band_precision(rows, bands)`, with tests (`tests/test_cite_floor.py`).
2. `scripts/capture_cite_scores.py` — `--evalset`, product params, params block
   in the JSON.
3. `scripts/analyze_cite_scores.py` — the cite_02 MAP sweep, the shortened-case
   table, the golden k=25 sweep.
4. The value (or no change) in `app/config.py`, with a dated comment stating
   the derivation, the corpus and **arm** it was derived on, and the residual
   it leaves. The comment notes that the expansion-on arm needs its own
   derivation when that work ships.
5. `evaluation/baselines/no-facet-gate.json` refreshed for cite_01 and cite_02
   in the same PR, from the decision arm's capture at the new floor — the gate
   runs automatically after the QA deploy, so a stale baseline fails the next
   run. If the post-deploy run disagrees by more than 1pp, that is a second
   finding and gets fixed forward in its own commit, not by widening the
   tolerance. The expansion-on baseline is untouched by this change.
6. `docs/research/2026-12-03-cite-floor-rederivation-sonnet.md` — the captured
   numbers, both arms, the sweep, the decision, what remains for #559.
7. Issue #559 gets the measured answer; the QA acceptance doc's queued item
   ("Re-deriving the cite floor on the Sonnet corpus") is marked closed.

## Verification

- Unit tests for the sweep helper (`python -m pytest tests/test_cite_floor.py`).
- The captured artifact reproduces the committed numbers: the same capture fed
  to the analysis twice gives the same table.
- **Fidelity first** (before any decision): the capture at floor 0.09 must hit
  the decision-arm anchor (67.4 / 43.1). Recorded outcome: it reproduced all four
  numbers to the decimal, so the 1 pp tolerance never had to be used; the 1.2 pt
  run-to-run estimate on cite_02 remains the noise floor for the drop itself.
- **End-to-end (the gated arm)**: after the change lands on qa (auto-deploy),
  the automatic gate run is the proof — it measures the flag-off arm against
  the refreshed baseline and must pass within 1pp.
- **Informational (not a gate)**: `npm run eval:qa` on `cite_01` + `cite_02`
  records the expansion-on arm's numbers before/after for the issue's record.
  A change there is not a regression unless the decision arm also moves, since
  that arm is under active work.

## Risks and limits

- **The floor may not be the cause.** If junk bands and recall are unchanged,
  the answer is "keep 0.09" and #559 stays open as a chunking question. The
  deliverable then is the measurement, not a number change.
- **Capture fidelity.** The product's request path adds the Next.js route and
  the gateway, which the capture bypasses. The route only forwards params and
  maps fields (verified in `src/app/api/llamaindex/route.ts`), and in cite mode
  the service returns one row per document, so the harness's `bestPerDoc` is a
  no-op. The two anchors are the proof, and a miss is a finding in itself.
- **The floor's reach is bounded.** With `rerank_candidates=100`, the pool the
  floor can trim is at most 100 chunks. A relevant document that never reaches
  that pool cannot be recovered by lowering the floor; the residual of the
  cite_02 delta therefore carries straight into the chunking question.
- **Two arms, one constant.** The constant is derived on the deterministic arm
  production serves. The expansion-on arm's distribution may warrant a
  different value; that is deliberately deferred to the work that owns it, so a
  difference there is expected and is not evidence against this derivation.
  Capture
  fidelity is anchored to the gated numbers (67.4 / 43.1), which don't move
  with that work.
- **One capture, one corpus state.** The corpus is fixed (no ingestion runs
  during measurement); rerun-to-rerun variance is not measured here. cite_02's
  only reproducibility estimate is 1.2 pt MAP (two identical Sonnet runs), so a
  difference under that is reported as indeterminate.
- **Lane depth changes the basis of the golden comparison** (800 → 500, the
  product's own value). The relative comparison (0.09 vs F on one capture) is
  unaffected; the absolute golden numbers may differ from the 2026-07-23 table
  and that will be stated.
