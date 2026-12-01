# Handoff: Sonnet 5.5 parser — execute Part 2 (code), then Part 3 (rebuild) with the user

You are picking up a planned migration of AskWRI's PDF ingestion parser from Mistral OCR to Claude Sonnet 5.5. Planning and measurement are done. Your job is to **execute the plan's Part 2 (Tasks 3–13)**, then **assist the user with Part 3 (Tasks 14–19)**. Part 3 spends money and touches deployed environments, so every step there is gated on the user.

## Where everything is

- **Repo:** `/Users/davidgutelius/dev/askwrimvp` (GitHub `wri/askwri`). The default branch is `qa`.
- **Worktree:** `/Users/davidgutelius/dev/askwrimvp/.claude/worktrees/feat+parse-sonnet-openrouter`, branch `feat/parse-sonnet-openrouter`, based on `origin/qa` at `31fb871`. Work and commit there. The branch is **not pushed yet**.
- **The plan (source of truth): `docs/superpowers/plans/2026-12-01-parse-sonnet-openrouter.md`.** Read it in full before writing code. It has the complete code and tests for every task, exact commands and acceptance bars. Section 0 records every decision and why.
- **Measurement findings:** `docs/research/2026-12-01-mistral-corpus-loss.md`. Production keeps about 88% of printed numbers; 2,323 chart pages lost at least half their numbers; searchable Chinese documents keep 76.7%.
- **Background research:** `docs/research/2026-11-26-pdf-parser-openrouter-and-self-hosting.md` (§7 is the decision basis). Also `docs/model-inventory-and-migration.md`, `docs/runbooks/pdf-parser-migration.md`, `docs/runbooks/secret-rotation.md` and `docs/runbooks/production-release.md`.
- **Repo rules:** `CLAUDE.md` at the repo root. Read the "Branches & deploys" section first.

## Status

| Part | Status |
|---|---|
| Part 1: measure the Mistral corpus (Tasks 1–2) | **Done.** Commits `7d20251` (`evaluation/parser-eval/score_stored_corpus.py`) and `1fede49` (findings). |
| Part 2: code, one PR to `qa` (Tasks 3–13) | **Not started. This is your work.** |
| Part 3: Batch rebuild, QA validation, production (Tasks 14–19) | Not started. Gated on the user at every step. |

## What is being built (summary; the plan has the detail)

- **`search-service/worker/parsing/`** holds one parse policy used by two transports:
  - `policy.py`: the prompt (the evaluated prompt verbatim plus format rules), `MAX_TOKENS=24000`, effort `high`, adaptive thinking (no `thinking` field, no `temperature`), and the OpenRouter routing pin `{only:["anthropic"], allow_fallbacks:false, data_collection:"deny"}` (**no ZDR**: user decision). It also holds output normalization, page validation, the request builders `openrouter_body` and `anthropic_params`, and a `fingerprint()` pinned per `POLICY_VERSION` (`p1`).
  - `pages.py`: the one-page-at-a-time pypdf split used in the evaluation, a conservative blank-page rule, and `stitch` back into the `(full_text, page_boundaries)` contract with original page numbers.
  - `openrouter.py`: one page per request. Retry on 408/409/429/5xx and network errors. Stop at once on other 4xx, or if a model or provider other than exact `anthropic/claude-sonnet-5.5` / Anthropic served the page. Retry truncated, refused or empty-on-a-page-with-text output, then fail the page. An HTML table gets one retry, then is kept with a warning.
  - `document.py`: pages in parallel (`parse_concurrency=8`). Any failed page fails the whole document; nothing partial is stored. `check_parse_config` refuses worker start if `PARSE_BACKEND=sonnet` has no key.
- **`app/config.py`:** `parse_backend: Literal["pypdf","sonnet"]`, so an unknown value fails at startup instead of silently falling back to pypdf. Also `parse_model="claude-sonnet-5-5"`, `parse_openrouter_model="anthropic/claude-sonnet-5.5"`, and `openrouter_api_key: SecretStr`. Mistral settings are removed.
- **Parse cache rule change (`worker/stages/parse.py`):** stored text is **re-used** whenever its bytes match (`parsed_content_hash == content_hash`) and it came from a model parser (`mistral` or `sonnet`, any model or version), or from the current backend. A model change or policy bump never re-parses on its own. On a hit, the row **keeps its original stamps**: the current code would relabel re-used Mistral text as Sonnet, and the plan fixes that. A deliberate re-parse is `reingest_all --ids … --reparse`, which clears the stamp.
- **`scripts/batch_parse.py`:** the one-time rebuild through the Anthropic Message Batches API. It writes `document_texts` rows with the worker's stamp, so a re-ingest is a cache hit with zero parser calls.
- **Removed:** Mistral OCR, `scripts/batch_ocr.py`, Ghostscript shrink/split, and Ghostscript in the Dockerfile and CI.
- **`evaluation/parser-eval/run_adapter.py`:** runs the production policy through either transport for the quality gate (Task 11).

## How to execute Part 2

- Use the `superpowers:subagent-driven-development` skill (or `superpowers:executing-plans`) task by task, TDD as written. **Task order matters:** Task 4's `policy.py` imports `pages.py`, so do Task 5 Step 3 before Task 4 Step 4, as the plan notes.
- **Python:** the worktree has no venv. Use the main checkout's: `PY=/Users/davidgutelius/dev/askwrimvp/search-service/venv/bin/python`, running pytest from the worktree's `search-service/`. DB-backed tests in `tests/test_worker_stages.py` need the local Postgres from `./scripts/local-bootstrap.sh`. Start it rather than accept skips.
- **Python deps are pinned:** edit `search-service/requirements.in`, then run `search-service/scripts/compile-requirements.sh`. Never hand-edit `requirements.txt` (Task 10A).
- The plan's test code was written against the real helpers:
  - `test_worker_stages.py`: `_setup_pdf` (returns nothing), `_count_llm`, `_forbid_parse`, `_stamps` (returns `(parsed_hash, backend, model, full_text)`), and the module-level `_insert_document` (content_hash `abc123`).
  - `test_reingest_all_script.py`: the `stub_pool` fixture returns `(conn, enqueued)`, and `conn.queries` holds `(normalized_sql, params)`.

  If a name differs at execution time, adapt the test; don't weaken it.
- **Line numbers in the plan** (e.g. `parse.py:61-92`, `config.py:216-231`) were read on 2026-12-01 at `31fb871`. Re-check them before deleting.
- **Task 11, the quality gate, spends real money on the user's personal keys.** Ask before **each** stage: 8 reference pages through both transports (about $0.30), then the 27 hard pages, then the 100 ordinary pages (OpenRouter, about $3 total). Its bars include **transport parity**. The page sets are gitignored local evaluation outputs in the main checkout under `evaluation/results/`: the reference set comes from `parser-comparison-2026-11-24/recovery-v2` via `build_v2refs.py`. Find the hard and ordinary set directories there, or ask the user. Do not run a large set without approval.
- **Task 13:** open the PR **against `qa`**. Merge only after the gate passes.

## Hard rules

- **Never push to, PR against, or sync `main` or `production`.** Pushing there deploys production immediately. All work goes to `qa` via PR, and merging to `qa` deploys QA (whose worker is at `desired_count = 0`).
- **Secrets are the user's job.** Never write a GitHub secret, call `secretsmanager get-secret-value`, print an env var holding a key, or paste a key into a command. Secret changes are done by the user following `docs/runbooks/secret-rotation.md`. Your part is preparing the allowlist and verifying by digest.
- **Personal keys stay local.** The user's personal OpenRouter key lives in the login Keychain item `askwri-parser-eval` / `openrouter-api-key` and is read by `run_adapter.py`. The user's Anthropic key is resolved by the SDK in the user's own terminal. Neither ever goes in `.env*`, a GitHub secret or a deployed environment. **There is no WRI OpenRouter org key yet**, and the production release (Task 17) is blocked until there is.
- **Spending needs explicit user approval each time:** gate stages, the canary batch, the full batch (about $285–355), and catch-up re-parses.
- **Production:** read-only queries via `./scripts/with-remote-env.sh production …` are fine when they serve the task. Any production write (load, re-ingest, snapshot) happens only in Part 3, with the user's go-ahead, following `docs/runbooks/production-release.md`.
- **The user's global rules:**
  - One command per Bash call: no `&&`, `;`, pipes or `VAR=x cmd` prefixes. Use separate calls or the dedicated tools.
  - **No `Co-Authored-By` trailers** in commits.
  - Be terse.
  - Use `/browse` (gstack) for web browsing, not the Chrome tools.
- In this worktree session, git must run as plain commands from the worktree directory. Compound git commands get refused.

## Environment facts and gotchas found during planning

- `psql` is **not installed** locally. For ad-hoc read-only queries, run a small psycopg script through `with-remote-env.sh`, which exports `DATABASE_URL` and `PG*`. Note that `with-remote-env.sh` cds to the repo root before exec, which is why Part 3 commands use `bash -c 'cd search-service && …'`.
- boto3 with `aws login` credentials needs `botocore[crt]` in whatever venv calls S3.
- Both workers read S3 bucket `askwri-data`, prefix `documents/`. Both currently run `PARSE_BACKEND=mistral`.
- The production worker's environment still contains `WORKER_LLM_MODEL`, which `docs/model-inventory-and-migration.md` says was retired on 2026-11-30. It is handled in the Task 17 secret rebuild; flag it if Terraform injects it.
- Production on 2026-12-01: 619 non-withdrawn documents (279 searchable, 340 `needs_review`), 30,687 pages, all `mistral`-stamped (5 with `+gs300`).
- `scripts/clone-corpus.sh production qa` TRUNCATEs 11 corpus tables but **not** `ingestion_jobs`. Check for open QA jobs before scaling QA's worker (Task 16 Step 4).
- The Sonnet 5.5 API rejects `temperature` and `thinking: {type: "disabled"}`, and omitting `thinking` means adaptive. Batches reject `fallbacks`, and the plan uses none (consistency).
- With only one candidate, the old `score_text_layer.py` "suspect" rule hides real chart losses. The Part 1 scorer counts suspect pages instead. Low-recall pages **without** an `![img-N]` placeholder were mostly broken PDF text layers, not parser errors.
- Local data from Part 1, outside the repo:
  - `~/askwri-pdfs/` holds 619 production PDFs, which Task 14's `plan` can reuse by copying.
  - `~/askwri-loss-production-2026-12/` holds the report. `documents.csv` there lists document ids, so it must **stay out of the repo**.

## Decisions already made (don't re-litigate)

- Mistral is removed in the same PR, with no fallback.
- No zero data retention requirement.
- Re-parse **all 619** production documents once through the Batch API on the user's Anthropic key; day-to-day parsing uses OpenRouter.
- Validate on QA (a clone of production) **before** production.
- A failed page fails its document.
- Thinking stays adaptive at effort `high` (as evaluated).
- Re-parsing is only deliberate.
- No Secrets Manager migration in this work.

## Stop and ask the user when

- Before any API spend.
- If a gate bar fails twice after a policy iteration.
- If the served model or provider check rejects OpenRouter responses. Don't loosen the pin.
- If a test can only pass by weakening what it asserts.
- If `sync-corpus.sh qa production` shows QA-only documents.
- Before any production write.
- If the same error recurs three times.

## First actions

1. `cd` to the worktree, then run `git status` and `git log --oneline -8`. Expected: this handoff's commit, on top of `a07954c` (plan), `1fede49` and `7d20251`.
2. Read the plan in full, then `CLAUDE.md`.
3. Start Part 2 at Task 3. Commit per task, as the plan specifies.
