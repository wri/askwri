# AskWRI — Repo Orientation

Research interface over WRI's published corpus. Three services:

| Concern | Where | Runtime |
|---|---|---|
| Web app + admin + relational CRUD | `src/` (Next.js 16 App Router, TypeORM 0.3) | Node |
| Retrieval (`/query` hybrid search) | `search-service/` (FastAPI + LlamaIndex) | Python 3.12 |
| Evaluation harness + golden sets | `evaluation/` (tsx scripts) | Node |

Deployed on AWS ECS Fargate via `terraform/`; RDS Postgres (provisioned OUTSIDE this repo's
Terraform); S3 for PDFs and derived artifacts.

## Branches & deploys — read this before pushing anything

The default branch is **`qa`**: all work lands there via PR, and pushes to `qa`
auto-deploy the QA environment (tests gate the deploy; docs-only pushes deploy nothing).
`deploy-qa.yml` has the same `paths-ignore` (`docs/**`, `**/*.md`, `LICENSE`) as
production, and it works: docs-only `3e2abc9` ran no deploy. The check is against the
whole push, not each commit, so any non-docs file in the push deploys. `307d930` and
`76a9ae9` deployed because their pushes carried `evaluation/` result JSON
(re-checked 2026-12-03; an earlier note here called them docs-only, which was wrong).

**Pushing to `production` deploys PRODUCTION immediately — no promotion step, no
approval gate.** `deploy-production.yml` triggers on `production` only (`main` was
removed from the trigger on 2026-10-02, `072ab6a`), so a push or a merge to `main`
deploys nothing today — but `main` is stale and is no release path, so still never
target it with a PR and never push or sync it. Releases are `qa` → `production` per
the runbook. Trap edge to know: docs-only pushes (`.md`, `docs/**`) deploy
*nothing*, so a "safe-looking" push can hide the fact that the next code push
ships straight to prod.

**Releasing to production? Read `docs/runbooks/production-release.md` first, start to
finish.** It is the standing procedure: branch reconciliation, pending-ops discovery,
the qa→prod data mirror, verification gates, rollback, and the items still owed. Its §0
lists the five things that have actually bitten us — including that a green deploy
workflow does not mean a successful deploy (assert the live image SHA), and that the
ingestion worker does not pick up new images on its own. `production-release-2026-09-19.md`
is the worked example with real measurements.

Releases copy qa's finished data to production rather than re-ingesting:
`./scripts/mirror-qa-to-production.sh` (dry-run by default; the dry run executes the real
statements and rolls back) and `./scripts/fingerprint-corpus.sh <env> [<env>]` for
per-object content checksums. Use the fingerprint, not `verify-corpus-parity.sh`, as the
release gate — the latter compares counts and is blind to content divergence.

This has bitten twice (PR #360 on 2026-08-25 and PR #395 on 2026-09-02 — both
merged to `main` believing it was inert code-landing, both deployed production
unintentionally). The README's "Deploy to Production: `git push origin main`"
section was leftover template text and does not describe this repo's release
flow; it was removed in #498 and README now points at the release runbook.

## Commands
- `npm run dev` / `npm run build` — Next.js. Local prod builds: `npx next build --webpack`
  (Turbopack panics on the `search-service/venv` symlink).
- `npm test` — Jest (jsdom); `npm run lint`; `npm run format:check`
- `npm run migration:generate` / `migration:run` / `migration:revert` — TypeORM (needs `.env` DB vars)
- Search service: `cd search-service && ./venv/bin/python -m app.main` on :8000
  (`npm run search-service` is broken locally — venv has no `pip` shim;
  `npm run search-service:stop` to kill)
- `npm run test:python` (or `cd search-service && ./venv/bin/python -m pytest tests/ -v`) — Python tests
- Python deps are PINNED: edit `search-service/requirements.in`, then run
  `search-service/scripts/compile-requirements.sh` to regenerate the `.txt`
  (compiles inside `python:3.12-slim` so pins match the deploy image). Never
  hand-edit `requirements.txt`.
- `npm run eval:cite` — cite-mode retrieval eval (search-service must be running)
- `npm run eval:qa` — gen-2 evalsets against deployed QA via its public gateway;
  no local service, DB, or AWS creds. Versioned fixtures live in
  `evaluation/evalsets/`.
- `./scripts/local-bootstrap.sh` — one-command local stack (docker pgvector Postgres
  \+ MinIO via `docker-compose.local.yml`, migrations, corpus, sparse backfill, bucket
  seed, admin user `admin`/`admin-local-password`). Idempotent. Details:
  `docs/runbooks/local-testing.md`.
- `./scripts/with-remote-env.sh <qa|production> <cmd>` — run any command against a
  deployed environment's RDS (host/creds read from that env's ECS task definition).
- `./scripts/fingerprint-corpus.sh <env> [<env>]` — per-object content checksums; with two
  environments it prints a verdict per object. This is the release parity gate.
- `./scripts/mirror-qa-to-production.sh [--apply] [--only <table>]` — copy qa's finished
  data to production with guards (never deletes a `human` tag row; requires
  `--allow-external-deletes N` to touch an `external` one). Dry-run by default.
- `./scripts/clone-corpus.sh <source> <target>` / `./scripts/verify-corpus-parity.sh
  <a> <b>` — mirror one environment's corpus into another and prove the result.
  Direction is an argument: qa → production seeded the 2026-08-07 cutover;
  production → qa is the future refresh. See
  `docs/runbooks/prod-cutover-multilingual-v3.md`.
- `./scripts/ecs-await-deploy.sh --cluster <c> --services "<svc> ..."
  [--expected-image-tag <sha>] [--timeout 600]` — what both deploy workflows use
  instead of `aws ecs wait services-stable` (which fails with an exit code and no
  reason). Bounded poll; on failure prints each service's rollout state and every
  stopped task's stop reason, then fails if a live revision is not tagged with the
  image just built. Run it by hand to check any deploy. See #503.

## Conventions (follow, don't invent)
- API routes: `src/app/api/<name>/route.ts` → call `initializeDatabase()` → call a function in
  `src/db/queries/<fn>.ts` which wraps `AppDataSource.getRepository(Entity)`.
- Entities: `src/db/entities/<Name>.entity.ts`, snake_case column names via `name:` options.
- Migrations: `src/db/migrations/<epoch_ms>-Migration.ts`, raw SQL through `queryRunner.query`.
  `synchronize` is always false. pgvector columns (`vector`, `sparsevec`) are NOT TypeORM-native:
  declare that DDL as raw SQL in migrations; no entity maps `document_chunks`/`document_texts`.
- Write ownership: app tier owns relational tables (`documents`, `document_summaries`, `tags`,
  `document_tags`, `collections`, `document_collections`, `ingestion_jobs`, `users`, `audit_log`).
  The Python side (search-service / ingestion worker) owns `document_chunks`, `document_texts`,
  `parse_pages` and `parse_batches` (the page store and nightly batch),
  `document_summaries` (worker-generated), `keyword_vocab` (raw SQL),
  `metadata_judgments` (judge stage, append-only), and may also write
  `documents` (draft rows + status/language/title_en/extraction_confidence updates, and
  `verified_by='judge'` on a judge promotion),
  `document_tags` (`source='llm'` only), `ingestion_jobs`, and `audit_log`.
  The app tier may set `ingestion_jobs.parse_mode` and clear `awaiting_batch` (Re-ingest
  now); only the worker's `queue.defer` sets `awaiting_batch`.
  Never modify `document_tags` rows with `source='human'` or `source='external'`.
  One owner per domain; two-writer tables are managed by precedence invariants.
- Path alias `@/*` → `src/*`.
- Search-service settings live in `search-service/app/config.py` (pydantic-settings, `.env`).

## Env vars
See `.env.example`. DB: `DATABASE_URL` (or `DB_HOST/PORT/USER/PASSWORD/NAME`). Search:
`SEARCH_SERVICE_URL`, `LLAMAINDEX_SERVICE_URL`. OpenAI: `OPENAI_API_KEY`. Model ids are not env
vars: the app tier's live mapping is `ASSIGNMENT` in `src/config/models.ts` (overridable by a
validated `MODEL_<TASK>` lever), the search service's is `search-service/app/config.py`.
Search-service: `RETRIEVAL_BACKEND` (`legacy`|`postgres`), `KEYWORD_BACKEND` (`sparse` default |
`memory` legacy), `SPARSE_EN_HANDLES` (`false` default — English handles into sparse weights,
must match across backfill shell + worker env), `DOCUMENTS_LOCAL_DIR`, `CACHE_DIR`,
S3 sync vars (`DOCUMENTS_S3_BUCKET`, `DOCUMENTS_S3_PREFIX`, `CACHE_S3_PREFIX`).
Worker parse: `PARSE_BACKEND` (`pypdf`|`sonnet`) and `OPENROUTER_API_KEY`
(required for `sonnet` — the WRI org key); the parser model lives in
`search-service/app/config.py`, and a deliberate re-parse is
`reingest_all --ids … --reparse`.
Nightly parse batch: `PARSE_BATCH_ENABLED` (`false` default: every job parses in real time;
it is also the kill switch), `PARSE_BATCH_FILE_TRANSPORT` (`url`|`inline`),
`PARSE_BATCH_MAX_PAGES`; the rest are in `app/config.py`. Operations:
`docs/runbooks/pdf-parser-migration.md` §16.
Admin auth: `SESSION_SECRET` (>= 32 chars, required for `/admin`), `ADMIN_API_TOKEN` (optional bearer).
Assistant-facing search: `MCP_SHARED_KEY` — the shared key for `/api/mcp`. Empty means
that endpoint refuses everything. See `docs/runbooks/askwri-mcp-connector.md`.

## Local dev env files (no AWS)

Gitignored overrides; precedence everywhere: real env > `.env.local` > `.env`.
Never edit `.env` / `search-service/.env` for local values — they are the
deploy-day reference.

| File | Loaded by |
|---|---|
| `.env.local` | Next.js dev/prod; `scripts/load-env.js` (typeorm/seed CLIs) |
| `.env.test.local` | Jest only — `NODE_ENV=test` makes Next.js skip `.env.local` |
| `search-service/.env.local` | pydantic Settings (`app/config.py`) AND `app/env.py` → `os.environ` (boto3 reads the process env, not Settings) |

S3 locally = MinIO (`AWS_ENDPOINT_URL=http://localhost:9002`, console :9001).
Host port 9002, not 9000: under WSL2 a Windows process can hold 9000 and
docker silently drops the binding.
Testing the worker's S3 intake lane requires `INTAKE_LOCAL_DIR` to be UNSET.
Worker e2e PDFs: generate with `scripts.make_canary_pdf` (content-hash dedup
rejects re-dropped identical files).

## Document management docs
See `docs/document-management.md` (as-built reference, Phases 0-2 + sparse keyword lane) and `docs/runbooks/phase0-cutover.md` (cutover + local dev setup).
Local testing without AWS: `docs/runbooks/local-testing.md` (substitutes, suites, lane checks, worker e2e).
Deploys: `docs/runbooks/qa-push-deploy.md` (push ordering, migrations, sparse backfill, rollback).

## Out of scope for document-management work
Retrieval tuning (RRF weights, rerankers, thresholds/tiers), answer synthesis, and eval
internals are separate workstreams. Preserve the `/query` request/response contract
(`QueryRequest`/`QueryResponse` in `search-service/app/main.py`) exactly.

<!-- BEGIN aws-agent-rules (AWS Agent Toolkit, added 2026-07-21) -->
<!-- Source: https://raw.githubusercontent.com/aws/agent-toolkit-for-aws/refs/heads/main/rules/aws-agent-rules.md -->
<!-- Regenerate by re-fetching that URL; edits below will be lost on refresh. -->

# AWS Guidance

- Prefer the AWS MCP Server for AWS interactions — it provides sandboxed
  execution, observability, and audit logging. If unavailable, use the
  AWS CLI directly.
- Before starting a task, check whether a relevant AWS skill is available.
  Load the skill with `retrieve_skill` and prefer its guidance over
  general knowledge.
- When uncertain about specific AWS details (API parameters, permissions,
  limits, error codes), verify against documentation rather than guessing.
  State uncertainty explicitly if you cannot confirm.
- When creating infrastructure, prefer infrastructure-as-code (AWS CDK or
  CloudFormation) over direct CLI commands.
- When working with infrastructure, follow AWS Well-Architected Framework
  principles.
- Do not use em dashes in AWS resource names or descriptions. Use
  hyphens instead.

## Secret Safety

- MUST load the `aws-secrets-manager` skill first for any secret,
  credential, API key, token, or password task. MUST NOT call
  `secretsmanager get-secret-value` or `batch-get-secret-value`, and MUST
  NOT hit the Secrets Manager Agent daemon directly. MUST use
  `{{resolve:secretsmanager:secret-id:SecretString:json-key}}` with
  `asm-exec` so the secret resolves at runtime without entering context.

<!-- END aws-agent-rules -->
