# AskWRI: change a PDF parser and rebuild the corpus

Audience: a system administrator who has not operated AskWRI before.  
Source review: 25 November 2026. This document describes repository behavior, not a fresh inspection of live AWS settings.

## 1. Start here

A parser turns a source PDF into text with page locations. A parser migration is complete only after the affected PDFs have been parsed again, their chunks and embeddings rebuilt, the keyword index refreshed, and search/citations checked.

**Current readiness (2026-12-01):** `sonnet` (Claude Sonnet 5.5 via OpenRouter, one page per
request, policy `p2`) and native pypdf are integrated into ingestion; **Mistral has been removed**
(code, Dockerfile, CI install and its scripts). `PARSE_BACKEND` is a validated Literal — an unknown
value now fails at worker startup instead of silently falling through to pypdf. OpenAI and Docling
were evaluated offline; those evaluation runners are not production ingestion adapters. Re-parsing
is deliberate and per document: `reingest_all --ids … --reparse` (or a one-time bulk rebuild via
`scripts/batch_parse.py`). Existing rows stamped `mistral` remain valid as data — the parse cache
re-uses any model-parser row whose bytes match.

**Important correction:** the current pipeline writes into the configured database and replaces each document's chunks in place. It does not implement a versioned parallel index, automatic corpus-wide cutover, or one-command rollback. The separate rebuild described below requires engineering preparation. Do not assume changing a model setting creates a second index.

Use this procedure in this order:

1. Obtain the engineering handoff in section 4.
2. Record the baseline and recovery point.
3. Test four short PDFs, one source-verified document per language.
4. Rebuild an isolated corpus in bounded batches.
5. Validate extraction, retrieval and citations.
6. Release the verified corpus using the production release procedure.

If the engineering handoff is incomplete, sections 2–3 and the read-only checks are still usable. Stop before deploying a new backend or queuing a migration. This is a technical prerequisite, not an extra permission request.

## 2. Understand the system

| Component | Purpose | Repository location |
|---|---|---|
| Web application / admin | Upload PDFs, manage documents, request re-ingestion, search UI | `src/` |
| Ingestion worker | Processes queued documents, calls parsers/models, writes derived data | `search-service/worker/` |
| Search service | Dense and keyword retrieval, reranking, passage context | `search-service/app/` |
| PostgreSQL / pgvector | Documents, extracted text, chunks, vectors, queues and vocabulary | Database configured for each environment |
| S3 | Original PDFs and derived artifacts | Environment-specific bucket/prefix settings |
| ECS Fargate | Runs the application, search service and ingestion worker | `terraform/` |

QA is the test deployment at <https://qa.askwri-app.org>. Production serves users. An isolated migration environment must have its **own writable database, queue, worker, search service and derived-artifact destination**. A second worker pointed at QA's database is not isolation. Sharing original source PDFs read-only can be appropriate; sharing writable intake/queue/cache destinations needs an explicit engineering design.

The ingestion sequence is:

```text
parse -> language -> summarize -> classify -> embed -> publish
```

The `embed` stage performs both chunking and dense embedding; there is no separate `chunk` stage. It also writes per-chunk sparse keyword vectors. A later bulk keyword rebuild refreshes corpus-wide statistics.

### Terms used below

- **Backend:** parser implementation, currently `sonnet` or `pypdf`.
- **Model:** provider's model ID; prefer an immutable version when available.
- **Chunk:** a searchable passage taken from extracted text or a summary.
- **Embedding:** numerical representation of a chunk used by dense retrieval.
- **Sparse index:** keyword vectors, vocabulary and corpus statistics.
- **Canary:** a small real end-to-end test before processing the corpus.
- **Re-ingest:** enqueue a document from the beginning of the pipeline.
- **Reindex:** reload search-service state. This does **not** parse PDFs again.

## 3. Prerequisites and environment safety

Obtain these from the system owner before starting:

- Repository checkout and deployed release SHA; access to the QA admin UI.
- AWS identity with the specific read/deploy/execute permissions assigned to your role, and a database access path. Use the organization's existing sign-in process.
- Organizational parser access, plus the existing embedding and worker-LLM access. Parser access alone does not cover downstream calls.
- A named database operator responsible for backups/restores, and a release owner.
- An agreed page budget and cloud-charge limit. Estimate parser, summary/classification and embedding charges, not just parser charges.
- A protected location for the migration record and evidence. Do not put credentials in it.

For workstation commands, install Git, the AWS CLI, PostgreSQL `psql`, and the repository's supported Node/Python dependencies. Initial local setup is documented in [Local testing](local-testing.md). Local bootstrap creates local resources; it is not an isolated AWS migration environment and does not prove cloud model access.

Start in the repository root. On the original evaluation workstation this is:

```bash
cd /Users/davidgutelius/dev/askwrimvp
```

Use the actual clone path on another machine. Check the branch and your AWS account:

```bash
git status --short --branch
aws sts get-caller-identity --query '{Account:Account,Arn:Arn}' --output json
```

Expected: the intended working branch and organization AWS account. Account/role identifiers are internal metadata; redact them before external sharing.

**Release trap:** code pushes to `qa` deploy QA. Code pushes to `production` deploy production immediately; `main` no longer triggers that workflow (`072ab6a`), but it is stale and is never a release path, so never use it as a staging branch. Production changes follow [Production release](production-release.md), start to finish. This runbook does not replace that release procedure.

### Credentials

Prefer provider calls inside the approved AWS runtime so credentials stay there. Never print an entire ECS environment, call `printenv`, enable shell tracing, or save keys in screenshots, logs, scripts or reports. Follow the repository's secret-handling rules in [CLAUDE.md](../../CLAUDE.md#secret-safety).

`with-remote-env.sh` supplies **database connection settings only**. It is not a provider-credential loader. Running a worker locally through it does not automatically provide parser, OpenAI or Bedrock access.

Bedrock access to one model does not imply access to another model, inference profile or region. Textract has separate permissions. The November evaluation's direct Sonnet 5.5 calls were denied; do not treat the personally authenticated Claude Code test as an organizational deployment solution.

## 4. Engineering handoff: required before the administrator starts writes

Have the implementing engineer complete this table. Blank entries block the corresponding operation.

| Required item | What the administrator needs |
|---|---|
| Supported adapter | Deployed code SHA; accepted backend name; exact model; prompt and output limits; retry, timeout, concurrency and incomplete-output behavior |
| Output contract | Full text plus original PDF page boundaries, including empty pages; split-file page rebasing; no silent summary/paraphrase fallback |
| Cache identity | Backend/model plus any prompt/settings/adapter-policy revision that changes emitted text; test proving an upgrade misses the old cache |
| Organizational access | Runtime role/credential reference, allowed models/profiles/regions, successful bounded test; no actual keys in this table |
| Isolated environment | Database identity, queue, source read path, derived-artifact destinations, task/service names, search URL and admin URL; proof they are isolated |
| Exact operator commands | Tested task/runner image, command, working directory, document-ID input, concurrency limit, monitoring and stop/resume procedure |
| Preservation | Document IDs, source hashes, lifecycle state, collections, human/external metadata, tags and summaries retained according to precedence rules |
| Baseline/recovery | Snapshot or restore point ID, restoration rehearsal, previous task definitions/image digests and non-secret settings |
| Cutover/rollback | Tested data release procedure, search reload steps, recovery commands, who executes them and expected recovery time |
| Acceptance | Fixed queries/relevance judgments, citation checks, extraction checks, allowed regressions and spending limits |

For a parser-only change, freeze the embedding model, chunking parameters, keyword analysis/English-handle flag, fusion, reranking, query set and judgments. Changed parsed text will still change chunks and vectors. Do not combine an embedding-model migration with this operation unless separately designed and assessed.

If changing only the parser's model id, the adapter is already sufficient. Still verify the
cache stamp, deploy settings, canary and full rebuild — and note the stamps deliberately do not
invalidate stored text on a model change: re-parsing is per document through `--reparse`.

The current Docker image copies `app/` and `worker/`, **not `scripts/`**. Commands such as `python -m scripts.reingest_all` or `python -m scripts.build_sparse_keyword` will not work in that image merely because ECS Exec is available. Engineering must supply a tested runner containing the scripts, or an equivalent reviewed execution procedure. Do not improvise a production runner from a personal laptop.

## 5. Record the baseline and recovery point

Create a migration record using section 12. Record the UTC start time, environment, intended documents and budget. Exclude withdrawn documents. Documents without retrievable PDFs require separate accounting; title/summary fallback is not a successful PDF parse.

The following query file is read-only and contains no provider calls:

```bash
./scripts/with-remote-env.sh qa psql -X -v ON_ERROR_STOP=1 \
  -f docs/runbooks/sql/pdf-parser-migration-checks.sql
```

Expected: database identity, document/queue counts, parser stamps, missing-text/vector checks and keyword-statistics counts. The helper prints its target database first. Stop if it resolves to the wrong environment. Save the output in the protected migration record. This targets **QA**, not a newly created isolated environment. For the latter use the connection command supplied in section 4; the helper accepts only `qa` and `production`.

Record the current worker task definition and image without displaying its environment:

```bash
aws ecs describe-services --region us-east-2 \
  --cluster askwri-app-qa-cluster \
  --services askwri-app-qa-ingestion-worker \
  --query 'services[].{Service:serviceName,TaskDefinition:taskDefinition,Desired:desiredCount,Running:runningCount}'

aws ecs describe-task-definition --region us-east-2 \
  --task-definition askwri-app-qa-ingestion-worker \
  --query 'taskDefinition.{TaskDefinition:taskDefinitionArn,Containers:containerDefinitions[].{Name:name,Image:image}}'
```

The family lookup shows the latest registered task definition; it may differ from the service's active revision. Inspect the exact revision returned by `describe-services` as well, and verify running-task image digests using the release runbook. A green deployment or ECS “stable” state alone does not prove the intended worker image is running.

Before any in-place write, the database operator must capture a consistent recovery point and prove it can be restored. Include related corpus/queue/keyword tables and any changed S3 artifacts, not just vectors. The existing [corpus fingerprint tool](../../scripts/fingerprint-corpus.sh) can record content checksums; it is **not a backup**.

## 6. Deploy configuration and run a short canary

Use four **short** source-verified PDFs: English, Chinese, Spanish and Portuguese. Prefer roughly 2–5 pages each where available; record actual lengths before spending. Include at least one table or labeled figure and one multi-column page. Inspect the source itself: the earlier manifest's Spanish/Portuguese starter filenames contained English translations.

1. Engineering deploys the supported adapter/settings to the isolated environment. Confirm the running image, backend and model match section 4. Restarting a task on an old task definition does not install the new adapter.
2. Verify parser, embedding and worker-LLM access with the bounded canary, using the supplied runtime. Do not paste provider keys into terminal commands.
3. In that environment's admin UI, open **Documents**, select a canary document and record its UUID from the detail URL and its pre-run status.
4. Choose **Re-ingest** on the document detail page. Repeat only for the four canaries. Record each job ID if returned by the API or visible in the admin tooling.
5. Monitor the queue and worker logs (section 8). Confirm each document reached `parse` through `publish`, not merely a cache hit or successful enqueue.
6. Compare source pages to text and search/citations. Record numbers, units, table relationships, reading order, captions, footnotes, omitted material and original page numbers. Inspect truncation, duplication and paraphrasing in generative output.

A successful job is not a quality score. `extraction_confidence` is a heuristic based on density, language and chunk presence, not an accuracy measure.

### What should change during re-ingestion?

- Parse cache: stored text is re-used when the source hash matches and the row came from a model
  parser (`mistral` or `sonnet`, any model/version) or from the current backend; `FORCE_REPARSE`
  bypasses it. A backend flip alone does not miss — Mistral-era text is re-used under the `sonnet`
  backend. Deliberate per-document re-parse is `reingest_all --ids … --reparse`.
- `FORCE_REPARSE=true`: bypasses cache in the **worker that executes parse**. Setting it only on an enqueue command does not affect an already-running worker. Use it only when needed; restore false afterward.
- Language detection runs again; verify bilingual covers did not cause the wrong document language.
- Generated summaries and LLM metadata/tags can refresh; human/external values are protected by source precedence. Collections and IDs should remain intact. Confirm rather than manually deleting protected rows.
- Embed rebuilds chunks, dense vectors and incremental sparse vectors. Old chunks are replaced per document in the configured database.
- A previously searchable document may be restored to searchable if its quality gate passes. It can disappear from search while processing, and failures can leave it in review/error. New documents wait for admin promotion. This is why a live in-place rebuild is not a zero-downtime migration.

## 7. Rebuild the isolated corpus in bounded batches

Proceed only when the four canaries pass the agreed checks.

Export an explicit manifest of UUIDs, external IDs, source hashes, page counts, original statuses and languages. Choose batch sizes by **page count**, not just document count. Preserve an account of exclusions, duplicates, unsupported files and missing PDFs. Snapshot the manifest; do not keep expanding it during the run.

The repository's enqueue tool supports explicit UUIDs. This is a **write command**, shown for an engineering-supplied runtime with the correct database and provider configuration:

```bash
# Working directory: search-service, in the supplied isolated runtime.
# Replace both placeholder UUIDs with this batch's actual document UUIDs.
python -m scripts.reingest_all --ids 'DOCUMENT_UUID_1,DOCUMENT_UUID_2'
```

The UUID is the database document ID, not a filename, external ID or fixture suffix such as `1319`. If using a verified repository virtual environment instead, the executable is `./venv/bin/python` from `search-service/`.

**Always supply `--ids`.** Omitting it selects every non-withdrawn document, including documents that are not currently searchable. The tool has no dry-run switch. Its logged count is the number of selected documents, not proof of completed jobs or new queue rows. Existing open jobs are not duplicated and may already be past parse under old settings; resolve these before starting the migration batch.

Start with a small batch. Wait for it to finish, inspect failures and spend, then submit the next batch. Log each batch's job IDs and source hashes. Do not start additional workers without checking rate limits and stale-job timeouts. Retries and reaped jobs can repeat provider calls.

Do not run `reembed_cohere.py` as a substitute: it updates dense vectors for existing chunks but does not parse PDFs or rebuild chunks. Likewise `POST /reindex` does not perform this migration.

## 8. Monitor, stop and resume

For QA, worker logs are in CloudWatch under `/ecs/askwri-app-qa-ingestion-worker`. Use the isolated environment's actual log group from section 4. Avoid exporting unredacted error logs to public artifacts.

Run the read-only SQL checks again using the same explicit connection as section 5. Inspect `ingestion_jobs.status`, `stage`, `attempts`, `error` and `updated_at`, filtered to the recorded batch IDs/job IDs. In a queued job, `stage` usually names the **last completed** stage; a null stage starts at parse. For failed/review jobs, the stage identifies where the worker recorded the problem. Historical jobs must not be mistaken for this run.

Expected progression: queued/running jobs eventually become `done` or a documented review/error case. No missing batch documents and no silently substituted parser are acceptable.

Stop submitting batches if any of these occur:

- Wrong database, image, backend/model or source hash.
- Repeated provider denial, truncation, empty/missing pages or incorrect citations.
- Unexpected disappearance of previously searchable documents or protected-data changes.
- Repeated throttling/reaping, unresolved errors, or the agreed charge limit is reached.

Use the stop procedure supplied with the runner. Pause all migration consumers and intake as specified there; scaling one ECS service to zero does not stop other consumers, queued jobs or already-running external calls. Do not delete queue rows or kill a worker in the middle of a database write as a routine pause method.

After fixing the cause, retry one affected document first. Normal retry resumes after recorded completed stages; it may not repeat parse. A fresh re-ingest is needed when the extraction itself must change. Do not manually edit stages/statuses to force progress. Record recovered failures and repeat charges.

## 9. Refresh keyword statistics and search state

After the bulk rebuild, drain the migration jobs and stop **all ingestion writers** to the target database. Prevent automatic intake from creating new work while the refresh runs. Record the previous worker counts so they can be restored.

Run this write command in the supplied runner that contains `scripts/`, pointed at the **rebuilt database**:

```bash
# Same runtime/configuration as the rebuild; no ingestion writers active.
python -m scripts.build_sparse_keyword
```

Keep `SPARSE_EN_HANDLES` and other lexical settings identical to the worker/search configuration. Do not guess or silently toggle the flag. The script rebuilds vocabulary/statistics and sparse vectors for chunks across document statuses; it is not a parser call or dense re-embedding pass. Its writes commit atomically, but it must not race worker writes.

Expected: successful completion, populated sparse vectors for searchable chunks, and `keyword_corpus_stats.n_chunks` matching the rebuilt chunk count across all statuses. Re-run the SQL checks. Explain any discrepancy before continuing.

Reload the target search service using the exact command/endpoint in the engineering handoff. `/reindex` is a search-state refresh, not a second parse; a best-effort publish-stage refresh is not sufficient evidence that the whole new corpus is loaded. Verify successful initialization in service logs and the actual retrieval lanes. HTTP 200 alone can conceal degraded/fallback behavior.

## 10. Acceptance and production release

The administrator collects evidence; the corpus/search owner reviews content quality.

| Gate | Required evidence |
|---|---|
| Coverage | Every manifest document accounted for; source hashes unchanged; no missing/empty pages without documented source-based explanation |
| Extraction | Source-versus-output checks across all four languages, tables/figures, units/numbers, notes, order and omissions; independent human review where possible |
| Provenance | Original PDF page references still resolve to the correct evidence; split pages and Chinese normalization do not shift citations |
| Data | Expected parser stamps on PDF-derived rows; valid boundaries; current dense model/dimensions; keyword vectors/statistics complete |
| Preservation | IDs, statuses, collections and protected human/external values reconcile with baseline; no withdrawn documents republished |
| Search | Fixed baseline/candidate queries and judgments; dense and keyword lanes plus reranker verified; citation correctness and agreed relevance measures reported separately from extraction |
| Operations | No unresolved migration jobs; charges and retries reconciled; running images verified; restore procedure rehearsed |

Do not invent Recall/nDCG from extraction scores. Do not approve solely on matching document/chunk counts or the parser bakeoff's eight reference pages.

Production promotion follows [Production release](production-release.md), including the pending-operations checks, data mirror dry run, fingerprints, actual running-image verification and rollback. That procedure normally mirrors QA's verified finished corpus into production rather than re-ingesting production. If the rebuild is in a third environment, it must first be transferred into QA using an engineering-supplied, verified procedure; the existing mirror is not a generic arbitrary-environment cutover.

An isolated build does not itself guarantee uninterrupted cutover. If zero downtime is required, engineering must provide and test the data/search cutover mechanism; do not infer it from the existence of two databases. Record the release window and any expected search interruption.

## 11. Rollback

**Before production release:** stop the isolated migration and retain its evidence. The original serving environment should be unchanged. Fix the issue and repeat the canary.

**After an in-place rebuild or data release:** changing `PARSE_BACKEND` back does not restore old text, chunks, vectors, summaries or keyword data. Rolling back code alone is insufficient.

The database/release operators must execute the recorded recovery procedure:

1. Stop affected ingestion/intake writers and control user writes as required by the restore plan.
2. Restore the consistent pre-migration corpus/database and affected artifacts, or switch to a preserved verified environment if an engineered switch exists.
3. Restore the matching application/worker/search images and settings.
4. Reload search state; repeat fingerprints, queue, lifecycle, dense/sparse and citation checks.
5. Resume traffic and workers only after validation. Account for writes since the recovery point; a whole-database restore can discard later admin/user changes.

If no recoverable baseline exists, old-parser re-ingestion is a new paid rebuild with downtime/risk, not a quick rollback. This is why the recovery point is mandatory before in-place migration.

## 12. Migration record template

Copy this into the protected change record. Never include provider/database keys.

```text
Migration ID / operator / UTC start and finish:
Environment and database identity:
Source commit / running image digests / task definitions:
Old parser backend/model/policy -> new backend/model/policy:
Embedding model, chunking, lexical flag, fusion/reranking (frozen):
Original source manifest location / hash / docs / total pages:
Included statuses / exclusions and reasons:
Canary PDFs / verified languages / pages / observations:
Reference annotations / reviewer / measured versus unavailable metrics:
Backup/restore point / rehearsal / recovery owner and time:
Batch manifest -> job IDs -> outcomes / attempts / spend:
Per-document cache-hit/miss and parser-stamp verification:
Protected metadata/tag/summary/collection reconciliation:
Sparse rebuild log / counts / settings:
Search reload and lane-health evidence:
Fixed queries / judgments / retrieval and citation results:
Estimated versus billed costs / retries / unresolved items:
Release owner / decision / production verification:
Rollback commands, baseline identity and result if used:
```

## 13. Troubleshooting

| Symptom | What to check / action |
|---|---|
| Re-ingest completes but old text remains | Cache hit; worker still has old backend/model; mutable alias unchanged; wrong task definition. Verify stamps and executing runtime. |
| `ModuleNotFoundError: scripts` | Current deployed Docker image does not ship the scripts. Use the prepared runner; do not assume ECS Exec installs them. |
| Parser access denied | Exact runtime role, provider, model/profile and region; refer to cloud administrator. Do not substitute a different model silently. |
| Parse succeeds, embedding fails | Independent embedding access/quota, model and vector dimension. Parser authorization is not embedding authorization. |
| Job `done`, document `needs_review` | New-document promotion may be pending. Review the source and lifecycle; do not mass-promote to hide failures. |
| Formerly searchable doc stays unavailable | Review/error state, wrong prior status, incomplete stages or quality gate. Compare baseline and job history. |
| Keywords regress after bulk work | Missing sparse rebuild, mismatched English-handle flag or stale corpus statistics. |
| `/health` or deployment is green but results are old | Inspect actual task/image digests, boot logs, active database and search-state reload. |
| Two “successful” runs differ | Confirm exact source hashes, immutable model IDs, prompts/settings, cache identity and service defaults. |

## 14. Source references

- [Configuration](../../search-service/app/config.py): actual settings/defaults.
- [Parse/cache contract](../../search-service/worker/stages/parse.py): dispatcher, page boundaries, cache stamps and metadata extraction.
- [Pipeline stages](../../search-service/worker/stages/__init__.py), [worker](../../search-service/worker/main.py), [queue](../../search-service/worker/queue.py).
- [Summaries](../../search-service/worker/stages/summarize.py), [chunking/embedding](../../search-service/worker/stages/embed.py), [publish lifecycle](../../search-service/worker/stages/publish.py).
- [Scoped enqueue tool](../../search-service/scripts/reingest_all.py), [sparse rebuild](../../search-service/scripts/build_sparse_keyword.py), [Docker image contents](../../search-service/Dockerfile).
- [Database access helper](../../scripts/with-remote-env.sh), [production release](production-release.md), [document management](../document-management.md).
- [Private parser evaluation](https://wri-parser-evaluation-lab.bouncychess17.chatgpt.site): measured extraction evidence, not an implemented migration or retrieval benchmark.

## 15. Migration record — Sonnet 5.5, 2026-12-01/02

Filled from the template in §12. Spend figures are measured, not estimated.

```text
Migration ID / operator / UTC start and finish:
  sonnet-5-5-2026-12; operator = repo owner; 2026-12-01 ~09:00Z -> 2026-12-02 (load on qa
  07:00-12:00Z, production release 12:55Z, production load from 13:10Z).
Environment and database identity:
  askwri-db1 (single instance, both DBs). qa first, then production. Config comes from each
  environment's INGESTION_WORKER_ENV GitHub secret (repo-level = qa, env-scoped = production).
Source commit / running image digests / task definitions:
  code: #544 merge bec4e5e (qa), release merge 0e98164 (production).
  images: qa worker task def:170 / production worker :10, search-service :23, app :23, all
  tagged 0e98164 after the release.
Old parser backend/model/policy -> new backend/model/policy:
  mistral (mistral-ocr-latest, plus 5 rows at +gs300) -> sonnet (claude-sonnet-5-5, policy p2).
  Interim: PARSE_BACKEND=pypdf on both environments until a WRI OpenRouter org key exists
  (no new parser spend; the load is all cache hits). Production moved to sonnet on
  2026-12-03 (task def :14, see below); qa is still pypdf with no OpenRouter key (verified
  2026-12-03, docs/runbooks/secret-rotation.md).
Embedding model, chunking, lexical flag, fusion/reranking (frozen):
  cohere-embed-v4, unchanged chunking code, KEYWORD_BACKEND=sparse, SPARSE_EN_HANDLES=true,
  no fusion or reranking change.
Original source manifest location / hash / docs / total pages:
  ~/askwri-parse-rebuild-2026-12/manifest.json, policy fingerprint 3c6bf9359a57d298.
  619 live documents (non-withdrawn, with content_hash + s3_key) -> 4 skipped for pages over
  the 22 MB request limit -> 615 documents in the manifest, 30,627 pages (30,606 sent after
  21 blank-page skips) -> 3 incomplete -> **612 documents loaded**. The 619 are all distinct by
  content_hash (checked: 619 rows, 619 distinct hashes).
Included statuses / exclusions and reasons:
  all 619 non-withdrawn rows with content_hash + s3_key; all 619 content hashes are distinct,
  so the dedupe collapses nothing. Excluded by the plan: 4 documents with pages over the
  22 MB request limit (kept their Mistral text), leaving 615 in the manifest. Excluded after
  the batch: the 3 incomplete documents named below (page-level failure), leaving 612 loaded.
Canary PDFs / verified languages / pages / observations:
  4 documents (en/es/pt/zh), 16 pages, $0.18. All assembled, page boundaries correct, no
  HTML tables, no refusals. One zh chart page round-tripped its table but not its chart's
  rounded tick labels; Mistral's text had neither.
Reference annotations / reviewer / measured versus unavailable metrics:
  policy gate (docs/research/2026-12-01-sonnet-policy-gate.md): reference 8 pages 96/96
  cells and 0/5600 prose edits on both transports, hard-27 99.8% numbers kept, ordinary-98
  99.9%; transport parity all four bars. Chunk-grain retrieval is unavailable across a
  re-parse (fixture chunk ids are positional) - see qa acceptance note.
Backup/restore point / rehearsal / recovery owner and time:
  RDS snapshot pre-sonnet-load-2026-12-02 (available before the production release) plus the
  7-day PITR window. Rehearsed end-to-end on qa first, which is the copy source.
Batch manifest -> job IDs -> outcomes / attempts / spend:
  45 batches, 32,426 requests including retries, every batch id recorded in
  ~/askwri-parse-rebuild-2026-12/batches.json; reconciled against the API (no untracked
  batches, so nothing was submitted twice). Billed ~$280 (estimate $352, cap $440).
Text-fidelity outcome (276 searchable documents, old Mistral text vs new Sonnet text, each
  scored against its own PDF text layer): mean numbers kept 88.0% -> 96.5%, median per-document
  change +5.5 pt, 242 improved / 10 unchanged / 24 worse. The 24 regressions are not a
  concern: 21 still keep >=95% of numbers and the worst is -3.0 pt (0.984 -> 0.954); only one
  sits below 0.85 absolute (2020_dockless-bike-sharing_00124 at 0.175 vs Mistral 0.201, an
  image-only PDF that both parsers fail). The other low-retention documents
  (41 n4b_full_text_lowrez 0.306, impactar 0.429) are equally bad under Mistral, ie the
  PDF's text layer, not the parser. Do not re-open these as parser regressions.
Per-document cache-hit/miss and parser-stamp verification:
  qa: 612 documents re-ingested; CloudWatch shows 612 "parse cache hit (sonnet), re-using
  stored text" and zero "sonnet parse" lines. Stamps: document_texts.parse_backend='sonnet',
  parse_model='claude-sonnet-5-5+p2', parsed_content_hash = documents.content_hash.
  Known defect found during the load (issue filed): queue.enqueue captures `prior_status` from
  the document's *current* status, so a job that fails mid-pipeline leaves the document in
  `processing`, and the retry then publishes it as `needs_review` — silent index loss on every
  throttled retry. `batch_parse load`'s `_wait_for_open_jobs` also only waits on queued/
  running, so errored jobs are invisible to it. Immediate repair: 5 documents that were
  searchable pre-load were set back to `searchable` (confidence 1.0, sonnet text present);
  the durable fix is the queue change.
Protected metadata/tag/summary/collection reconciliation:
  document_tags with source in ('human','external'): 646 external + 21 human on production
  and qa, identical before and after. `llm` tags differ by 2 rows (5143 production vs 5141
  qa) because each environment re-classified independently.
  Production post-load: 279 searchable / 340 needs_review / 5 withdrawn (identical to the
  pre-load split) and 612 rows at `claude-sonnet-5-5+p2`. Remaining Mistral rows are 8 and
  reconcile with no post-plan upload: 3 incomplete + 4 skipped for oversized pages
  (80A kampala, 141A TreeCover, 2026_50-anos-ciclovia, 2026_fortaleciendo-sinergias; the last
  two are searchable, so production serves Mistral text for two searchable documents) + 1
  withdrawn legacy row carrying `+gs300`.
  `fingerprint-corpus.sh qa production`: **texts MATCH** (the batch text is identical on both
  sides) and **document statuses identical** (0 differences). The remaining mismatches are
  LLM-derived tables regenerated independently in each environment (summaries, llm tags,
  doc_relations, corpus_stats) plus chunk counts differing by 1-2 chunks in 9 of 624
  documents. Not explained, not blocking: both sides chunked identical text with the same
  image, so this is recorded as an open observation for the chunker follow-up.
Sparse rebuild log / counts / settings:
  build_sparse_keyword, 98,093 vectors, 49,509 searchable chunks, vocab 633,150, avgdl 184.4.
Search reload and lane-health evidence:
  search service redeployed onto the new corpus; /api/catalog served 278-279 documents; eval
  runs report keyword=sparse retrieval=postgres.
Fixed queries / judgments / retrieval and citation results:
  evalsets answer_02 / cite_01 / cite_02 / facet-office-probe; both arms committed
  (evaluation/baselines/2026-12-02-qa-mistral-prod-clone, ...-qa-sonnet-corpus).
  Document-grain retrieval per evalset (MAP, Mistral -> Sonnet): answer_02 80.16 -> 78.12
  (-2.0 pt), cite_01 40.37 -> 39.00 (-1.4 pt), cite_02 76.99 -> 74.30 (-2.7 pt),
  facet-office-probe 63.29 -> 43.36 (-19.9 pt, n=2 cases where one case alone moves the
  mean). All four are drops; cite_02 and facet-office-probe are unexplained regressions with
  no per-evalset reproducibility estimate (the only estimate available is 1.2 pt on cite_02
  from two identical-corpus runs). No ranking gain is claimed. The cite floor was re-derived
  on this corpus on 2026-12-03: the pre-registered rule kept 0.09. A same-day trial at 0.05 shipped
  and was reverted once the expansion-on arm was measured: on that arm cite_02 fell to
  72.3 MAP / 85.7 recall (from 73.7 / 88.2) while cite_01 rose only +0.2 MAP / +4.0 recall. The
  floor is 0.09. Measured on the flags-off
  (production-equivalent) arm the floor accounts for at most 0.6 pt of cite_02's -2.7 — the -2.7
  itself was measured on QA's expansion-on arm, where the local capture is not resolvable
  (60.3 vs 74.3), so at least 2.1 pt remains a chunking/rerank-window question
  (docs/research/2026-12-03-cite-floor-rederivation-sonnet.md).
Estimated versus billed costs / retries / unresolved items:
  ~$280 billed vs $352 estimate. Unresolved: 3 incomplete documents
  (173A worldresources1986_bw p263, 2017_en-performance-tracking-chinas-climate-actions_00071
  p6+p7, 59A tackling-plastic-pollution p43) and the 4 oversized-page documents. Decision
  2026-12-02: **accept the existing Mistral text** for the 4 oversized-page documents (no
  downscale step is being added).
  The 3 incomplete documents were re-parsed deliberately on 2026-12-03 once the routing
  worked (task def :14, sonnet): all three failed the same way, so they keep their Mistral
  text and production still serves it for them.
    - 59A tackling-plastic-pollution p43 — `finish=refusal` again, 3 attempts.
    - 173A worldresources1986_bw p263 — `finish=length` again (page exceeds the 24k output
      cap).
    - 2017_en-performance-tracking-chinas-climate-actions_00071 p6/p7 — `finish=length` again.
  These are not parser defects: the page simply produces more than 24k tokens of
  transcription, and a safety refusal is not retryable. Fixing them needs a chunked-output
  policy (split one page's transcription across several requests) or a larger budget plus a
  re-run of the quality gate — deliberately out of scope for this migration. Filed for
  follow-up.
Release owner / decision / production verification:
  release PR #555, merge 0e98164 (then #561, f8cfd00); deploy workflow success; all three
  services asserted on the release image tag; search-service and worker boot logs read;
  production load verified by the same cache-hit proof as qa.
Open item — RESOLVED, with a lesson (was blocking Sonnet parsing in production):
  A re-parse through OpenRouter returned
  `HTTP 404: 0 endpoints out of 1 requested are available matching your guardrail
  restrictions and data policy ... ZDR violation`.
  It was reproduced twice, including once on the new image, so it was first attributed to the
  WRI account's data policy. **That attribution was wrong.** Direct probes with the same key
  and the exact production request shape (base64 page + `file-parser` native plugin +
  `only:["anthropic"]`) returned 200 from `provider=Anthropic`, before and after policy p3.
  The failure was time-dependent, not request-dependent — most likely the workspace's data
  policy or OpenRouter's endpoint metadata changing under us (that workspace's spend moved
  between attempts, so other users are active on it).
  What did come out of it and stays: policy `p3` (commit 7d256dd) removes our
  `data_collection: "deny"` pin. That pin requires a zero-retention endpoint and would
  exclude Anthropic on any account that enforces retention policy; removing it matches the
  standing decision that ZDR is not required for this corpus.
  Verified afterwards: production canary re-parse logged
  `sonnet parse: 3 pages, 3 sent, billed $0.0315`, and production now runs
  `PARSE_BACKEND=sonnet` (task definition :14, key present, production database).
  Lesson for next time: when routing fails, probe the request shape directly before blaming
  the account — a 404 that later disappears is a settings/rolling-metadata problem, and
  "fixing" it in our code costs a release for nothing.
Rollback commands, baseline identity and result if used:
  data: restore snapshot pre-sonnet-load-2026-12-02 (whole database). Code: revert the release
  commit on the production branch and redeploy; note the code cannot go back to
  PARSE_BACKEND=mistral, so an emergency reversion also re-points production at pypdf.
```

## 16. Nightly parse batch: operations

**Blocker — resolved 2026-12-12.** Until then, on the WRI OpenRouter key `POST
/api/v1/batches` returned 403: "Batch is not available under a guardrail with Sensitive
Info, prompt-injection, or Armor rules, because Batch cannot apply them." Nothing in our
request was wrong — plain chat completions through the same key worked — and the same
submit succeeded on a key without that guardrail. The guardrail has since been lifted on
the account: a probe batch (`batch-1797101100-7tBRWlRsxDbNuwo7quvH`) submitted 202,
completed 1 of 2 items (the `url` item fails at fetch; `inline` is the transport), and
billed `$0.003161` for the page. `PARSE_BATCH_ENABLED` is now `"true"` in production
with `PARSE_BATCH_FILE_TRANSPORT="inline"`. **If a submit starts returning that 403
again, set the flag back to `"false"`** and treat it as an account regression. Probe
records: `docs/research/2026-12-10-parse-batch-probe.md` (pre-lift measurements) and
`prod-release-record.md` (the post-lift evidence).

**State.** `PARSE_BATCH_ENABLED` in the worker's environment
(`terraform/environments/<env>.tfvars`, `ingestion_worker_environment_variables`).
Enabling it in the middle of the day submits at once: the worker treats the day's
batch as missed and catches up on its first loop.

**Kill switch.** Set `PARSE_BATCH_ENABLED` to `"false"` and release through the
normal path (§0 of `production-release.md`). On its next loop the worker sends
every parked job without a page in flight to real time. Batches already
submitted are still collected. A parked job whose pages are in a batch waits for
that batch, or for 30 hours at most.

**Health.** Read-only, through `./scripts/with-remote-env.sh production psql -X -c "…"`:

    -- tonight's and recent batches
    SELECT eastern_date, status, request_count, billed_cost, submitted_at, completed_at, error
    FROM parse_batches ORDER BY created_at DESC LIMIT 10;
    -- parked jobs and their pages
    SELECT count(*) FROM ingestion_jobs WHERE status = 'queued' AND awaiting_batch;
    SELECT status, count(*) FROM parse_pages WHERE status IN ('pending','submitted','returned') GROUP BY 1;
    -- what took the ladder's other paths in the last week
    SELECT method, count(*) FROM parse_pages WHERE updated_at > now() - interval '7 days' GROUP BY 1;

Statuses: `submitting` lasts seconds. A row that stays `submitting` was left by
a crash, and becomes `orphaned` after 30 hours. `abandoned` (submit failed, or
not back within 30 hours) and `orphaned` sent their pages to real time. A
submit that timed out may still have run at OpenRouter, so those pages can be
billed twice; that is the accepted cost of having no reconciliation step. `empty` was a quiet
night.

**Re-parse on purpose.** `reingest_all --ids … --reparse` (nightly) or
`--reparse --immediate` (now, full price). `--reparse` deletes the documents'
page rows as well as the stamp.

**Transport.** The default is `inline`: the page's bytes ride base64-encoded in the
batch item. The probe measured both — a presigned-URL item came back
`"Unable to download the file"` (unbilled) while the inline item transcribed the
page — because a link signed with the task role's temporary credentials expires
before the batch runs. Inline needs OpenRouter to permit it for the account. A
`url` setting still exists and is unproven end to end: do not flip to it without
a fresh probe, and note `PARSE_PAGE_URL_TTL_S` (48 hours) only bounds the link, not
the credentials that sign it.
