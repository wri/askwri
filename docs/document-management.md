# AskWRI Document Management — As-Built Reference

**Audience:** engineers working on Phase 1 or later.
**Phases covered:** 0 — Store + Migration (shipped); 1 — Ingestion + Classification (shipped); 2 — Admin UI + review queue (shipped, §11); plus the sparse keyword lane (shipped 2026-06-11, `KEYWORD_BACKEND=sparse` default).
**Runbook:** [docs/runbooks/phase0-cutover.md](runbooks/phase0-cutover.md)
**Design doc:** [docs/plans/2026-06-09-askwri-document-management-design.md](plans/2026-06-09-askwri-document-management-design.md)

---

## 1. What Phase 0 is

Phase 0 moves document metadata, chunks, and embeddings from a flat CSV + boot-time in-memory rebuild into RDS Postgres (pgvector). The search-service gains a `RETRIEVAL_BACKEND=postgres` mode that reads from Postgres instead of rebuilding at boot. The `/query` contract is unchanged. No user-visible change.

---

## 2. Deltas from the design doc

The design doc (`docs/plans/2026-06-09-askwri-document-management-design.md`, §6) is the intended end-state schema. Phase 0 shipped the following differences:

### ADDED — not in the design

| Addition | Rationale |
|---|---|
| `documents.source_metadata` jsonb | Stores the original CSV row verbatim (`{file_path, summary, metadata: {…raw keys…}}`). Lets the catalog API and future migrations access the original data without re-parsing CSV. |
| `documents.authors`, `documents.url`, `documents.date_published` | Editable structured columns backfilled from `source_metadata.metadata` (CSV keys `All authors`, `URL`, `Date published`). Promoted from jsonb-only to first-class columns per the Phase 0 lean-core pattern (design §20: fixed columns for now; `document_attributes` deferred). |
| `documents.content_hash` unique partial index | DB-level dedup enforcement (no two docs with the same content hash). |
| `GET /api/admin/worker-health` | Worker liveness (`idle`/`processing`/`stale`), queue depth, intake backlog — catches the case where uploaded files sit in `intake/` unprocessed because the worker is down. |
| `GET /api/admin/corpus-health` | Corpus health dashboard: counts by status/language, review-queue depth, missing-renditions (non-EN docs without native summaries), missing `title_en`, low-confidence docs. Surfaces the multilingual gaps the design §11.317 dashboard was meant to catch. |
| `PATCH /api/admin/documents/[id]/summaries` | Edit a single summary (language, kind, text); `source='human'` rows are protected. |
| `documents.abstract` column **dropped** | Dead column (0/170 populated, no reader/writer anywhere). The live summary store is `document_summaries`; `abstract` was intended for GROBID extraction (dropped, §9). Removed in migration `1781320000000`. |
| `document_chunks.corpus_order` integer (migration `1781290000000`) | BM25 breaks score ties by corpus position. The chunk load order from Postgres must reproduce the legacy node build order exactly. Populated by the migration script from `enumerate(nodes)`. **Reordering the migration script WILL silently change retrieval tail rankings.** |

### DEFERRED — in the design, not in Phase 0

Per design §20 lean-core cut:

- `works`/versioning grouping — removed under "one paper = one original document" assumption; translation pairing reopened in §12 (issue #325).
- `document_attributes` (typed attributes table) — deferred; categorical tags + fixed columns for now.
- Tag-label localization (`tag_labels` table) — canonical English `value_id` only.
- Authoritative-import precedence subtleties (dry-run diff, `source=external` overwrite protection) — tags seeded with `source='external'`, `status='accepted'`; overwrite precedence logic deferred to Phase 1.
- `sparsevec` / BGE-M3 sparse lane — column exists in schema (`document_chunks.sparse`), not populated at Phase 0. (Phase 1 did NOT replace the in-memory BM25 as predicted here; the keyword-lane workstream did on 2026-06-11 — `document_chunks.sparse` now holds BM25 impact vectors and `KEYWORD_BACKEND=sparse` is the default. BGE-M3 weights remain a future option on the same column.)
- GROBID / layout-parser ingestion pipeline — Phase 1.
- Admin UI, collections UI, auth — Phase 2.
- Dense-model bake-off, CJK ingestion, versioning/lifecycle — Phase 3.

---

## 3. Schema — Phase 0's 11 tables

Phase 0 migration history (TypeORM raw-SQL under `src/db/migrations/`): `1781280000000` (initial 11 tables), `1781290000000` (`corpus_order` column + index), `1781300000000` (open-job unique index + FK cascade), `1781310000000` (keyword-lane tables), `1781320000000` (authors/url/date_published columns, title/summary data fixes, content-hash dedup index, drops dead `abstract`), `1781330000000` (`metadata_source` provenance), `1781340000000` (`metadata_source` key normalization). That is not the whole set — 29 migrations exist; run `ls src/db/migrations/` for the authoritative list. Tables added after Phase 0 are covered where they are used rather than here: keyword lane `keyword_vocab`/`keyword_corpus_stats` (§5), `document_relations` (§12), and the topic-taxonomy set `tag_aliases`/`tag_embeddings`/`reclassify_jobs` plus the `tags` extensions (`parent_tag_id`, `description`, `needs_reembed`, migration `1787160000000`) in [admin-guide.md](admin-guide.md) §2.1. `search_vocab` (migration `1787480000000`) is query-expansion support — Python-owned, retrieval workstream, not DMS metadata.

### Write ownership rule

- **App tier (TypeORM):** owns ALL DDL and admin-driven CRUD on the relational tables (`documents`, `document_summaries`, `tags`, `document_tags`, `collections`, `document_collections`, `ingestion_jobs`, `users`, `audit_log`). One TypeORM entity exists for `documents` (`src/db/entities/Document.entity.ts`); `IngestionJob` entity added in Phase 1 and registered in both data sources.
- **Python side (search-service / ingestion worker):** writes `document_chunks` rows and `document_texts` rows (raw psycopg SQL). Reads everything else. Never issues DDL.
- **Ingestion worker (Scope decision #4 — Phase 1 amendment):** the ingestion domain is worker-owned. For documents it ingests, the worker may INSERT `documents` rows (status `draft`) and write `document_texts`, `document_summaries`, `document_chunks`, LLM `document_tags`, `ingestion_jobs`, and `audit_log` rows. The CSV import API (`POST /api/import-documents`) creates `documents` rows app-side (with queued jobs); the worker then drives those jobs through the pipeline. Human/external `document_tags` rows (`source='human'` or `source='external'`) are never modified by the worker.

### Table reference

| Table | Purpose | Key columns | Written by |
|---|---|---|---|
| `documents` | One row per document. System of record. | `id` (uuid PK), `external_id` (unique, legacy doc_id), `s3_key`, `title`, `language`, `languages[]`, `status`, `source_metadata` (jsonb) — full column-by-column inventory in §13 | App tier + ingestion worker (two writer) |
| `document_texts` | Full extracted text per document (for query-time passage context). | `document_id` (PK, FK → documents), `full_text`, `page_boundaries` (jsonb), `char_count`, parse-cache stamps `parsed_content_hash` / `parse_backend` / `parse_model` (nullable; see the parse stage) | Worker (parse stage, `batch_parse.py`) |
| `document_summaries` | Per-language summaries (long/short). | `(document_id, language, kind)` composite PK, `text`, `source`, `model_version` | Migration script (CSV seed) + worker (summarize stage) |
| `document_chunks` | Retrieval units (text chunks + embeddings). One row per chunk or summary node. | `id` (uuid PK), `document_id` (FK), `legacy_chunk_id` (unique, e.g. `2021_doc_chunk_0`), `chunk_index`, `unit_type` (`text`\|`summary`), `text`, `node_metadata` (jsonb, full legacy metadata verbatim), `embedding` (vector), `embedding_model`, `dimension`, `sparse` (sparsevec — BM25 impact vectors, the live keyword lane; populated by `scripts/build_sparse_keyword.py` backfill and the worker embed stage), `corpus_order` | Worker (embed stage) + backfill scripts |
| `tags` | Controlled vocabulary. Taxonomy v1. | `id` (uuid PK), `facet`, `value_id`, `taxonomy_version` | App tier / migration script |
| `document_tags` | Many-to-many docs↔tags with provenance. | `(document_id, tag_id)` composite PK, `source`, `confidence`, `status` | App tier / migration script |
| `collections` | Curatorial containers. | `id`, `name`, `slug` (unique), `language_policy` (jsonb), `embedding_model_version` | App tier / migration script |
| `document_collections` | Many-to-many docs↔collections. | `(document_id, collection_id)` composite PK, `added_by`, `added_at` | App tier / migration script |
| `ingestion_jobs` | Durable ingestion job queue (Phase 1 worker). | `id`, `document_id`, `stage`, `status`, `error`, `attempts`, `model_versions` | App tier |
| `users` | Admin users (Phase 2 admin UI). | `id`, `username` (unique), `password_hash`, `role` (`admin`\|`editor`), `active` | App tier |
| `audit_log` | Append-only mutation log. | `id` (bigserial PK), `actor_user_id`, `source`, `action`, `entity_type`, `entity_id`, `before`/`after` jsonb | App tier / migration script |

Notable DDL details:
- `CREATE EXTENSION IF NOT EXISTS vector` and `uuid-ossp` in the first migration.
- HNSW indexes on `document_chunks.embedding` — two partial indexes, one per model (`WHERE embedding_model = 'text-embedding-3-small'` and, since migration `1783454000000`, `WHERE embedding_model = 'cohere-embed-v4'`) so both models coexist through the embed cutover window; `ef_search` set to 1000 at query time for near-exact recall at this corpus size. Migration `1784815300000` retires the 3-small index, but **conditionally**: it drops only where the corpus holds zero `text-embedding-3-small` rows and otherwise no-ops with a `NOTICE`. qa completed the cohere cutover 2026-07-23 and drops it; production has NOT cut over and keeps it, since an unconditional drop there would strip the index serving its live dense lane. Re-running after the production cutover completes the retirement.
- Index on `document_chunks.corpus_order` for efficient ordered boot load.
- No entity maps `document_chunks` or `document_texts` — vector columns are not TypeORM-native; DDL lives in the migration only.
- `document_chunks` declares `unit_number`, `section_path`, `caption` and `structured` (all nullable). Nothing writes them — they were speculative columns in the initial migration, always NULL. `page` and `node_metadata` carry the real per-chunk locality.

---

## 4. Document lifecycle

Statuses: `draft → searchable → withdrawn` (plus `processing`, `needs_review`, `error` for the Phase 1 ingestion worker).

Phase 0 migration sets all migrated documents directly to `searchable` (bypassing the ingestion pipeline).

### Retrieval filtering — operational gotcha

All retrieval queries in `pg_store.py` filter `WHERE d.status = 'searchable'`. This means:

- **Dense lane (pgvector):** withdrawing a document (`UPDATE documents SET status='withdrawn'`) removes it from the next query immediately — the SQL filter excludes it per-query.
- **Keyword lane (`KEYWORD_BACKEND=sparse`, default since 2026-06-11):** BM25 impact vectors are stored in `document_chunks.sparse` and filtered per-query with `WHERE status='searchable'`. Withdraw and promote operations take effect on the next query with no operational step required.

**Operational implication (default sparse backend):** no manual action needed after lifecycle changes — both lanes filter per-query.

**Legacy memory backend note:** with `KEYWORD_BACKEND=memory`, the old staleness behavior returns. The BM25 index is hydrated at boot or `/reindex`; after a withdrawal, the in-memory index still holds those chunks until `/reindex` is called or the service restarts. A manual `POST /reindex` is required after any lifecycle change.

**Frozen stats refresh:** under the sparse backend, new documents are weighted at embed time using IDF/avgdl statistics frozen by the last `build_sparse_keyword.py` run (tokens unseen at freeze time enter the vocab with `df=1`, i.e. maximal IDF, until the next refresh). Re-run that script after bulk corpus changes to refresh keyword statistics. The script covers **all** document statuses (not just searchable), is idempotent and transactional, and **the ingestion worker must be idle while it runs** (a concurrent embed stage races the vocab/stats writes). This is never required for lifecycle correctness (promote/withdraw) — only for accurate weighting of newly ingested documents.

**Pre-backfill edge case:** a document ingested before `build_sparse_keyword.py` has ever run (e.g. during an initial cutover window) gets `sparse = NULL` chunks — absent from keyword-lane results (dense lane unaffected) until the next backfill run. The sparse-mode boot guard refuses to start against a fully unpopulated corpus, so this only arises for documents added mid-cutover.

---

## 5. Retrieval backends

Switched by `RETRIEVAL_BACKEND` env var in `search-service/app/config.py`.

| Backend | Value | Boot behavior | Dense lane | BM25 lane |
|---|---|---|---|---|
| Legacy | `legacy` (default) | Parses CSV + PDFs, builds in-memory indexes (cached; ~30 min cold) | LlamaIndex `VectorStoreIndex` in-memory | `BM25Retriever` over in-memory nodes |
| Postgres | `postgres` | Reads `document_chunks` from Postgres (seconds; no OpenAI calls) | `PgVectorRetriever` (SQL per query, pgvector HNSW) | See keyword lane below |

Both backends serve the same frozen `/query` contract (`QueryRequest`/`QueryResponse` in `search-service/app/main.py`). The `/reindex` endpoint re-runs the active boot path (re-reads Postgres in postgres mode; re-parses CSV in legacy mode).

`CATALOG_SOURCE=postgres` (app tier, the default) switches `/api/catalog` from reading the CSV to reading Postgres.

**Catalog payload (issues #305/#306, 2026-07-29).** Each item keeps the legacy CSV envelope `{file_path, metadata: <json string>, summary}` for backward compatibility, and adds `meta.dms` — 16 keys (`src/db/queries/getCatalogItems.ts`): `doc_id` (= `external_id`), the twelve first-class `documents` columns (`title`, `title_en`, `authors`, `year_published`, `date_published`, `publication_title`, `article_type`, `wri_primary_office`, `doi`, `url`, `language`, `languages`), and three summary fields — `summary_en`, `summary_native`, `short_summary_en` from `document_summaries`, with `meta.summary`/`short_summary` (CSV) as fallback. See §13.8 for which surface to read when. **`meta.dms` is authoritative; `meta.metadata` is a CSV-import artefact that ingest never maintains.** The research UI reads it through `normalizeCatalogRow` → `CatalogRow` in `src/app/utils/utils.tsx`, and `buildCatalogIndex` keys documents by `external_id` so `matchCatalogRow` matches `/query`'s `metadata.doc_id` exactly instead of guessing from filenames and titles.

This matters because `document_chunks.node_metadata` — and therefore every field `/query` returns — is built from `source_metadata` at embed time (`worker/stages/embed.py`). For worker-ingested documents that jsonb is sparse or absent, which is why the UI rendered "Unknown author", blank years and blank summaries; and where it does exist it is stale (pre-#303 bilingual titles, and three English documents whose CSV `languages` says `Chinese`). Any new UI metadata field must come from `meta.dms`, never from `meta.metadata` and never from the `/query` chunk metadata. `meta.dms.url` is deliberately NOT wired into `urlFrom` — it is the publication's landing page, while the Open-document and preview-iframe consumers need the in-app `/api/pdf` route.

**Keyword lane** (`RETRIEVAL_BACKEND=postgres` only) — controlled by `KEYWORD_BACKEND`:

| Value | Boot behavior | Query behavior |
|---|---|---|
| `sparse` (default) | No BM25 build; sparse vectors already in `document_chunks.sparse` | Per-query SQL with `WHERE status='searchable'` filter; requires `build_sparse_keyword.py` to have run |
| `memory` | Hydrates `BM25Retriever` from Postgres chunk rows at boot or `/reindex` | In-memory lookup; stale until next boot or `/reindex` |

Under `KEYWORD_BACKEND=sparse`, the `/reindex` endpoint no longer rebuilds the BM25 index. It refreshes in-memory passage-context texts and metadata (build-then-swap, ~11 s) used for answer synthesis — the admin promote route calls it on every flip to `searchable`, the worker publish stage calls it only when restoring a re-ingested previously-searchable doc, and the judge stage calls it when it promotes (retrying once on `409 already_running`; issue #310 removed the worker's own auto-publish path, which is now the judge stage's alone).

**English handles (`SPARSE_EN_HANDLES`, default `false` — cross-lingual, 2026-07-26):** when on, both sparse write sites (`scripts/build_sparse_keyword.py` and the worker embed stage) append English handle text to the **sparse tokenization string only** for `language != 'en'` docs: `documents.title_en` per chunk (skipped when it equals the indexed title after normalization — most zh docs) plus the curated English `long` summary on the summary chunk. Dense embeddings, stored chunk text, `node_metadata`, and `/query` are untouched; nothing on the query path reads the flag. The flag must be set consistently in the backfill shell AND the ingestion-worker env (two deploy surfaces) or the next re-ingest strips the handles. Rollback: flag off + one rebuild restores byte-identical sparse vectors (`keyword_vocab` keeps residual zero-weight rows — harmless). `scripts/sparse_parity_check.py` refuses to run flag-on (stored vectors intentionally diverge from raw-text BM25). Gate record: `docs/plans/2026-07-26-sparse-en-handles-gate-results.md`; design: `docs/plans/2026-07-26-sparse-lane-english-handles-design.md`.

`GET /health` reports the active backends — `keyword_backend` and `retrieval_backend` fields — alongside the index-readiness flags; the eval runners read these to stamp their reports.

---

## 6. Tagging — taxonomy v1

Seeded by `search-service/scripts/migrate_csv_to_postgres.py` from the legacy CSV fields. No LLM classification in Phase 0.

| Facet | Source CSV key |
|---|---|
| `program` | `wri_programs` |
| `office` | `wri_primary_office` |
| `topic` | `Sub-tag` |
| `doc_type` | `article_type` |

All seeded tags have `source='external'`, `status='accepted'`, `confidence=1.0`, `taxonomy_version='v1'`. Tag values are the raw CSV strings (not normalized). Deduplication is by `(facet, value_id, taxonomy_version)` unique constraint; one tag row per unique value, shared across documents.

**Two facets are not CSV-seeded** and are absent from the table above: `topic` is now a curated tree with aliases and descriptions (seeded from the WRI keyword file, managed in the admin UI — [admin-guide.md](admin-guide.md) §2), and `geography` (7 continents + 195 countries as a `parent_tag_id` tree, migration `1787251200000`) is classify-only. Canonical facet list and the `topic`/`geography` retrieve-then-classify split: `src/app/admin/tags/page.tsx:23` and `search-service/worker/stages/embed_tags.py` (`EMBEDDED_FACETS`). Phase 1 did ship LLM classification (`source='llm'`, §10.4); tag values are still not normalized.

---

## 7. Known data caveats

### Language coverage

At migration time (2026-06) the corpus was 169 documents — it has grown since (201 searchable on QA as of 2026-09-10, see the author-format section), so treat the counts below as a snapshot of the CSV import, not a live figure. Language distribution from the migration (as mapped by `LANGUAGE_MAP` in the migration script):

| Language | Code | Count |
|---|---|---|
| English | `en` | 136 |
| Chinese | `zh` | 19 |
| Spanish | `es` | 10 |
| Portuguese | `pt` | 4 |

**2 documents are labeled "Bahasa" in the CSV.** "Bahasa" (Indonesian) is not in the design's target language set (EN/ES/ZH/PT) and is not in `LANGUAGE_MAP`. The migration script logs a warning (`! unmapped language labels ['bahasa']`) and defaults these documents to `language='en'`. They are indexed as English. Phase 1 should address Indonesian explicitly or gate on language detection.

### Summary coverage

As migrated, all 169 documents have both `long` and `short` rows in `document_summaries` and a summary chunk in `document_chunks` (`unit_type='summary'`, `chunk_index=-1`) — verified 169/169 at migration time. Note for future imports: a document with an empty `summary` field gets no `long` summary row and no summary chunk (the migration script and node builder both skip it).

---

## 8. Retrieval parity status

Full results are recorded in `docs/plans/2026-06-09-phase0-store-and-migration-plan.md` (Task 10, "Parity results" subsection).

**Summary (2026-06-10):** PASS with caveats. Cite-mode precision/F1 essentially equal; cite recall +1.5 points. Answer doc-level F1 improved (+2.1). Answer chunk-adjacent F1 −2.4 points (just past the ±2 design gate). Top-20 overlap 0.940 (threshold 0.95, exit 1 on the comparison script). Two rank-1 near-ties swapped (q7, q10 — same two docs, positions 1↔2).

Root cause: residual divergence is confined to marginal documents at the reranker logit floor and near-tie positions. Dense and BM25 lanes are individually deterministic and sequence-identical when `corpus_order` is respected. Both backends are PASS on the core design gate (§14.5): overall metrics equal-or-better, no systematic retrieval regression.

Flagged for the retrieval workstream: chunk-adjacent F1 −2.4, q2 single-doc recall dip, top-20 overlap sensitivity at margins.

Eval provenance note: eval reports are now identity-stamped (run label + the service's `keyword_backend`/`retrieval_backend` read from `/health`), and per-query checkpoints carry an identity (golden-set hash + service backend + label) — resuming a checkpoint under a different identity is rejected rather than silently mixing runs. Baselines drift with the corpus — compare against a fresh same-day baseline, not historical numbers.

---

## 9. Phase 1 prediction corrections

The original Phase 1 prediction in this section was partially wrong. Actual outcomes:

- **Sparse lane (`document_chunks.sparse`):** NOT populated in Phase 1. The sparse/BGE-M3 swap is a separate eval-gated track, deferred pending bake-off results. BM25 remains in-memory.
  **Superseded 2026-06-11:** the keyword-lane workstream replaced the in-memory BM25 with Postgres-resident BM25 impact vectors in `document_chunks.sparse` (`KEYWORD_BACKEND=sparse` default; eval gate PASS). See §5 and the design note `docs/plans/2026-06-11-keyword-lane-replacement-design-note.md`. The BGE-M3 question stays open — it would reuse the same column.
- **GROBID / layout parser:** NOT adopted in Phase 1. PDFReader (LlamaIndex) was retained as the single parser.
  **Superseded 2026-07-22:** the parse bake-off (`docs/plans/2026-07-22-parse-bakeoff-phase0-results.md`, ratified) selected **Mistral OCR** as the Phase C parser behind the `PARSE_BACKEND` flag. GROBID remains not adopted.

  **Updated 2026-07-23 (Phase D executed):** the qa worker runs `PARSE_BACKEND=mistral`, and the full qa corpus was re-parsed — **168/168 docs are Mistral-parsed**, zero pypdf, zero `/gid` glyph garbage. The *code* default stays `pypdf` on purpose: flipping it would hard-fail every ingest wherever `MISTRAL_API_KEY` is absent (`worker/stages/parse.py` raises without it), so the backend is selected per-environment by worker env, not by a code default. pypdf remains permanently as the validation oracle. Production has not been re-parsed.
- **What did ship:** the queue-driven ingestion worker (`ingestion_jobs` activated), LLM auto-tagging (`source='llm'`), generated `document_summaries` for all languages including Indonesian, and the `RETRIEVAL_BACKEND=postgres` dense lane for new chunks. See §10 below.

---

## 10. Phase 1 — Ingestion + classification (as built)

### 10.1 Overview

Phase 1 ships a persistent ingestion worker (`search-service/worker/`) that drives every new document through a seven-stage pipeline: parse → language → summarize → classify → embed → publish → judge (`STAGE_ORDER` in `search-service/worker/stages/__init__.py`). Two intake paths feed it: S3/local file drop and a CSV import API.

### 10.2 Intake paths

**Intake A — S3/local file drop**

The worker watches `INTAKE_S3_PREFIX` (default `intake/`) on `DOCUMENTS_S3_BUCKET`. For each PDF found:

1. Compute SHA-256 content hash.
2. If a document with that hash already exists: write an `audit_log` row (`action='duplicate_skipped'`) and remove the object from the intake prefix. No new job is created.
3. Otherwise: insert a `documents` row (`status='draft'`, `external_id=filename minus .pdf`, `content_hash` stored), create a queued `ingestion_jobs` row, write an `audit_log` row (`action='registered'`), and move the object to the `documents/` prefix.

Re-ingest semantics: dropping a file whose `external_id` already exists (different content hash) re-enqueues the existing document row; chunks are replaced atomically by the embed stage; `content_hash` is updated.

Local-dev mode: set `INTAKE_LOCAL_DIR` (e.g. `./intake`). Files are moved to a sibling `documents/` directory instead of S3.

**Intake B — CSV import API**

`POST /api/import-documents` body `{rows: [{file_path, metadata, summary}], dryRun?}`.

Seed semantics: insert new `documents` rows (status `draft`) or fill ONLY currently-NULL columns on existing docs (never clobbers existing values). Column mapping mirrors the Phase 0 migration script (`LANGUAGE_MAP` extended with `bahasa→id`). Creates queued `ingestion_jobs` rows (skipped if an open job already exists for that document). Writes one `audit_log` row per call. `dryRun: true` returns per-row decisions without writing.

### 10.3 Job model and retry semantics

`ingestion_jobs` columns: `id`, `document_id`, `stage` (last completed stage), `status`, `error`, `attempts`, `model_versions`.

Status machine:

```
queued → running → queued (next stage) → … → done | needs_review | error
```

- The worker polls with `SELECT … FOR UPDATE SKIP LOCKED ORDER BY created_at` (oldest first).
- On stage success: `stage` is updated to the completed stage, `status` reset to `queued` for the next stage (or `done` after judge, the last stage).
- On stage failure: same stage is requeued with `attempts+1`. After `WORKER_MAX_ATTEMPTS` (default 3) failures the job moves to `status='error'`.
- `--once` flag: runs one intake sweep and one job-stage step, then exits. Useful for local iteration and smoke tests (run repeatedly until the job reaches `done`).
- Stale-job reaper: each poll cycle requeues `running` jobs idle longer than `worker_reap_minutes` (default 15) — recovers jobs orphaned by a worker crash or deploy-time task replacement.

### 10.4 Stage pipeline

| Stage | What it does |
|---|---|
| **parse** | Dispatches on `PARSE_BACKEND` — `pypdf` (default — PDFReader/LlamaIndex text layer, the validation oracle) or `sonnet` (Claude Sonnet 5.5 via OpenRouter, one page per request under `worker/parsing/policy.py` policy `p4`). `PARSE_BACKEND` is a validated Literal: any other value fails at worker startup (before 2026-12 an unknown value silently fell through to pypdf). Mistral OCR — the ratified Phase C parser of 2026-07 — has been removed; its rows live on as data (see the re-use rule below). Selected per-environment via worker env. Deployment intent: production uses `sonnet` with the WRI org OpenRouter key; qa uses `pypdf` until that key exists. Writes `document_texts` (`full_text`, `page_boundaries`). Sets document `status='processing'`. Falls back to title+summary text for CSV-imported docs with no associated file. If no text can be extracted at all, advances to `needs_review`. Also runs one structured-output LLM call that extracts `title`, `title_en`, `authors`, `doi`, `year_published`, `article_type`, `wri_primary_office`, each written under the `metadata_source` provenance guard (overwrite only when NULL/`llm`). Since issue #303 this stage owns the `title`/`title_en` pair: `title` is the native-language title **alone** and `title_en` the document's own English title when the cover carries one, else a translation — asking for a single "title" returned bilingual covers concatenated into both columns.<br><br>Author names are returned as structured family/given-name parts, transliterated to Latin script, and deterministically stored as `Family, Given` entries separated by semicolons; organization and single-name authors are preserved without an invented comma. `date_published` and `publication_title` are not parse-stage model fields. **Parse cache:** each write stamps `document_texts.parsed_content_hash` / `parse_backend` / `parse_model` (pypdf leaves the model empty; sonnet stamps `parse_model='<model>+<policy>'`, e.g. `claude-sonnet-5-5+p4`). On a later run the stored text is RE-USED when `parsed_content_hash == content_hash` **and** the row came from a model parser (`mistral` or `sonnet`, whatever model/version/policy) or from the current backend — the hit KEEPS the row's original `parse_backend`/`parse_model`, so Mistral-era text stays labelled `mistral`. The hit skips the S3 download and the parse call; metadata extraction and every downstream stage still run, so prompt-tuning re-ingests re-run the cheap stages only. Misses on changed bytes, a NULL stamp (all pre-migration rows — that is what makes the migration behavior-neutral — and CSV-era rows with NULL `content_hash`), empty text, pypdf text under a model backend, or `FORCE_REPARSE=true`. Changing `parse_model`/policy in config does NOT invalidate stored text — re-parsing is deliberate: `reingest_all --ids <id>… --reparse` (clears those documents' `parsed_content_hash`) for one document or a set, `FORCE_REPARSE=true` for the worker as a whole.<br><br>**Sonnet page policy (`p4`, `worker/parsing/policy.py`):** the source PDF is split into pages and each is sent as its own one-page OpenRouter request, page-parallel with `PARSE_CONCURRENCY=8` (`parse_concurrency`). A page with no text, no XObject and a content stream ≤ 64 bytes is emitted blank rather than sent. A page whose single-page PDF exceeds `MAX_PAGE_PDF_BYTES` (22 MB) is sent as a rendered JPEG instead (long edge 2000 px) — there is no document-size cap and no shrink/split path (the Mistral-era Ghostscript shrink and page-range split are gone; the admin upload route's `MAX_FILE_BYTES` still applies at the door). Each page's outcome is stored as it arrives, and a page the ladder cannot settle falls back to its own text layer (`status='fallback'`) rather than failing the document. HTML-table output gets one retry, then the page is kept with a warning. Every response's served model AND provider are checked exactly against config, and `check_parse_config` refuses to start the worker with a missing `OPENROUTER_API_KEY` or a `parse_model`/`parse_openrouter_model` mismatch. |
| **language** | langdetect; supported set: `{en, es, zh, pt, id, fr, ru, hi}` (Indonesian added in Phase 1; French, Russian and Hindi added 2026-12). Unsupported languages fall back to `en`. Long docs vote across head/middle/late windows (2026-07-22): WRI zh/es/pt reports open with English cover pages, and a head-only sample flipped `documents.language` to `en` on re-ingest. |
| **summarize** | Generates native-language + English long/short summaries via the worker's `worker_llm_model` (`gpt-6-luna`), `source='generated'`. Skips rows that already exist (including CSV-seeded `source='external'` rows). Also a **fallback** writer of `title_en`, for documents the parse extraction never reached (CSV rows with no PDF; extraction-call failures) — it fires only when `title_en` is still blank: English docs get `= title`, non-English docs an LLM translation. Provenance-guarded via `metadata_source->>'title_en'` (overwrite only when NULL/`llm`; never `human`/`external`). Since issue #303 the parse stage owns the `title`/`title_en` pair and refreshes both together on re-ingest, so they never drift. |
| **classify** | LLM classification uses embedded topic candidates plus the complete v1 vocabularies for the other facets. Topic results are corrective: after a successful call the worker deduplicates at most five selections, deletes stale LLM-owned topic assignments, and refreshes selected LLM confidence/status/model fields. It never updates or deletes `source='human'` or `source='external'` rows. `status='accepted'` when confidence ≥ `TAG_CONFIDENCE_ACCEPT` (default 0.7), otherwise `suggested`. |
| **embed** | Phase 0-identical chunking *parameters* (SimpleNodeParser 400/80 + summary node, legacy chunk id format). Dense model is model-aware since multilingual-v3 B1: `EMBEDDING_MODEL` selects `cohere-embed-v4` (Bedrock, the default and post-2026-07-22-cutover state) or `text-embedding-3-small` (OpenAI, rollback path); rows record `embedding_model`/`dimension`. Note: chunk *metadata* diverges from the Phase-0 migration in title source (worker uses `Publication Title` fallback, matching `indexing.build_nodes`; the migration used `Article Title`), authors (worker stores full, not truncated to 100), and `file_path` (worker stores the CSV `file_path`, not `s3_key`). `corpus_order` appended after the current global max (advisory lock for concurrency). Re-ingest deletes prior chunks first. Dense encoding is **paced** against `BEDROCK_EMBED_TPM` (default 150k, the on-demand embed-v4 bucket) — a single large document can exceed the bucket on its own (sample hindi document: 560 chunks = 252,058 billed tokens), so retries alone cannot save it; pacing makes the document take longer instead of erroring the job. Each call reserves a conservative pre-send estimate (cl100k_base × 1.25, from llama-index's bundled tiktoken cache) atomically under the window lock, then reconciles the reservation with the real billed count from the response header — so concurrent callers (the worker's reclassification ThreadPoolExecutor) cannot both pass the check and overshoot. A batch whose estimate exceeds the whole budget is split before sending (the batch cap is by text count, not tokens, so a 96-text batch can exceed 150k tokens; the pacer cannot wait out a batch larger than the window). Pacing lives in `_invoke`, so `embed_one` (tag/classify) shares the window; `embed_query` records but never blocks a request. Chinese text and summaries are OpenCC t2s-normalized in chunks only (`document_texts` retains original); page boundaries are recomputed on the Simplified text to avoid OpenCC length-change drift. Also writes sparse keyword vectors under the frozen corpus stats (new tokens get `df=1`); a token_id headroom guard **warns at 80% of `SPARSE_DIM`** and raises a clear error at the cap (run `build_sparse_keyword.py` or migrate the dimension). **After any BULK re-ingest, `scripts/build_sparse_keyword.py` must be re-run before any threshold derivation**: the stage assigns brand-new tokens `lucene_idf(1, n_chunks)` from the FROZEN `keyword_corpus_stats`, so a bulk run leaves both `n_chunks`/`avgdl` and the new tokens' IDF drifted from the real corpus. (Phase D 2026-07-23: stats were stale at 30,435 vs an actual 27,878 until rebuilt; vocab grew 190,070 -> 233,936.) If `keyword_corpus_stats` is missing (backfill never ran), it writes `NULL` sparse with a warning. When `SPARSE_EN_HANDLES=true`, English handle text (title_en per chunk; English long summary on the summary chunk) is appended to the sparse tokenization string only for non-EN docs — dense content and stored text are untouched (see §5). |
| **publish** | Computes `extraction_confidence = 0.4·density + 0.3·(language supported) + 0.3·(chunks>0)` where density = `min(chars_per_page / QUALITY_MIN_CHARS_PER_PAGE, 1)` (`QUALITY_MIN_CHARS_PER_PAGE` default 200). Publish itself **never promotes a new document** (issue #310): it parks at `needs_review` regardless of score (the job additionally parks in the review state only when `< 0.7`, so extraction concerns stay distinguishable from routine pending review); the next stage, judge, may promote it, and the admin promote route always can. Exception — **re-ingest of an already-promoted doc**: parse records the pre-ingest status on the job (`ingestion_jobs.prior_status`, first write per job wins; a new job for a doc an errored job left `processing` inherits the newest earlier job's recorded status, #563), and publish restores `prior_status='searchable'` docs to `searchable` when the score passes 0.7 (so `reingest_all` doesn't unpublish the corpus); a restore fires the same best-effort `POST SEARCH_SERVICE_URL/reindex` (one retry on `409 already_running`) as the promote route, because the live doc's chunks changed. A degraded re-parse (`< 0.7`) refuses the restore and parks. Withdrawn docs are never touched. |
| **judge** | Metadata judge — runs after publish and only touches documents publish left at `needs_review` with `extraction_confidence >= 0.7` (a poor parse always waits for a person). One OpenRouter Decisions call asks `judge_model` (`cloudflare/clef-flash`) one Noul per judged field — `title`, `title_en`, `authors`, `doi` — plus an absence Noul for each field that is empty; `score` is the weakest field's probability. At or above `judge_threshold` (0.7) with `judge_autopromote` on, the document becomes `searchable` with `verified_by='judge'`, audited `source='judge'`, and the passage context is refreshed as by a human promote. Fields whose `metadata_source` is `human`/`external` are never asked; `year_published`, `article_type` and `wri_primary_office` are recorded as `"not judged"` and left to a person. Never fails the job, never demotes. See §10.5. |

### Page store and nightly parse batch (2026-12)

The sonnet parser works page by page through `parse_pages` (one row per non-blank
page of one source file, keyed by content hash). Real time and the nightly batch
both fill it; a recovery ladder (`worker/parsing/ladder.py`) finishes every page
the same way: PDF → image when a page is over 22MB → a larger budget on `length`
→ the page's own text layer. Outages and credit
errors never fall back; they fail the stage, and finished pages are kept.

Jobs carry `parse_mode` (`nightly` default, `immediate`). A nightly parse with
pages left defers: the job goes back to `queued` with `awaiting_batch=true` and
the claim skips it. At midnight US Eastern the worker submits those pages as an
OpenRouter batch (`parse_batches`); every 10 minutes it collects finished
batches and clears `awaiting_batch` for documents with nothing left in flight.
A batch not back within 30 hours, a failed submit, and any failed batch item
send their pages to real time; nothing waits a second night except pages held
by the nightly page or byte cap.
`PARSE_BATCH_ENABLED=false` makes nightly behave as immediate.

`document_texts.parse_notes` lists pages that took the image or fallback
path, or scored low on numbers kept (flag-only; nothing is retried on it).

### 10.5 Document lifecycle update

```
draft → processing (set by parse) → needs_review → searchable (judge promote, or human promote)
                                          ↑              │
                      error (job exhausted retries)      └─ re-ingest: processing → searchable
                                                            (restored, score ≥ 0.7) | needs_review
```

Phase 0 migration set all existing documents directly to `searchable` (bypassing the pipeline). Since issue #310 the worker no longer auto-publishes on ingest quality alone: a newly ingested document waits in `needs_review` until the metadata judge promotes it (see "Metadata judge" below) or a human does. Publish itself only ever restores a re-ingested previously-searchable document to `searchable` (see the publish stage row above).

`needs_review` documents are excluded from retrieval (`status='searchable'` filter in all retrieval SQL). To review and promote:

```sql
-- List documents needing review (with job error if any):
SELECT d.id, d.external_id, d.title, j.error, j.attempts
FROM documents d
JOIN ingestion_jobs j ON j.document_id = d.id
WHERE d.status = 'needs_review'
ORDER BY d.created_at;

-- Promote after manual review:
UPDATE documents SET status = 'searchable' WHERE id = '<uuid>';
```

A review UI shipped in Phase 2; see §11 below.

### Metadata judge (2026-12)

After `publish`, the `judge` stage asks a System One decision model
(`judge_model`, via OpenRouter's Decisions API on the WRI key) one Noul per
judged field — title, English title, authors, DOI — plus an absence Noul for each
of those fields that is empty. It reads the document's own text, the same
12,000-character window the extractor read (`judge_text_chars`), with PII
redacted (emails, phone numbers, card-like digit runs, SSNs, IPs) because
OpenRouter's guardrail blocks requests carrying them. `score` = the weakest
field's probability. A `needs_review` document with a clean parse
(extraction_confidence >= 0.7) and `score >= judge_threshold` becomes
`searchable` with `verified_by='judge'`, audited `source='judge'`. Fields with
`human`/`external` provenance are not asked; `year_published`, `article_type`
and `wri_primary_office` are recorded as `"not judged"` and left to a person.
Every run appends to `metadata_judgments` (one row per run, error or verdict).
Judge-promoted documents are listed on the review page until a person confirms
or edits them, and a person's edit, a Confirm, or a catalogue CSV import clears
the marker (`verified_by='human'`). Threshold calibration:
`worker/judge_calibrate.py`, results in `evaluation/judge/`. Backfill:
`python -m worker.judge_backlog [--apply]` in the worker container. Spec:
`docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md`.

### 10.6 Worker env vars

| Var | Default | Purpose |
|---|---|---|
| `WORKER_LLM_MODEL` | unset (config default `gpt-6-luna`) | LLM used for summarize and classify stages; the default lives in `search-service/app/config.py` |
| `WORKER_POLL_SECONDS` | `10` | Seconds between intake sweeps when running in continuous mode |
| `WORKER_MAX_ATTEMPTS` | `3` | Max stage attempts before job status → `error` |
| `WORKER_REAP_MINUTES` | `15` | Stale-job reaper threshold: `running` jobs idle longer than this are requeued |
| `INTAKE_S3_PREFIX` | `intake/` | S3 prefix the worker watches for new PDFs, and the upload route writes to. Deployed envs share one bucket, so each sets its own, non-overlapping value in its tfvars on both app and worker (production `intake/`, qa `qa-intake/`); a worker takes every file under its prefix |
| `INTAKE_LOCAL_DIR` | — | Local directory for intake in dev mode (e.g. `./intake`) |
| `DOCUMENTS_S3_BUCKET` | — | S3 bucket for both intake and document storage |
| `DOCUMENTS_S3_PREFIX` | — | S3 prefix for stored documents |
| `TAG_CONFIDENCE_ACCEPT` | `0.7` | LLM tag confidence threshold for `accepted` vs `suggested` |
| `TAG_CANDIDATE_TOP_N` | `20` | Nearest embedded v1 topic candidates offered to the classifier |
| `TAG_RECLASSIFY_CONCURRENCY` | `4` | Maximum independently claimed reclassification jobs processed per poll tick |
| `TAG_EMBED_BATCH_SIZE` | `100` | Topic embeddings processed per maintenance batch |
| `CLASSIFY_TOPIC_ONLY` | `false` | Restrict an ordinary classify run to the topic facet; reclassification jobs are topic-only regardless |
| `RECLASSIFY_POLL_FIRST` | `true` | Poll reclassification before ingestion after topic-embedding maintenance |
| `QUALITY_MIN_CHARS_PER_PAGE` | `200` | Chars/page baseline for extraction_confidence density term |
| `JUDGE_MODEL` | unset (config default `cloudflare/clef-flash`) | Model the judge stage asks (OpenRouter Decisions API); calibrated in `evaluation/judge/` |
| `JUDGE_THRESHOLD` | `0.7` | Judge score at or above which a clean `needs_review` document is promoted; calibrated against `judge_model` |
| `JUDGE_AUTOPROMOTE` | `true` | `false` scores and records to `metadata_judgments` but never promotes (kill switch) |
| `JUDGE_TEXT_CHARS` | `12000` | Characters of redacted document text the judge reads — the same window the extractor read |
| `SPARSE_EN_HANDLES` | `false` | English handles into sparse weights for non-EN docs (embed stage; must match the backfill's setting — see §5) |
| `SEARCH_SERVICE_URL` | — | Used by the publish and judge stages to trigger `/reindex` |
| `OPENAI_API_KEY` | — | Required for summarize and embed stages |
| `DATABASE_URL` | — | Postgres connection string |
| `PARSE_PYPDF_STREAM_BUDGET` | `20000000` | pypdf content-stream parsing budget (tokens per stream). Raise if parse fails with `LimitReachedError: Reached maximum number of tokens per stream.` |
| `FORCE_REPARSE` | `false` | Bypass the parse cache and re-parse every document (see the parse stage; for one document or a set use `reingest_all --ids … --reparse`) |

Every worker tick performs missing/stale topic-embedding maintenance before it
claims reclassification jobs. With `RECLASSIFY_POLL_FIRST=true`, it then claims
up to `TAG_RECLASSIFY_CONCURRENCY` jobs before checking ingestion. A failed
embedding sweep is logged and isolated from ingestion, while a topic-only job
with no usable candidate embeddings fails for retry instead of being marked
done. `FOR UPDATE SKIP LOCKED` remains the arbiter across threads and replicas.

### 10.6b One-time batch re-parse (`scripts/batch_parse.py`)

Gated ops script that rebuilds an environment's existing documents through the
Anthropic Message Batches API (half the per-token price of the worker's
OpenRouter path). **Not for prompt-tuning re-ingests** — with the parse cache
those already make zero parser calls. It pays off for a one-time corpus
re-parse after a parser change.

It runs the same parse policy as the worker (`worker/parsing/policy.py`,
`pages.py`): same model, prompt, budget, effort, page split, blank rule and
validation. It writes `document_texts` stamped exactly as the worker stamps
them — `parse_backend='sonnet'`, `parse_model='<model>+<p4>'`,
`parsed_content_hash=<content_hash>` — and enqueues each document, so the
follow-up pipeline pass runs language→summarize→classify→embed→publish against
a guaranteed cache hit and never pays for a parser call twice.

Steps (resumable; state lives in a work directory outside the repo):
**plan** (select, download, split, estimate — read-only) → **submit** (send
every pending page; spends money) → **fetch** (wait for batches, store raw
results) → **retry** (resubmit errored/expired/failed pages) → **assemble**
(per-document text; list incomplete docs) → **load** (write texts + enqueue
re-ingest). `load` is a dry run unless `--apply`, and writes in groups of 20 by
default, waiting for each group's jobs to finish before the next. Every
DB-touching step refuses to run if the policy fingerprint changed since
`plan` — a run never mixes two policies.

The Anthropic SDK reads `ANTHROPIC_API_KEY` (or an `ant auth login` profile) —
never the worker's `OPENROUTER_API_KEY`. Never put the key in a file, a command
line, or this repository. See the script's docstring for the exact commands.

### 10.7 Taxonomy human-gate note

Taxonomy v1 started as the raw 18 CSV values seeded in Phase 0 (the `topic` facet is now a managed tree — [admin-guide.md](admin-guide.md) §2, and `geography` sits alongside it). A domain owner should curate facets and values before auto-tags are fully trusted in production. Until that curation happens, the `TAG_CONFIDENCE_ACCEPT=0.7` threshold governs which LLM tags are `accepted` vs `suggested`. `suggested` tags are stored but excluded from the default retrieval tag filter.

### 10.8 Deploy

The ingestion worker runs as a separate ECS service (`ingestion-worker`) using the same container image as the search-service, with command override `python -m worker.main`. It has no ALB or service-discovery endpoint; `desired_count=1`. The deploy workflows force-new-deployment for the worker alongside the other services.

CI (`pr-check.yml`) runs a `python-tests` job with a `pgvector/pgvector:pg16` service container and `REQUIRE_DB_TESTS=1` — the DB-dependent worker tests run for real against scratch databases (self-skipping is local-only behavior; in CI a missing DB fails loudly). See the runbook's [What CI runs](runbooks/phase0-cutover.md#what-ci-runs) for the exact module selection.

---

## 11. Phase 2 — Admin UI + review queue (as built)

### 11.1 Auth model

Authentication uses username/password against the existing `users` table. Passwords are stored as bcryptjs hashes (cost 12). On successful login a jose HS256 JWT is issued in an httpOnly `askwri_session` cookie (7-day TTL, `sameSite: lax`, `secure` in production). `SESSION_SECRET` must be at least 32 characters (set via the app-tier secret JSON — see runbook §"Admin UI — local dev").

An optional `ADMIN_API_TOKEN` bearer token acts as an admin identity for machine-to-machine calls (`source='system'`, `actor=NULL` in audit rows). This is the same token used by the ingestion worker for upload intake.

**Caveat:** The edge layer (`src/proxy.ts`) validates the JWT signature only (no DB call). However, every admin API handler underneath calls `requireIdentity`→`getIdentity`, which **re-fetches the user from the DB on every request** and rejects `active===false` immediately, re-deriving `role` from the DB. So deactivation takes effect on the **next API call** (near-immediate), not after the 7-day TTL. The 7-day TTL is only the hard ceiling if the user is never deactivated. A stolen cookie is revoked by deactivating the user.

### 11.2 Route protection

`src/proxy.ts` (Next.js 16 middleware) matches `/admin/:path*` and `/api/admin/:path*` and `/api/import-documents`. Page routes redirect unauthenticated requests to `/admin/login`; API routes return `401` JSON. Role checks (`admin` vs. `editor`) live in individual route handlers via `requireIdentity(req, 'admin'?)`.

### 11.3 Roles

| Role | Capabilities |
|---|---|
| `editor` | Review-queue promote, metadata edits, tag decisions (accept/reject/add human tags), collections CRUD and membership, taxonomy add, upload |
| `admin` | All editor capabilities plus withdraw, taxonomy value deletion, user management |

### 11.4 Page map

All pages are under `/admin`:

| Path | Purpose |
|---|---|
| `/admin/login` | Login form |
| `/admin/review` | Review queue: promote or re-ingest flagged documents |
| `/admin/documents` | Catalog with status/language/collection/search filters and bulk add-to-collection |
| `/admin/documents/[id]` | Document detail: metadata whitelist form, tags grouped by facet (accept/reject on suggested, add human tag), read-only summaries, lifecycle panel (promote/withdraw/re-ingest/Open PDF), collections panel |
| `/admin/collections` | List, create, rename collections |
| `/admin/tags` | Taxonomy list with counts; add value; delete unused (admin only) |
| `/admin/users` | User management (admin only) |
| `/admin/upload` | Multipart PDF intake → S3 `INTAKE_S3_PREFIX` or `INTAKE_LOCAL_DIR`; worker registers and deduplicates |

### 11.5 API map

All APIs are under `/api/admin`:

| Route | Notes |
|---|---|
| `POST /api/admin/auth/login` | Issues session cookie |
| `POST /api/admin/auth/logout` | Clears session cookie |
| `GET /api/admin/auth/me` | Returns current identity |
| `GET /api/admin/review-queue` | Documents at `needs_review` with job details |
| `GET /api/admin/documents` | Catalog list with filters (status/language/collection/tag/search); bulk add-to-collection via `POST /api/admin/collections/[id]/documents` |
| `GET/PATCH /api/admin/documents/[id]` | Fetch or update document metadata (whitelisted fields: title, titleEn, doi, authors, url, datePublished, language, yearPublished, publicationTitle, articleType, wriPrimaryOffice) |
| `POST /api/admin/documents/[id]/status` | Promote (`needs_review → searchable` only) or withdraw (`searchable → withdrawn`, admin-only) |
| `POST /api/admin/documents/[id]/reingest` | Re-queue for ingestion |
| `POST /api/admin/documents/[id]/tags` | Add a tag to a document |
| `PATCH /api/admin/documents/[id]/tags/[tagId]` | Accept or reject a suggested tag (flips `source` to `human`) |
| `DELETE /api/admin/documents/[id]/tags/[tagId]` | Remove a tag from a document |
| `PATCH /api/admin/documents/[id]/summaries` | Edit a single summary (language, kind, text); `source='human'` rows are protected |
| `GET /api/admin/documents/[id]/file` | Streams the PDF from S3 (via sanitized `s3_key`; withdrawn docs excluded) |
| `GET /api/admin/worker-health` | Worker liveness (`idle`/`processing`/`stale`), queue depth, intake backlog |
| `GET /api/admin/corpus-health` | Corpus health: counts by status/language, review-queue depth, missing renditions, missing `title_en`, low-confidence docs, worker status |
| `GET/POST /api/admin/tags` | List taxonomy values; add a new value |
| `DELETE /api/admin/tags/[id]` | Delete unused tag (admin only) |
| `PATCH /api/admin/tags/[id]` | Rename a tag value or facet (admin only) |
| `GET/POST /api/admin/topics` | List the v1 topic taxonomy or create a topic |
| `POST /api/admin/topics/import` | Preview/apply atomic topic CSV changes; optional reclassification is explicit |
| `POST /api/admin/topics/[id]/merge` | Guarded topic merge with assignment precedence and scoped queueing |
| `GET/POST /api/admin/topics/reclassify` | GET estimates eligible documents and cost; POST explicitly enqueues an all/scoped run or retries one run |
| `GET /api/admin/topics/reclassify/status` | Recent run counts and bounded document-level errors |
| `POST /api/admin/topics/embeddings/rebuild` | Mark missing/stale topic embeddings for worker maintenance |
| `GET/POST /api/admin/collections` | List or create collections |
| `PATCH /api/admin/collections/[id]` | Rename a collection (regenerates slug) |
| `POST/DELETE /api/admin/collections/[id]/documents` | Add or remove documents from a collection |
| `GET/POST /api/admin/users` | List or create users (admin only) |
| `PATCH /api/admin/users/[id]` | Update user (admin only; self-demote blocked; last-admin guard) |
| `POST /api/admin/intake` | Upload a PDF to the S3 intake queue |
| `POST /api/import-documents` | CSV bulk import (admin-only; creates `documents` rows + `ingestion_jobs`; `s3_key` validated) |

All mutating endpoints write `audit_log` rows (actor, `source: human|system`, action, entity type, before/after JSON snapshot).

### 11.6 Tag-decision provenance (Scope decision 7)

When an editor accepts or rejects a suggested LLM tag, the `document_tags` row has its `status` set to `accepted` or `rejected` **and** its `source` flipped to `'human'`. The prior row is preserved in the `audit_log` `before` snapshot. This means the ingestion worker's classify stage can never overwrite a human decision: the classify stage skips any row with `source='human'` or `source='external'`.

### 11.7 Lifecycle actions and /reindex

Promote (`needs_review → searchable`) and withdraw (`searchable → withdrawn`) are consistent on the next query under the default `KEYWORD_BACKEND=sparse` — both lanes filter `status='searchable'` per-query, so no reindex is needed for UI-driven or direct psql status changes.

The admin status route fires a **non-blocking, fire-and-forget** `POST /reindex` on promote (status → `searchable`) only — purely to refresh the service's in-memory passage-context texts; the API response has no `reindex` field, the route never awaits the call, and the UI shows no staleness notices (both retrieval lanes are already consistent per query). Withdraw fires nothing. The worker's publish stage calls `/reindex` for the same passage-text reason (with one retry on `409 already_running`; build-then-swap, seconds under sparse mode) — but since issue #310 only on the re-ingest restore path, the one case where it flips a doc to `searchable`. Under `KEYWORD_BACKEND=memory` (legacy path) `/reindex` also rebuilds the in-memory BM25 index, and a manual call after admin lifecycle changes is required for keyword-lane correctness in that mode (see §4).

### 11.8 Deferred

The following items were not built in Phase 2 (owner unassigned):

- Hard purge (permanent deletion of document rows and S3 objects)
- CSV/JSON export of catalog or audit log
- Corpus-health dashboard
- Audit-history UI (the `audit_log` table is populated; no read surface in the UI)
- Summary editing
- Per-collection bulk operations
- Taxonomy version bumps

### 11.9 Topic taxonomy operations

The topic manager is scoped to `facet='topic'` and `taxonomy_version='v1'`.
Reclassification is deliberately estimate-then-confirm: opening the dialog
performs `GET /api/admin/topics/reclassify?scope=all` (or `?tagId=<uuid>`),
which returns `{eligible, estCost}` without writing. Only the confirmed
`POST` with `{scope:'all'}` or `{tagId:'<uuid>'}` creates jobs. The estimate
uses $0.0008 per eligible document; the POST response reports the actual
enqueued count, cost, and generated run ID, so a changed queue cannot hide
behind the earlier estimate.

Run retry is targeted: `POST {retryRunId:'<uuid>'}` resets only error jobs in
that run, clears their errors and attempts, and preserves the run ID. Enqueue
and retry write transaction-bound `reclassify_enqueue` audits. The last
terminal job writes one system `reclassify_run` audit with total/done/error and
estimated cost. Rebuild requests write `tag_embeddings_rebuild`; the Python
worker remains the only writer of `tag_embeddings` rows.

## 12. Translation pairs (issue #325)

Some papers exist as both a non-English original and an official English translation,
catalogued as unrelated documents. Both were indexed, so one paper could occupy two
result slots and be cited twice. Translation pairs link the two so the **original is
the only cited/counted identity**; the English translation is a rendition.

### 12.1 Table and direction

`document_relations` holds directed edges:

| column | notes |
|---|---|
| `document_id` | FK → documents. The **translation** (rendition). |
| `related_document_id` | FK → documents. The **original**. |
| `relation_type` | `'translation_of'` (only value today). |
| `status` | `'suggested'` \| `'confirmed'` \| `'rejected'`. |
| `source` | `'system'` (worker) \| `'human'` (app tier). |
| `confidence` | numeric, null for human-created rows. |
| `signals` | jsonb — what fired, shown to the reviewer. |

Direction is fixed: `document_id` = translation, `related_document_id` = original.
"Original wins" reads straight off the edge. Constraints: unique undirected pair
(`UQ_document_relations_pair` on LEAST/GREATEST), at most one confirmed
`translation_of` per translation doc (`UQ_document_relations_confirmed`), no
self-edges. Rejected rows persist as don't-re-suggest memory.

### 12.2 Lifecycle and two-writer precedence

Mirrors `document_tags`: the worker only INSERTs `source='system',
status='suggested'` rows and never modifies human-touched rows. The app tier owns
confirm/reject/flip/unlink/manual-create; every successful mutation writes its
`audit_log` row (`action='relation_review'`, `entity_type='document_relation'`,
`source='human'`, reviewer recorded in the before payload) in the SAME
transaction as the state change, locking the relation row before reading its
before-state. An audit failure rolls the mutation back; a failed request
commits neither state nor a success audit.

The full transition table, enforced at the write boundary
(`src/db/queries/documentRelations.ts`):

| Current status | Action | Result |
|---|---|---|
| suggested | confirm | confirmed |
| suggested | reject | rejected |
| suggested | flip | suggested, endpoints swapped |
| confirmed | unlink | rejected (soft delete) |
| confirmed | flip | confirmed, endpoints swapped |
| rejected | confirm | confirmed (restore, displayed direction) |
| rejected | flip | rejected, endpoints swapped |

Any other combination is an `invalid_state` conflict (HTTP 409 with
"This action is no longer available for the pair's current status. Refresh
relations and try again."). Concurrent requests are evaluated against the
locked, current state: exactly one wins; the loser gets the conflict and
refreshes. Missing id is 404; unknown action 400.

Provenance rules: review actions (confirm/reject/flip/unlink) preserve the
row's `source`, `confidence`, and `signals` and stamp reviewer/time; manual
revival (re-adding a rejected pair) sets `source='human'` while retaining id,
`created_at`, and evidence. Rejected rows - whether from reject, unlink, or a
stale suggestion - persist as don't-re-suggest memory and suppress worker
re-suggestion in either direction; restoring is an explicit human override,
not permission for the worker to retry. Flip never changes status.

Unique-index conflicts stay typed 409s: `UQ_document_relations_pair`
(`pair_exists` - "A relation for this pair already exists. Review it in this
document's Relations panel.") and `UQ_document_relations_confirmed`
(`already_confirmed` - "This translation already has a confirmed original.
Open the translation's document page to review its Relations panel."). Manual
creation resolves the pair under `FOR UPDATE` and, when a concurrent insert
wins the pair index, retries once in a fresh transaction that re-locks and
revives only if the row is still rejected.

### 12.3 Suggestion generation

Runs worker-side at the end of each doc's ingestion (`worker/stages/publish.py`
calls `worker.relate.suggest_for_document`), comparing the new doc against every
active doc. The same logic ships as a re-runnable sweep:
`python -m scripts.sweep_translation_pairs` (dry-run default; `--execute` to write;
`--limit N`). Idempotent — pairs with any existing relation row (any status) are
skipped.

Triggers (measured on qa 2026-08-13):

1. **Primary:** normalized `title_en` fuzzy similarity ≥ `relation_title_threshold`
   (0.75). Found all 10 known pairs.
2. **Secondary:** summary-embedding cosine ≥ `relation_embed_threshold` (0.85) —
   catches retitled near-duplicates. High bar: known pairs' embedding cosines span
   only 0.63–0.76, below revised editions / country series at 0.85–0.95, so
   embedding alone cannot distinguish a translation from a related-but-distinct doc.
3. Embedding cosine and stamped-vs-detected language disagreement are recorded on
   every suggestion as reviewer evidence, regardless of which trigger fired.

No gate on language labels — the two #332 mislabeled pairs (stamped zh, text en) still
fire. Proposed direction uses **detected text language**, not stamps; if both
members read the same language, no direction is proposed (the human picks).

### 12.4 Retrieval behavior (flag-gated, default OFF)

Only `status='confirmed'` edges affect retrieval. All filtering is query-time (a
join against confirmed edges) — no index or ingest changes, so confirm/unlink takes
effect on the next query with no reindex. Gated on `translation_pairs_enabled`
(Settings, default `False`); rollback is flag-off.

- **Answer mode:** translation docs' chunks are dropped before rerank — passages
  can only come from originals, so a pair cannot double-count. English queries
  still reach non-English passages via the cross-lingual dense lane.
- **Cite mode:** translation chunks stay in (the English full text helps find the
  work). At assembly, a hit on a translation is credited to its original and the
  pair collapses to one result — the original's identity and `title_en`. If only
  the translation matched, its text is shown with `excerpt_from_translation` in
  the result metadata. Response shape is unchanged; new keys
  (`has_english_translation`, `excerpt_from_translation`) are inside the existing
  `metadata` dict.

Activation is eval-gated (#333): run `eval:cite` flag-off
then flag-on on the same harness; enable only on acceptable deltas. (The
gen-1 `eval:answer-retrieval` gate was deleted with the gen-1 answer eval.)

### 12.5 DMS surfaces

- **Review queue** (`/admin/review`, "Translation suggestions" section): the
  global scope is unchanged - suggested suggestions with confirm / reject /
  flip, confirmed rows with Unlink and flip. Rejected history and the
  manual-link form stay out of the queue.
- **Document detail page** (`/admin/documents/[id]`): RelationsPanel fetches
  ONE document-filtered GET (`?docId=<uuid>`, all statuses, both endpoint
  positions, `created_at DESC, id DESC`, no pagination) so a stored pair can
  never become invisible by changing status. Every row shows explicit roles
  (Original:/Translation:), both endpoints as links to their document pages,
  a "- this document" marker, status badge, `Source:` (not "suggested by" -
  system suggestions and human revival differ visibly), confidence/signals,
  and reviewer/time when present. Rejected rows explain themselves ("Inactive.
  This pair will not be suggested again automatically."; "Restore confirms the
  pair in the direction shown above.") and offer Restore pair + flip. The
  manual-link form's radio labels state the direction explicitly ("This
  document is the translation; counterpart is the original" / "This document
  is the original; counterpart is the translation") and map 1:1 onto the POST
  fields; self-linking is rejected client- and server-side.
- **Loading and errors:** initial load shows "Loading relations..."; failure
  shows "Could not load relations." with Retry (never a fake empty state);
  an empty document shows "No translation-pair relations for this document.".
  A committed mutation whose reload failed keeps the returned state and its
  success notice, shows "Relations could not be refreshed." with Retry, and
  disables all writes until the retry succeeds. A 409 conflict shows the
  server's message and refreshes so the conflicting row is visible; the row
  and any entered input are retained. Loads are aborted and generation-guarded
  per document, so a late response for a previous document changes nothing.
- **Orphan warning:** appears only when this document is the ORIGINAL of at
  least one confirmed relation (withdrawing it also removes its translation);
  recomputed after every returned state and refresh.
- **Corpus health:** `pendingRelationSuggestions` and `confirmedTranslationPairs`
  counts surface an unworked queue.

### 12.6 Ownership

Worker (Python) inserts `source='system', status='suggested'` rows only. App tier
(Node) owns confirm/reject/flip/unlink/manual-create and the review UI, via
`src/db/queries/documentRelations.ts` behind the authenticated
`/api/admin/relations` routes (GET list with validated `docId`/`status`
filters; POST manual link; PATCH `confirm|reject|flip|unlink`). Same
two-writer precedence as `document_tags`; the worker never touches human-reviewed
rows.

## 13. Metadata inventory

Every metadata field the DMS collects, where it comes from, and who may write it.
The rest of this doc explains *behaviour*; this is the lookup table. Sources of
truth, in order: `src/db/migrations/` (DDL), `src/db/entities/Document.entity.ts`
(columns), `src/lib/metadataProvenance.ts` (provenance keys),
`search-service/worker/stages/*` (what ingest writes).

### 13.1 `documents` — the system of record

**Bibliographic fields** (the twelve in catalog `meta.dms`, §13.8):

| Column | Written by | Provenance guard | Admin-editable |
|---|---|---|---|
| `title` | parse (LLM); CSV import; admin. S3 intake seeds the filename stem until parse overwrites it | yes | yes |
| `title_en` | parse (LLM, same call as `title`); summarize (fallback only, when still blank); CSV import; admin | yes | yes |
| `authors` | parse (LLM, `Family, Given` semicolon-delimited, Latin-script); CSV import (tidied — see *Author name format* below); admin | yes | yes |
| `doi` | parse (DOI regex over the text wins over the LLM); CSV import; admin | yes | yes |
| `year_published` | parse (LLM); CSV import; admin | yes | yes |
| `article_type` | parse (LLM); CSV import; admin | yes | yes |
| `wri_primary_office` | parse (LLM, confined to the `office` tag facet — see §13.7); CSV import; admin. The facet is also the editor's option list | yes | yes |
| `publication_title` | CSV import; admin. **Never extracted from the PDF** | n/a (no LLM writer) | yes |
| `url` | CSV import; admin. **Never extracted from the PDF** | n/a | yes |
| `date_published` | CSV import; admin. **Never extracted from the PDF** | n/a | yes |
| `language` | language stage (langdetect, head/middle/late voting); CSV import; admin | **no** — the stage overwrites unconditionally (see §13.10) | yes |
| `languages` (text[]) | language stage (merges detected into the existing set, never shrinks); CSV import | **no** | no |

**Operational fields:**

| Column | Written by | Notes |
|---|---|---|
| `id` | DB default (`uuid_generate_v4`) | uuid PK |
| `external_id` | S3 intake (filename stem); CSV import (`external_id` column, else derived from `file_path`) | unique; this is the legacy `doc_id` and `/query`'s `metadata.doc_id` |
| `s3_key` | S3 intake (`DOCUMENTS_S3_PREFIX` + filename); CSV import | not the CSV `file_path` — that lives in `source_metadata` |
| `content_hash` | S3 intake only (SHA-256 of the bytes); CSV-imported rows keep it NULL | unique partial index; drives intake dedup and the parse cache (a NULL hash is always a cache miss) |
| `status` | `draft` (intake) → `processing` (parse) → `needs_review` (publish) → `searchable` (judge promote or admin promote, or publish restore for a re-ingested previously-searchable doc); `withdrawn` (admin only, never overwritten by the worker) | §10.5 |
| `verified_by` | judge stage (`'judge'` on a promotion); admin (`'human'` on a metadata edit, a Confirm of a judge-promoted doc, or a promote; CSV import) | `'judge'` or `'human'`, or NULL for pre-judge rows; a `'judge'` row is what the review page's spot-check list shows |
| `extraction_confidence` | publish stage only: `0.4·density + 0.3·(language supported) + 0.3·(chunks>0)` | numeric 0–1 |
| `source_metadata` | CSV import only; never written by the worker | §13.3 |
| `metadata_source` | import (`external`), admin (`human`), parse/summarize (`llm`) | §13.2 |
| `created_at`, `updated_at` | DB | every worker stage that updates `documents` sets `updated_at = now()` explicitly |

### 13.2 `documents.metadata_source` — provenance

A jsonb map `{ <snake_case column>: 'human' | 'external' | 'llm' }`. A missing key
means "no recorded provenance" and is treated as overwritable. Canonical key set
(`src/lib/metadataProvenance.ts`, `PROVENANCE_KEY`):

`title`, `title_en`, `doi`, `language`, `languages`, `year_published`,
`publication_title`, `article_type`, `wri_primary_office`, `authors`, `url`,
`date_published`.

One key rides the same map without being a column: **`authors_format`** — set to
`'unverified'` by CSV import when an author name had no comma, cleared by a human
authors edit (see the author-format appendix). Node writers must key through
`PROVENANCE_KEY`; the Python worker writes snake_case column names directly.

| Value | Meaning | Overwritten by the worker? |
|---|---|---|
| absent | Nothing recorded — CSV-era rows, or a field never written | **yes** |
| `external` | Imported from CSV | no; a later CSV import may change it |
| `llm` | AI-extracted | **yes** — re-ingest is self-correcting |
| `human` | Edited in the admin UI | never |

The guard is implemented in exactly two places: the parse stage's
`WHERE metadata_source->>'<field>' IS NULL OR = 'llm'` on each of its seven
extracted fields (plus the pypdf-embedded-metadata fallback for `title`/
`authors`), and the summarize stage's `title_en` fallback. Every overwrite that
changes a value also writes an `audit_log` row with a real before/after.

### 13.3 `documents.source_metadata` — the frozen import artefact

Shape: `{ file_path, summary, metadata: { …raw CSV keys… } }`, written by
`POST /api/import-documents` and never by the worker. The flat-CSV path rewrites
it on every import (that format is overwrite-mode); the legacy JSON-blob path
only fills it when it is still NULL. Either way it is never refreshed from the
PDF.

CSV key → column, for the legacy JSON-blob import (`mapRowToDocument`):

| CSV key | Column |
|---|---|
| `Publication Title` | `title` (preferred) and `publication_title` |
| `Article Title` | `title` (fallback when `Publication Title` is junk) |
| `All authors` | `authors` |
| `DOI` | `doi` |
| `YEAR published` | `year_published` |
| `article_type` | `article_type` |
| `wri_primary_office` | `wri_primary_office` (and the `office` facet) |
| `URL` | `url` |
| `Date published` | `date_published` (`MM/DD/YYYY`) |
| `languages` | `language` + `languages` via `LANGUAGE_MAP` |
| `summary` / `short_summary` | `document_summaries` seed rows |
| `wri_programs`, `Sub-tag` | `program` / `topic` tag facets (§6) |

The flat-CSV path accepts the snake_case column names directly, with the five
legacy human names above (`Article Title`, `Publication Title`, `All authors`,
`YEAR published`, `Date published`) as aliases; it also round-trips a synthesized
`metadata` map so `source_metadata` always has the same shape.

**Treat it as read-only history.** It is stale wherever the worker has since
extracted better values, and absent for every worker-ingested document (S3 intake
writes no `source_metadata` at all). Its only live consumers are the catalog's
back-compat `meta.metadata` string and `worker/stages/embed.py`, which reads it to
build chunk metadata (§13.6) — which is why `/query` metadata stays stale for
worker-ingested docs. New UI fields read `meta.dms`.

### 13.4 `document_summaries` — summary metadata

| Column | Values |
|---|---|
| `document_id`, `language`, `kind` | composite PK; `language` is a code (`en`, `zh`, `es`, `pt`, `id`), `kind` ∈ `long` \| `short` |
| `text` | the summary |
| `source` | `generated` (worker summarize), `external` (CSV seed), `human` (admin edit — protected from the worker) |
| `model_version` | `worker_llm_model` at generation time (NULL for CSV-seeded rows) |

No TypeORM entity — the app reads it in raw SQL (`getCatalogItems.ts`,
`documentsAdmin.ts`); the worker is the only writer of `generated` rows.

### 13.5 `document_texts` — parse artefacts

| Column | Written by |
|---|---|
| `full_text`, `page_boundaries` (jsonb array), `char_count` | parse stage / `batch_parse.py` |
| `parsed_content_hash`, `parse_backend`, `parse_model` | parse stage — the cache stamps; sonnet rows carry the policy suffix (`parse_model='<model>+<policy>'`, e.g. `claude-sonnet-5-5+p4`; see the parse row in §10.4) |

### 13.6 `document_chunks.node_metadata` — what `/query` returns

Built at embed time from `source_metadata`, not from the `documents` columns. Per
text chunk: `doc_id`, `title`, `authors` (full), `year`, `subtag`,
`program_series`, `url`, `file_path`, `chunk_id`, `chunk_index`, `total_chunks`,
`page`, `chunk_start_pos`, `prev_chunk_id`, `next_chunk_id`. The summary node has
the same keys plus `is_summary_node: true`, `chunk_index: -1`, `page: 1`.

Consequences worth remembering: `title` prefers `Publication Title` over the
`title` column, `url` falls back through `Source URL`/`URL`/`Attribution URL`, and
for a worker-ingested document (no `source_metadata`) `authors`, `year`, `url` and
`subtag` come back **empty**. Keep this strict column list when adding a field.

### 13.7 Tags — facet metadata on a document

`document_tags`: `(document_id, tag_id)` PK, `source` ∈ `human` \| `external` \|
`llm`, `status` ∈ `accepted` \| `suggested` \| `rejected`, `confidence` (numeric,
LLM rows), `model_version`, `created_at`. `tags`: `facet`, `value_id`,
`taxonomy_version`, plus `parent_tag_id`/`description`/`needs_reembed` (topic
taxonomy, admin-guide §2.1). Facets: `program`, `office`, `topic`, `doc_type`,
`geography`.

The worker writes `source='llm'` rows only and never touches `human`/`external`
rows; accepting or rejecting a suggestion flips `source` to `human` (§11.6).

The `office` and `program` facets duplicate `documents.wri_primary_office` (and
`source_metadata.metadata.wri_programs`) as tag rows — that duplication is
intentional history, not a second source of truth: the column is authoritative
for what a document's office IS. The `office` facet additionally IS the option
vocabulary: the document editor's "WRI primary office" dropdown offers
`SELECT DISTINCT wri_primary_office` UNION the office tags, so an admin adds an
office at **/admin/tags → Office → New tag** and it is selectable before any
document carries it. The parse stage is confined to that vocabulary
(`_canonical_office` in `search-service/worker/stages/parse.py`): a variant
spelling is folded onto the tag's spelling, and an office the facet does not
contain is written as NULL rather than becoming a new dropdown option
(migration `1795105785000` is the cost of not having had that guard).

### 13.8 Which surface to read

| Surface | Contents | Use it when |
|---|---|---|
| catalog `meta.dms` | 16 keys, §5 | any research-UI field — this is the authoritative one |
| `documents` (admin detail) | all 23 columns | admin/ops work, exports |
| `/query` result `metadata` | `node_metadata`, §13.6 | citation rendering only — never for catalog fields |
| catalog `meta.metadata` | raw `source_metadata.metadata` JSON string | back-compat only |

### 13.9 Not collected

Fields that look like they should be here and are not: `abstract` (dropped in
migration `1781320000000`; live summaries are `document_summaries`), any
page/section structure beyond `page` (`unit_number`, `section_path`, `caption`,
`structured` are declared but never written), keywords/`wri_programs` beyond the
`program` facet, and author affiliation or ORCID. `document_attributes` — the
generic typed-attribute table that would hold them — stays deferred (design §20).

### 13.10 Known gaps in the metadata pipeline

Four asymmetries, stated so they don't read as bugs later:

1. **`language` is not provenance-guarded.** The language stage overwrites it on
every ingest; a `human` stamp on `language` is ignored there and is read only by
`worker/relate.py` when choosing translation direction. An admin language fix does
not survive a re-ingest.
2. **No PDF extractor for `publication_title`, `date_published`, `url`.** A
document ingested from a PDF alone (S3 intake) has all three NULL until a CSV
import or a human fills them in.
3. **`authors` is Latin-only by construction** — the extraction call transliterates
and the native-script spelling is not retained.
4. **`node_metadata` is built from `source_metadata`, not from the columns**, so
`/query` metadata never benefits from a worker extraction (§13.6).

---

## Author name format (issue #411)

`documents.authors` is a semicolon-delimited string; each person is
`Family, Given` (e.g. `Mahendra, Anjali; Pai, Madhav`). The ingest worker
writes this format; CSV imports may deliver any order.

- **CSV imports** tidy comma spacing on arrival and mark values that still
  contain a comma-less name with `metadata_source.authors_format =
  'unverified'` — these are CSV-sourced (`external`) values the worker is
  forbidden from rewriting, so they cannot self-heal. A later CSV import with
  a fully comma'd value clears the flag, and so does a human editing authors
  in the admin UI (the edit *is* the verification). The flag is written only
  on the flat-CSV paths, which also assert `external` provenance: a legacy
  JSON-blob import leaves provenance NULL, so its authors stay
  worker-overwritable and need no marker.
- **A spacing-only difference is not an overwrite.** If the stored value
  differs from the CSV cell only in comma or separator whitespace, the import
  skips the field rather than rewriting it — otherwise re-importing an
  unchanged CSV over a corpus stored before tidying shipped would stamp
  `external` provenance and enqueue a re-ingest for most of the corpus.
  Cleaning up stored values is the repair script's job, below.
- **Known limitation:** the field contract is semicolon-delimited. A value
  that uses commas as the author separator (`Anjali Mahendra, Madhav Pai`)
  parses as one person and is reported verified. No heuristic detects this
  without false-positives on legitimate multi-token families
  (`van der Berg, Jan`), so CSV sources that delimit authors with commas must
  be fixed upstream.
- **`scripts/repair-author-formats.ts`** repairs existing rows. It flips a
  comma-less `Given Family` name to the `Family, Given` form only when a
  comma'd spelling of the same person (strict key: family + full given name,
  diacritic-folded) exists elsewhere in the corpus; unconfirmed external
  names are left in place and flagged `unverified`; llm rows are flipped
  under the same evidence rule (provenance stays `llm`, so a future re-ingest
  supersedes the script's value). Human-edited rows are never touched. The
  script is dry-run by default; `--apply` commits, writes one
  `author_format_repair` audit row per changed document, and is idempotent.

Run it (manual ops action — deploys nothing):

    ./scripts/with-remote-env.sh qa         npm run repair:author-formats          # dry run
    ./scripts/with-remote-env.sh qa         npm run repair:author-formats -- --apply
    ./scripts/with-remote-env.sh production npm run repair:author-formats -- --apply

Run the repair script **before** the next CSV re-import of the same corpus, so
the stored values are already canonical and the import has nothing cosmetic to
disagree with.

Read the report top-down: op counts, then one line per document with each
`before -> after` (ordered by `external_id`, so two runs diff cleanly).
`DROPPED` lines mean a guard missed at write time — the document's authors or
provenance changed between the plan and the write, usually a worker re-ingest
or a concurrent import. The script exits non-zero when anything dropped; rerun
the dry run to re-plan. Consumers that group by author must group on a key from
`src/lib/authorFormat.ts`, never on the raw string. WHICH key depends on what a
mistake costs, and the two are not interchangeable:

- `canonicalAuthorKey()` reduces the given name to initials. Measured over the
  460 unique author strings in the QA corpus that correctly merges four spelling
  variants (`Welle, Ben`/`Benjamin`, `Jacquin, C`/`Céline`, and two accent
  pairs) but also merges three pairs of **different researchers** —
  `Chen, Yong`/`Chen, Yidan`, `Jiang, Hui`/`Jiang, Hongqiang`,
  `López, Segundo`/`López, Sandra`. That is the right trade for an admin filter,
  where a stray extra row is cheap to notice.
- `/experts` ranks people, where a false merge invents a composite person and
  floats them to the top of a list of named colleagues. It therefore folds
  diacritics with this module's `foldToken()` and keeps the WHOLE given name
  (`src/lib/experts/authorKey.ts`), accepting two conservative splits rather
  than three false merges.

**On `unverified`, be careful what you skip.** Measured on QA after the repair
ran (2026-09-10): 10 of 201 searchable documents carry
`authors_format='unverified'`, 191 carry no flag, and none are marked
`verified` — the flag is stamped when an entry cannot be split, not cleared to
a positive. Of those 10, **eight are flagged solely because their sole author is
an organization** (`Coalition for Urban Transitions`), and the other two because
one co-author is a bare single token (`Cheng`, `Burlacu`) alongside four or five
perfectly well-formed names.

So a document-level skip is the wrong instrument for a ranking: it would discard
good evidence for correctly-named people because a co-author's name is a bare
token, and it would re-solve a problem that is better handled per author.
`/experts` therefore drops organizations from `people` entirely (keyword match,
never word count) and marks an unsplittable personal name `unverified` on the
author, showing the name as stored rather than guessing a key. Prefer the same
shape — per author, not per document — unless your consumer genuinely needs the
document-level flag.

**The repair does not remove residual variants**, which is why the key logic
still matters. It only flips a comma-less name when a comma'd sibling exists, so
after it ran QA still holds `Castellanos, Sebastian` **and** `Sebastián`,
`Hidalgo, Dario` and `Darío`, `Duarte, Lorenzo Hernandez` and `Hernández`,
`Welle, Ben` and `Benjamin`, `Jacquin, C` and `Céline`, and
`López, José Segundo` and `López, Segundo`. Comma-less entries fell from 122 to
79 of 907 — the remainder are organizations and genuinely unsplittable names.
