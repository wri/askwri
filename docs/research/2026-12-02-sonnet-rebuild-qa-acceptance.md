# QA acceptance: Sonnet text corpus, rebuilt from the one-time batch

Date: 2026-12-02. Branch: `feat/parse-sonnet-openrouter` (merged as #544, `qa` = `bec4e5e`).
Plan: `docs/superpowers/plans/2026-12-01-parse-sonnet-openrouter.md`, Part 3 Tasks 14-16.

## What ran

1. Read-only plan against production: 619 live documents, 30,627 pages, **30,606 pages to
   send** after blank-page skips; 4 documents skipped because individual pages exceed the
   22 MB request limit (image-heavy scans; they keep their Mistral text).
2. Canary (4 short documents, en/es/pt/zh): 4/4 assembled, $0.18, page boundaries correct.
3. Full batch: **45 batches, 32,426 requests including retries**, all submitted once
   (reconciled against the API: no untracked batches). **Real spend ~$280**, against a
   $352 high-side estimate and a $440 cap. `retry` only ever resubmitted pages with no
   usable result, so nothing was parsed twice on purpose.
4. Assemble: **612 of 615 documents** assembled; **3 incomplete**, each naming its page.
5. QA made a copy of production: 10 corpus tables cloned (624 documents, 93,169 chunks,
   HNSW rebuilt), plus `tag_aliases` (86) and `tag_embeddings` (957), which
   `clone-corpus.sh` deliberately omits. `fingerprint-corpus.sh production qa`:
   **all gated objects MATCH**, BM25 df/idf identical.
6. Load into QA: 612 documents' Sonnet text written with `parse_backend='sonnet'`,
   `parse_model='claude-sonnet-5-5+p2'`, `parsed_content_hash=<doc content hash>`, each
   followed by a re-ingest job. **Every loaded document logged
   `parse cache hit (sonnet), re-using stored text`; zero `sonnet parse` lines in
   CloudWatch.** The corpus was therefore parsed exactly once, in the batch.
7. Sparse rebuild (`build_sparse_keyword`: 98,093 vectors, 49,509 searchable chunks) and a
   forced search-service redeploy so the service serves the new corpus.

## The 3 incomplete documents

| Document | Page | Reason |
|---|---|---|
| `173A worldresources1986_bw` | 263 | `finish=length` — hit the 24,000-token output cap |
| `2017_en-performance-tracking-chinas-climate-actions_000` | 6, 7 | `finish=length` |
| `59A tackling-plastic-pollution` | 43 | `finish=refusal` |

They were resubmitted three times; the truncating pages fail identically each time, so
retrying is pointless. They keep their Mistral text (still stamped `mistral`) and are the
candidates for one deliberate `reingest_all --ids … --reparse` later, or for a chunked-output
policy if that becomes worth it.

## Did the text actually improve? (the point of the rebuild)

Like-for-like on the 276 searchable documents that have a local PDF: each document's
**old Mistral text (production) and new Sonnet text (qa)** scored against its own PDF text
layer, numeric tokens kept:

| Measure | Mistral | Sonnet |
|---|---|---|
| Mean numbers kept | 88.0% | **96.5%** |
| Median per-document change | — | **+5.5 pt** |
| Improved / unchanged / worse | — | **242 / 10 / 24** |
| Best improvements | — | +45.2, +35.6, +33.6, +24.4 pt |
| Worst regression | — | −3.0 pt |

The regressions are small and land on documents that were already at 0.98-1.00; the gains
are concentrated where Mistral dropped tables and charts, which is exactly what Part 1
measured (`docs/research/2026-12-01-mistral-corpus-loss.md`).

## Retrieval: comparing the Mistral baseline with the Sonnet corpus

Both arms measured with `npm run eval:qa` against deployed QA, using the same fixtures and
the same four evalsets. Baseline: `evaluation/baselines/2026-12-02-qa-mistral-prod-clone/`.

| Evalset | Mistral MAP / attainable recall | Sonnet MAP / attained recall |
|---|---|---|
| answer_02 | 80.2% / 87.5% | 78.1% / 81.3% |
| cite_01 | 40.4% / 69.2% | 39.0% / 68.8% |
| cite_02 | 77.0% / 87.0% | 74.3% / 87.2% |
| facet-office-probe (n=2) | 63.3% / 100% | 43.4% / 100% |

**These deltas are not parser signal.** Two runs of the Sonnet corpus differed by 1.2 pt MAP
on cite_02 and by one document on cite_01/cite_02, so run-to-run variance is of the same
order as the differences above. Document-grain retrieval is therefore **flat within noise**:
the migration deliberately buys text fidelity, not retrieval rank.

**Chunk-grain numbers are not usable on this corpus.** The answer set's
`expected_passages[].chunk_id` was resolved against the Mistral chunking; re-parsing changes
chunk boundaries (a checked example: the expected snippet is `chunk_14` in production and
`chunk_15` in qa, 406 vs 470 chunks in that document), so chunk recall falls from 30/100 to
~11/100 with identical text. Re-anchoring passages by content rather than position is
required before chunk recall can be compared across a re-parse.

## Incidents, and what they taught

1. **Throttling.** Scaling the qa worker to 3 tasks to speed the load tripped Bedrock
   `ThrottlingException`; 76 documents errored in a later stage and sat in `processing`.
   Re-enqueued on one worker: all published, parse still a cache hit (no spend).
2. **One status change.** That repair pass gave those 76 jobs `prior_status=processing`, and
   the publish gate only restores `searchable` when `prior_status='searchable'`, so
   `2024_fashion-brands-scope-3-decarbonization_00005` parked in `needs_review` with
   confidence 1.0 (text and confidence were both good). Repaired by setting it back to
   `searchable`; qa is now 279/340/5, identical to production.
3. **`npm run eval:qa` is broken against gzip.** The QA gateway returns `/api/catalog`
   gzip-encoded and Node 24's fetch hands the raw bytes to `response.json()`, failing with
   `Unexpected token ''`. Worked around locally with a fetch shim; a one-module harness fix
   is in progress and belongs in its own PR.

## Human-owned data

`document_tags` with `source in ('human','external')`: **646 external + 21 human on both
production and qa**, unchanged by the load. No `human` or `external` row was written or
removed.

## Verdict

QA acceptance passes: the corpus was parsed once through the batch, re-ingested with zero
parser calls, text fidelity improved materially (mean numbers kept 88.0% → 96.5%, 242 of 276
documents better), retrieval is flat within noise, and human-owned data is untouched.
Remaining before production: the WRI OpenRouter key, then the release and load per
`docs/runbooks/production-release.md`.
