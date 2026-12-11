# Local-stack validation of the nightly batch cycle — 2026-12-10

One canary document (`scripts.make_canary_pdf`, 1 page), local Postgres, real
OpenRouter calls, `PARSE_BACKEND=sonnet`, `PARSE_BATCH_ENABLED=true`,
`PARSE_BATCH_FILE_TRANSPORT=inline`, `PARSE_BATCH_POLL_MINUTES=1`.

## The cycle, as observed

| Step | Database state |
|---|---|
| parse stage, `parse_mode='nightly'` | returned `deferred`; `queue.defer` → job `queued`, `stage=parse`, `attempts=0`, `awaiting_batch=true`; page `pending`; document untouched (`draft`) |
| `batch.submit` | 1 page submitted; `parse_batches` row `submitted`, `request_count=1`; page `submitted` |
| `batch.collect` every 60 s | `collected` after ~6 minutes; `billed_cost = $0.005352` |
| next claim (finalize) | page `done`, `method=pdf`, `attempts=1`, `finish=stop`, 1,459 chars, `quality=1.0`, `cost=$0.005352`; `awaiting_batch` cleared; `document_texts` = `claude-sonnet-5-5+p4`, 1,459 chars, `parse_notes` NULL |

The batch charged **$0.005352** for the page the real-time path parsed for
**$0.010704** in the same environment — the 50% batch price, confirmed a third
time (see `2026-12-10-parse-batch-probe.md`, `2026-12-10-parse-batch-parity.md`).

## Kill switch

The same canary with `PARSE_BATCH_ENABLED=false` went straight through the
real-time path: page `done` in one attempt for $0.0107, no `parse_batches` row.
That is the documented behaviour of the switch (nightly behaves as immediate).

## Not run: the leftovers' full re-parse

Plan step 5 would re-parse all 7 leftover documents to read their `parse_notes`.
That is not a few dollars: 173A alone is 348 pages, and the spec's own estimate
for one 173A attempt is $6–8; with the image-path documents it is $8–15. Their
failure classes are already measured directly:

- 173A p263: 24k of 24k tokens went to reasoning, zero text; the 64k retry
  finished the page (probe, $0.735 for that one page end to end);
- 28 pages over 22 MB across 4 documents; two sampled pages rendered to ~1 MB
  JPEGs and transcribed completely at $0.018–0.07 each;
- 59A p43's refusal path is the ladder's step 5 (text-layer fallback), exercised
  by `tests/test_parse_ladder.py`.

So the leftover work remains the production re-parse, not a local validation.
