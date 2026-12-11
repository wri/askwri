# Large-document parsing and nightly batch parse — design

Date: 2026-12-10. Status: approved (revised after premise review).
Branch: `worktree-large-doc-ingestion`.

## 1. Problem

The Mistral pipeline handled large documents (#310: Ghostscript shrink, page-range
split, batch OCR, parse cache, 100MB intake cap). The Sonnet 5.5 parser (#544) removed
all of it. Sonnet parses one page per request, so document size no longer matters, but
it has failure classes of its own:

1. **Oversized single pages.** `document.parse_document` refuses the whole document if
   any single-page PDF exceeds `policy.MAX_PAGE_PDF_BYTES` (22MB; `document.py:34-38`).
   Four documents: 80A kampala, 141A TreeCover, 2026_50-anos-ciclovia,
   2026_fortaleciendo-sinergias (the last two searchable on production, serving Mistral
   text). Why these pages are so large is unmeasured: `split_pages` copies whatever
   resources a page references (`pages.py:54-57`), so a shared resource dictionary may be
   inflating them.
2. **`finish=length`.** Deterministic, yet `openrouter.parse_page` retries it within
   `parse_page_attempts` (3), and the job retries 3 times on top: up to 9 paid calls per
   bad page. 173A worldresources1986_bw p263, 2017_en-performance-tracking…_00071 p6/p7
   (#570). The cause is **not established**: the 2017 document is 70k characters in total,
   yet two of its pages each overflow 24k output tokens. Repetition, or `effort: high`
   reasoning tokens using up `max_tokens`, is likelier than a genuinely long transcription.
3. **Refusal.** 59A tackling-plastic-pollution p43 (#570).
4. **Long documents in general.**
   - All-or-nothing parse: one bad page discards every paid page (173A: 347 pages, about
     $6-8 per attempt).
   - `split_pages` materializes every single-page PDF in memory at once.
   - The parse stage holds a pooled connection, with an open idle transaction, for the
     whole parse (`parse.py:361`; non-autocommit per `stages/__init__.py:53-54`).
   - Not a problem today: the reaper cannot hit a running parse. Production runs one
     worker, deployed stop-then-start (`ecs.tf:1082-1085`), and the reaper runs in the
     same single-threaded loop (`main.py:96-108`). No heartbeat is added.

Trap: the 2026-12-03 re-parse cleared `parsed_content_hash` on the three #570
documents, so any re-ingest of them calls Sonnet again and fails the same way.

Separately, parsing every document in real time pays full price. OpenRouter's Batch API
(`POST /api/v1/batches`) supports Sonnet 5.5; its docs say batch is "typically 50% of the
sync per-token price. Each model page shows its batch price." The model page lists $1/M
input and $5/M output. Measured reference: the one-time rebuild billed about $280 for
32,426 requests on Anthropic-direct batch, about $43 per 5,000 pages.

## 2. Goals and non-goals

Goals:
- Any PDF the intake accepts parses: no single page can fail a whole document.
- Parsing defaults to a nightly OpenRouter batch at midnight US Eastern. A per-document
  "process immediately" option uses the real-time path.
- Quality at scale is at least as good as today: batch output matches real-time output,
  and bad pages are detected, not only failed pages.
- Move the 7 leftover Mistral documents onto Sonnet text.
- Nothing here adds a new way for a document to fail, stall, or be paid for twice.

Non-goals: changing the parse prompt, chunking, embedding, retrieval or the 100MB upload
cap (#335); a whole-file shrink step; Anthropic-direct batch (the WRI org key is
OpenRouter); a heartbeat or multi-worker support.

## 3. Data model and job flow

New tables (DDL in a TypeORM migration; written by the Python side, like
`document_chunks`; added to CLAUDE.md's Python-owned list):

- `parse_pages`: one row per page of one source file. Key `(document_id, content_hash,
  page_number)`. Columns: `status` (pending | submitted | done | fallback), `method`
  (pdf | image | split | text_layer), `text`, `finish`, `attempts`, `error`, `batch_id`,
  `held_by_cap boolean`, `s3_key` (the single-page file), `layer_chars`, `quality`
  (nullable), `flags` (jsonb), `input_tokens`, `output_tokens`, `reasoning_tokens`,
  `cost`, `updated_at`.
- `parse_batches`: `id`, `openrouter_batch_id`, `eastern_date`, `status`, `submitted_at`,
  `completed_at`, `request_count`, `billed_cost`, `error`.

New columns on `ingestion_jobs` (also mapped in `IngestionJob.entity.ts`):
`parse_mode text NOT NULL DEFAULT 'nightly'` (`nightly` | `immediate`) and
`awaiting_batch boolean NOT NULL DEFAULT false`. Job `status` values and the
`ingestion_jobs_one_open_per_doc` partial index are unchanged.

New column on `document_texts`: `parse_notes jsonb`, e.g.
`{"image":[12],"split":[263],"fallback":[43],"low_quality":[88]}`. Missing or malformed
means "no notes".

### 3.1 Deferring a stage

Today a stage returns `None` (completed) or `'needs_review'`, and `queue.advance` records
the stage as completed and resets `attempts` (`main.py:47-53`, `queue.py:106-120`). A
parse that merely stopped would resume at `language` against old or missing text. So:

- New stage outcome `'deferred'`, returned only by parse.
- New `queue.defer(job_id)`:
  `UPDATE ingestion_jobs SET status='queued',
  awaiting_batch=(parse_mode='nightly' OR EXISTS (a `submitted` page for the document)),
  updated_at=now() WHERE id=%s AND status='running'`. It leaves `stage` (NULL) and
  `attempts` untouched. It always re-queues a running job; `awaiting_batch` alone decides
  whether the claim picks it up. An "immediate" switch that landed mid-parse therefore
  re-queues the job un-parked, and it parses in real time on the next claim; a job holding
  a `submitted` page stays parked in either mode until the collector clears the flag, so
  nothing is left to the reaper.
- The claim SQL adds `AND NOT awaiting_batch`.

`awaiting_batch` has three writers, with one rule: **only the collector, the 30-hour
fallback (5.3) and an "immediate" switch (7) clear it; only `defer` sets it.** Clearing
is always safe (the parse stage re-checks pages); setting is always guarded.

### 3.2 Parse stage

"Ensure every non-blank page has a result, then stitch":

1. Cache hit (`_cached_parse`, unchanged rule): proceed immediately in either mode.
2. Otherwise stream-split the PDF: each single-page file goes to a derived S3 prefix (a
   14-day lifecycle) and gets a `parse_pages` row. Rows already `done`/`fallback` for
   this content hash are kept.
3. Nightly mode, with pages still pending or submitted: return `'deferred'`. The document's
   status is untouched, so a searchable document keeps serving its old text overnight (the
   switch to `processing` happens at the end of parse, `parse.py:548`).
4. Immediate mode: parse pending pages in real time, persisting each result as it returns.
   Pages already `submitted` are never re-sent: `defer` parks the job with `awaiting_batch`
   while it holds one, so the claim skips it instead of re-running the split on every loop.
   The collector clears the flag once that batch's pages are back, and the job resumes.
5. When every page is `done`/`fallback`: run the ladder (section 4) on batch-failed pages
   in real time, stitch to `document_texts` (same `(full_text, page_boundaries)` contract,
   original page numbers), stamp `parse_model = '<model>+p4'`, write `parse_notes`. The
   downstream stages run as today.

Short transactions only: no pooled connection is held across a model call.

## 4. Page parsing, recovery and quality

### 4.1 Failure classes

| Class | Examples | Behaviour |
|---|---|---|
| Fatal | 401, 402 (credits), 403, wrong model or provider served (`FatalParseError`) | Stop the job (normal job retry/error). **Never** falls back. |
| Transient | network, 408/409/429/5xx, timeout | Retried with backoff. If exhausted, the stage fails and the job retries later; finished pages are kept. **Never** falls back. |
| Page content | `length`, refusal, empty output on a page with a text layer | The ladder below. |

Only the page-content class can produce a `text_layer` fallback. That prevents an outage
or an empty credit balance from silently filling pages with text-layer text that
`_cached_parse` would then reuse forever.

### 4.2 Ladder

| Step | Trigger | Action | `method` |
|---|---|---|---|
| 1 | Normal page | Policy p4: the p3 prompt and 24k budget | `pdf` |
| 2 | Single-page PDF > 22MB | Render to an image sized to the image limits (OpenRouter batch: 5 MiB decoded; Anthropic's pixel limit, confirmed in the probe), sent through new image request builders, then as step 1 | `image` |
| 3 | `finish=length` | No identical retry. Action decided by the probe's diagnosis (5.4): if reasoning tokens used the budget, retry once with a larger budget and a longer timeout; if the output repeats, go to step 4 | unchanged |
| 4 | Still `length` | Render the page and split the image into top and bottom halves with an overlap band, parse each, join | `split` |
| 5 | Refusal after one retry, or steps exhausted | The page's own text layer | `text_layer` (fallback) |

Every ladder constant (render limits, step-3 budget and timeout, split overlap) goes into
`policy.fingerprint()`, so p4's fingerprint differs from p3's.

### 4.3 Quality check

- The numbers-kept scoring is ported from `evaluation/parser-eval/score_text_layer.py`
  into an importable worker module. It keeps the evaluation's exclusions: pages with fewer
  than 5 reference numbers, damaged text layers, and "suspect" pages. Reference numbers
  and `layer_chars` come from one extractor (pypdf, already a worker dependency).
- **Ships in flag-only mode.** It records `quality` and flags `low_quality`, and never
  triggers a retry or fails a page or document.
- Before any retry is enabled, the trigger rate is measured on the stored corpus. A
  threshold and a "one real-time retry, keep the better output" rule are adopted only if
  few pages trigger it. That is a separate, measured decision.

## 5. Nightly batch: submit and collect

### 5.1 Submit

- Once per Eastern calendar date (`America/New_York`, DST-aware), on the first loop after
  `PARSE_BATCH_SUBMIT_LOCAL` (default `00:00`). Catch-up if the worker was down at
  midnight. Single submitter by `pg_try_advisory_xact_lock` inside the submit transaction.
- Selection: pending pages of jobs that are `awaiting_batch`, whose document still exists
  and is not withdrawn.
- Write the `parse_batches` row first, then `POST /api/v1/batches`: `endpoint:
  "/v1/messages"`, the OpenRouter slug, `completion_window: "24h"`, top-level `provider:
  {"only":["anthropic"],"allow_fallbacks":false}`. Items are `{custom_id: parse_pages.id,
  body}`, with the body from a **new** builder `policy.batch_message_params(url)`. It has
  the same prompt, budget and effort as `anthropic_params`, but a URL document or image
  source, and it is covered by `test_parse_policy.py`.
- Cap: `PARSE_BATCH_MAX_PAGES` (default 5,000, about $45 at the measured rate). Pages over
  the cap are marked `held_by_cap` and go into the next night's batch first. The log says
  so.
- Crash between the row and the submit: reconcile against `GET /api/v1/batches` before
  resubmitting.

### 5.2 Collect

Each loop, at most every 10 minutes:
- `GET /api/v1/batches/{id}`. On `completed | failed | expired | cancelled`, page through
  `/results` and match by `custom_id`.
- Per item: served-model check against the `/v1/messages` response shape; `stop_reason` →
  finish (`max_tokens`→length, `refusal`); `policy.page_problem`; quality record; write.
- An item with an error, or missing from the results, goes back to `pending`.
- Cost: the batch-level `usage.cost` is the billed figure. Per-document cost is
  apportioned by item token counts.
- When a document has no pending or submitted pages, clear `awaiting_batch`.

### 5.3 Not brittle

- **Kill switch.** `PARSE_BATCH_ENABLED=false`, the default until rollout, makes nightly
  behave as immediate.
- **Bounded waiting.** A page `submitted` more than 30 hours ago (from
  `parse_batches.submitted_at`, past the 24h window) is set back to pending and parsed in
  real time. Pages never submitted are never subject to this rule; pages held by the cap
  only wait for the next night.
- **Never paid twice.** A `submitted` page is never re-sent while its batch could still
  return it.
- **Orphans.** At each submit, jobs whose document was deleted (`document_id` NULL,
  `documentsAdmin.ts:548`) or withdrawn are marked done, with their pending pages dropped.
- **Worker health.** Worker health treats `awaiting_batch` jobs as waiting, not queued, in
  both its counts and its `processing` status (`workerHealth.ts:43,55`).
- **`batch_parse load`'s `_wait_for_open_jobs`** ignores `awaiting_batch` jobs.
- **Parity gate.** It must pass before nightly is the default anywhere. A weekly 1-page
  batch-vs-real-time canary logs drift.

### 5.4 Probe before building (WRI key, a handful of pages)

1. **File transport.** URLs are fetched when the batch runs. Presigned URLs signed with ECS
   task-role credentials expire with those credentials, so test a URL's lifetime against a
   real batch. Prefer inline base64 if OpenRouter enables it for the WRI account; otherwise
   sign with a long-lived, single-purpose identity.
2. **Response shape.** Batch `/v1/messages` returns `stop_reason`, the served model and token
   counts; it honours `output_config.effort` (unknown parameters are dropped silently, so
   compare reasoning-token counts with real time); it respects the provider pin.
3. **The `length` diagnosis.** Re-run the #570 length pages in real time; inspect the
   truncated output for repetition and the reasoning-token count. This decides step 3.
4. **The 4 oversized pages.** Measure why they are over 22MB, the render size that fits the
   image limits, and whether an image page transcribes acceptably.
5. **The image split.** Confirm that halves with an overlap join without duplicated or lost
   rows on one dense page.

## 6. Large-document robustness (both paths)

- **Streaming split.** Pages go to S3 and a temp file, not memory. Real-time concurrency
  (`parse_concurrency`, 8) bounds peak memory.
- **No pooled connection held across model calls.**
- **Retries by failure class** (4.1).
- **Stage retries resume** from `parse_pages`.
- **`reingest_all --reparse`** deletes that document's `parse_pages` rows for the current
  hash and clears the stamp. It gains `--immediate`; the default is nightly.

## 7. Admin UI and API

- **Upload page.** A "Parse now (full price)" checkbox, off by default. Note: "New documents
  are parsed in the nightly batch (midnight US Eastern) at half the cost. Please check
  back in the morning. Use Parse now only if you need the document today." The intake
  route writes the flag as S3 object metadata (`x-amz-meta-parse-mode: immediate`) on the
  `intake/` object. The worker's sweep (`intake_s3.py`) reads it when it creates the job;
  the default is nightly.
- **Document page.** "Re-ingest" (nightly) and "Re-ingest now", with the same note.
  `reenqueueIngestion` today refuses when an open job exists (`documentsAdmin.ts:479-485`).
  It changes so that "Re-ingest now" on an open nightly job sets `parse_mode='immediate'`
  and clears `awaiting_batch` instead of refusing; "Re-ingest" on an open job keeps today's
  message. Status line: waiting for tonight's batch (N pages) / in tonight's batch, expected
  by morning / the `parse_notes` summary.
- **Other enqueuers** (CSV import, `reingest_all`, topics reclassify) default to nightly.

## 8. Leftover Mistral documents

| Documents | Problem | Handling |
|---|---|---|
| 80A, 141A, 2026_50-anos-ciclovia, 2026_fortaleciendo-sinergias | Pages over 22MB | `--reparse`; those pages through the image path |
| 173A, 2017_en-performance-tracking…_00071 | `length` | Step 3 or 4, per the probe's diagnosis |
| 59A | Refusal | p43 falls back to its text layer |
| Withdrawn `+gs300` row | — | Left alone |

Where they are re-parsed is an open decision (section 11).

## 9. Rollout

1. Probe (5.4) on the WRI key, locally.
2. Build behind `PARSE_BATCH_ENABLED=false`, with policy p4 and its fingerprint.
3. Parity gate: the 8 reference pages plus the probe's image pages, batch against real
   time, within the p2 gate tolerances, plus effort retention (reasoning-token counts).
4. Validate on the local stack (`local-bootstrap.sh`, MinIO) with the WRI key: a simulated
   midnight, a full submit/collect cycle, the leftovers' failure pages.
5. Deploy. Where nightly is first enabled is an open decision (section 11).

## 10. Testing

Hermetic pytest, no network:
- `defer` guards; the claim skipping awaiting jobs; the `awaiting_batch` writer rule;
- failure classes, including that fatal and transient errors never fall back;
- the ladder; the quality check never retrying or failing anything in flag-only mode;
- the batch builder (in the policy parity test); results matched by `custom_id` in any
  order; missing and failed items; submit-crash reconciliation;
- the once-per-Eastern-date rule across DST changes; the 30-hour rule; cap hold-over; the
  kill switch; orphan cleanup;
- bounded memory on a large synthetic PDF; resume after a stage failure.

Jest for the intake metadata, `reenqueueIngestion`, worker health and the UI. A migration
test for the new tables and columns.

## 11. Decisions

**Decided 2026-12-10:** the recommendation below. Validate on the local stack, enable
nightly on production with the kill switch ready, and re-parse the 7 leftovers on
production. No QA worker run, so no QA key is needed.

1. **Where nightly is first enabled, and where the leftovers are re-parsed.** The QA worker
   is off by default (`qa.tfvars`: QA is a mirror; running both workers made the databases
   diverge). Recommendation: validate the batch cycle on the local stack, then enable on
   production with the kill switch ready, and re-parse the 7 leftovers on production (as the
   #570 attempt did). The alternative is a deliberate, time-boxed QA worker run with a drift
   plan.
2. **QA key.** QA has no OpenRouter key and runs `pypdf` (`secret-rotation.md:24`). Needed
   only if option 1's alternative is chosen.
