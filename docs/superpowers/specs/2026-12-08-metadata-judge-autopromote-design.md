# Metadata Judge and Auto-Promote — Design

**Date:** 2026-12-08
**Branch / worktree:** `feature/judge-autopromote` at `.worktrees/judge-autopromote`
**Status:** Design approved in brainstorming; awaiting spec review.

## 1. Problem

Every newly ingested document lands at `needs_review` and only a human promote makes it
searchable. Production on 2026-12-08: **490 `needs_review`**, 358 `searchable`.

The original design (`docs/plans/2026-06-09-askwri-document-management-design.md` :48, :249,
:312) intended high-confidence extractions to flow through, with per-field confidence. That
was never built:

- **No metadata judge exists.** Nothing scores whether extracted fields are correct.
- `extraction_confidence` (`publish.py:33-43`) measures **parse quality** (chars/page,
  supported language, chunks > 0), not metadata correctness. All 490 `needs_review` docs
  score ≥ 0.9 on it.
- Auto-publish was removed deliberately in #310 (`3f56f43`, 2026-08-05) for two reasons:
  (1) "AI ingestion always needs at least some human editing" — the old gate measured parse
  quality; (2) "no way to tell reviewed docs from unreviewed ones". This design answers both:
  a real judge of the metadata, and an explicit marker for judge-promoted docs.

### Evidence from production (read-only, 2026-12-08)

- 140 docs were human-promoted `needs_review → searchable`; 126 had a human edit first.
- The edits were overwhelmingly `date_published` (136 docs) and `url` (135) — fields the
  LLM extractor does **not** extract. Corrections to extracted fields: authors 16,
  year 15, article_type 13, office 8, doi 5, title_en 4, title 1.
- Gaps in the 490: no year 52, no office 47, no authors 19.

## 2. Scope

**In:** a judge that verifies the seven LLM-extracted fields; auto-promotion on a passing
verdict; a marker and spot-check view for judge-promoted docs; calibration of the threshold
on production's human-reviewed docs; a backfill over the existing backlog.

**Out:** filling `url` / `date_published` (a judge-promoted doc may lack them; humans or a
later project fill them); the 196 `draft` docs stuck on the 2026-12-04 OpenRouter budget
errors; changes to extraction itself; tag review (`suggested` tags do not block promotion).

## 3. The judge

### 3.1 Model and transport

- A TypeSafe System One decision model through **OpenRouter's Decisions API**:
  `POST https://openrouter.ai/api/alpha/decisions`, `Authorization: Bearer $OPENROUTER_API_KEY`.
  This is WRI's key, already in the worker's task definition. No new secret.
- Default model **`typesafe/jev-1.14`**, pinned (not `~typesafe/jev-latest`) so a calibrated
  threshold stays valid. $0.042/M input tokens, output free, 262k context. Judging the
  backlog is ~2M tokens (≈ $0.10).
- `judge_model` lives in `search-service/app/config.py`. Calibration (§5) also measures one
  alternative decision model served by the same endpoint (e.g. `cloudflare/clef-flash`);
  the winner becomes the default.
- The endpoint is labelled alpha. The client validates the response shape strictly; any
  unexpected shape is "no verdict" (§3.5).

### 3.2 Placement

New worker stage `judge`, appended to `STAGE_ORDER`
(`parse → language → summarize → classify → embed → publish → judge`).

- A stage that returns `needs_review` ends the pipeline (`worker/main.py:47-48`), so a doc
  whose parse score is < 0.7 never reaches `judge`: poor parses stay with humans.
- `judge` acts only when the document's status is `needs_review`. It does nothing for
  `searchable` (the re-ingest restore path, `publish.py:84`) and `withdrawn` docs.

### 3.3 Questions

One request per document. State: the seven field values and the first 12,000 characters of
`document_texts.full_text` — the same window the extractor saw (`parse.py`).

One Noul per field, phrased so high = correct:

| Field | Question (value present) | Question (value empty) |
|---|---|---|
| `title` | Is `<value>` the title of this document, as printed on it? | The text states no title. |
| `title_en` | Is `<value>` the document's English title, or an accurate English rendering of it? | — (always set) |
| `authors` | Is `<value>` the document's complete author list (people and organizations credited as authors)? | The text credits no authors. |
| `doi` | Is `<value>` this document's own DOI (not a cited work's)? | The text states no DOI for this document. |
| `year_published` | Is `<value>` the year this document was published? | The text states no publication year. |
| `article_type` | Is `<value>` the correct type for this document, from: `<vocabulary>`? | — |
| `wri_primary_office` | Is `<value>` the WRI office primarily responsible for this document, from: `<vocabulary>`? | The document gives no basis to assign a WRI office. |

Vocabularies are the ones the extractor uses (`parse.py:125-150` schema; office from the
office tag vocabulary). Exact wording is tuned during calibration; the table fixes intent.

Fields whose `metadata_source` is `human` or `external` are not asked: they are trusted and
recorded as skipped.

### 3.4 Decision

```
score = min(p for each field asked)
promote = JUDGE_AUTOPROMOTE and score >= JUDGE_THRESHOLD
```

The minimum, not the mean: one doubtful field keeps the doc in review, and the verdict names
that field. `JUDGE_THRESHOLD` comes from calibration (§5); `JUDGE_AUTOPROMOTE` defaults on
once shipped. Both live in `config.py`.

On promote, in one transaction: set `status='searchable'`, `verified_by='judge'`, insert
the judgment row, insert the audit row. Then a best-effort `POST /reindex`, reusing the
helper the restore path uses (`publish.py:46-71`).

### 3.5 Failure

API error, 402/403, timeout, malformed response, or missing key: log it, record a judgment
row with no score where possible, leave the doc at `needs_review`, finish the job `done`.
The judge only ever promotes; it never blocks or fails ingestion.

## 4. Data model

One TypeORM migration (raw SQL, `src/db/migrations/<epoch_ms>-Migration.ts`).

### 4.1 `metadata_judgments` (new; written by the Python worker, append-only)

| Column | Type | Content |
|---|---|---|
| `id` | uuid PK | |
| `document_id` | uuid FK → documents, ON DELETE CASCADE | |
| `model` | text | model id as returned |
| `fields` | jsonb | `{"authors": {"value": "...", "p": 0.93}, "doi": {"value": null, "p": 0.88}, "title": {"skipped": "human"}, ...}` |
| `score` | numeric, nullable | min p over asked fields; null when there was no verdict |
| `threshold` | numeric | threshold in force |
| `promoted` | boolean | |
| `error` | text, nullable | why there was no verdict |
| `created_at` | timestamptz | |

Index on `(document_id, created_at desc)`. The UI reads the latest row per doc. Keeping every
row lets a threshold change be replayed without new model calls.

### 4.2 `documents.verified_by` (new column, text, nullable)

`'judge'` | `'human'` | null.

- Judge promotion sets `'judge'`.
- Human promote (`setDocumentStatus`) sets `'human'`.
- On a `'judge'` doc, a human metadata edit or the Confirm action sets `'human'`. This is
  how the marker clears.
- Existing rows stay null (pre-judge). Only `'judge'` drives any UI; no backfill.

### 4.3 Audit

Judge promotion writes `audit_log` with `source='judge'`, `action='lifecycle'`,
`entity_type='document'`, before `{status:'needs_review'}`, after
`{status:'searchable', score, model, judgment_id}`. Confirm writes `source='human'`,
`action='verify'`.

### 4.4 Ownership

Add `metadata_judgments` to the Python-owned list, and `verified_by='judge'` to what Python
may write on `documents`, in `CLAUDE.md` and `docs/document-management.md`.

## 5. Calibration

### 5.1 Data

The 140 human-promoted docs in production, read-only via `scripts/with-remote-env.sh`.

- **Judged value per field:** the LLM's extraction, reconstructed from the last `system`
  `update` audit row before the human promotion.
- **Label per field:** wrong if a human `update` before promotion changed it (audit keys are
  camelCase — `yearPublished`, `wriPrimaryOffice`, `titleEn`, `articleType` — and map to the
  snake_case columns). An LLM-empty field a human filled counts as wrong.
- `url` and `date_published` are excluded.
- **Doc label:** wrong if any judged field is wrong.
- If fewer than ~30 docs are wrong, augment: re-extract (gpt-6-luna) on searchable docs whose
  fields are `external`, and use WRI's imported values as gold.

### 5.2 Script

`search-service/scripts/judge_calibrate.py` judges the set with each candidate model and
writes `evaluation/judge/calibration-<date>.{json,md}`:

- per model, threshold T against clearance rate and doc-level error rate among cleared docs;
- per-field reliability (p bucket against observed correctness);
- **recommended T: the lowest T with doc-level error ≤ 10%**;
- the 490-doc backlog judged under that T: how many would clear (the backfill dry run).

**Stop rule:** if no model reaches ≤ 10% error while clearing ≥ 20% of the backlog, stop and
report; nothing ships.

### 5.3 Error budget

≤ 10% of judge-promoted docs may carry at least one wrong extracted field. That matches the
historical correction rate; the spot-check view (§6) is where those errors get caught. The
report shows the full curve, so the budget is a default, not a fixed choice.

## 6. Admin UI

### Review page (`src/app/admin/review/page.tsx`)

- **New view "Judge-promoted, not human-checked":** `status='searchable' AND
  verified_by='judge'`. Columns: score, weakest field and its p, promoted at. Sorted by
  score ascending so the narrowest passes come first.
- **`needs_review` rows:** "why flagged" shows the judge's verdict when one exists, e.g.
  `Judge: authors p=0.41 (threshold 0.72)`, or `Judge: no verdict (<error>)`. Otherwise
  today's text.
- `getReviewQueue` (`src/db/queries/reviewQueue.ts`) gains a `view` parameter;
  `GET /api/admin/review-queue` passes it through.

### Document editor

- **Judge panel:** per-field p badges beside each field (the "confidence badges" of the
  original design, §312), from the latest judgment.
- **Confirm** button when `verified_by='judge'`: new route
  `POST /api/admin/documents/[id]/verify` (editor role) sets `verified_by='human'` and
  audits it.
- A metadata save on a `'judge'` doc sets `'human'` (`documentsAdmin.ts` update path).

## 7. Rollout

One release (no shadow period).

1. Calibrate (§5). Set `JUDGE_THRESHOLD` and `judge_model` from the report.
2. PR to `qa`: migration, `judge` stage, client, UI, docs, `JUDGE_AUTOPROMOTE=true`.
3. Verify on QA: ingest a canary PDF (`scripts.make_canary_pdf`) and watch it get judged;
   run the backfill dry run against QA.
4. Production release per `docs/runbooks/production-release.md`, including restarting the
   ingestion worker so it picks up the new image (runbook §0) and asserting the live image SHA.
5. Backfill: `search-service/scripts/judge_backlog.py` (dry-run by default; `--apply`)
   runs the judge stage logic on every `needs_review` doc without re-ingesting. Compare the
   cleared count with the calibration forecast.

## 8. Testing

- **Python (`search-service/tests/test_worker_stages.py`), System One client mocked:**
  question building (present / empty values, vocabularies); human and external fields
  skipped; min-score; threshold edges; `JUDGE_AUTOPROMOTE=false` records but does not
  promote; API error / malformed response / missing key → `needs_review`, job `done`,
  judgment row with error; `searchable` and `withdrawn` docs untouched; judgment, status,
  `verified_by` and audit written in one transaction.
- `test_high_density_doc_parks_at_needs_review` stays: `publish` still parks; promotion is
  the judge's.
- **Calibration:** unit tests for label reconstruction (camelCase mapping, empty-then-filled
  counts as wrong, edits after promotion ignored).
- **Jest DB tests:** review-queue `view` filter; verify route; `verified_by` on human
  promote and on edit of a judge-promoted doc.

## 9. Known limits

- A re-ingest of a judge-promoted doc goes through the restore path
  (`publish.py:84`) and returns to `searchable` without re-judging, even if re-extraction
  changed fields. Same as today's restore behaviour; not addressed here.
- Calibration labels are only as good as the reviewers: a wrong field a human did not
  notice counts as correct.
- `article_type` and `wri_primary_office` are classifications, not quoted facts; the
  office facet measured ~78% accuracy for every model in the October System One research
  (`explore/system1-classification`). Expect these fields to dominate rejections.
